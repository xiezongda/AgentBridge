"""Execute the Workbench's declared local tools in demo or live mode."""

from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import Literal
from uuid import uuid4

from .registry_sync import SharedRegistryBridge, _Redactor, _card_secrets, _invalid_json_constant, _read_json


@dataclass(frozen=True)
class ToolPlugin:
    name: str
    side_effect: Literal["read_only", "workspace_edit"]


_PLUGINS = {
    plugin.name: plugin for plugin in (
        ToolPlugin("zotero_status", "read_only"),
        ToolPlugin("zotero_inventory", "read_only"),
        ToolPlugin("zotero_recall", "read_only"),
        ToolPlugin("zotero_extract_preview", "read_only"),
        ToolPlugin("zotero_apply", "workspace_edit"),
        ToolPlugin("run_verifier", "read_only"),
    )
}
_RUN_ID = re.compile(r"[A-Za-z0-9]{1,128}")
_PROCESS_TIMEOUT = 900


def is_safe_run_id(value):
    return isinstance(value, str) and _RUN_ID.fullmatch(value) is not None


def validate_zotero_apply(run_id, *, approved_gates, approved_run_id):
    if (
        not isinstance(approved_gates, (list, tuple, set, frozenset))
        or "gate_confirm_write" not in approved_gates
    ):
        raise ValueError("zotero_apply requires approval of gate_confirm_write")
    if not is_safe_run_id(run_id) or not is_safe_run_id(approved_run_id):
        raise ValueError("zotero_apply requires a safe alphanumeric run_id and approved_run_id")
    if run_id != approved_run_id:
        raise ValueError("zotero_apply run_id must match the approved preview run_id exactly")
    return run_id


def _topic_rows(payload):
    topics = payload.get("topics", payload.get("plan", payload.get("input")))
    if isinstance(topics, dict):
        topics = topics.get("topics")
    if isinstance(topics, str):
        topics = [topics]
    if not isinstance(topics, list) or not topics:
        raise ValueError("Zotero requires a nonempty topics list")

    rows = []
    for topic in topics:
        if isinstance(topic, str):
            topic = {"name": topic, "keywords": [topic]}
        if not isinstance(topic, dict) or not isinstance(topic.get("name"), str) or not topic["name"].strip():
            raise ValueError("Each Zotero topic requires a nonempty name")
        name = topic["name"].strip()
        row = {"name": name, "keywords": [name]}
        row.update({field: topic[field] for field in ("keywords", "collections", "existing_file", "evidence_needs")
                    if field in topic})
        rows.append(row)
    return rows


def _demo(name, run_id):
    candidate = {"item_id": "demo-item", "item_key": "demo-item", "title": "Synthetic PDF"}
    if name == "zotero_status":
        result = {"status": "ready", "zotero": {"connected": False}}
    elif name == "zotero_inventory":
        result = {"zotero_collections": [], "obsidian_topics": []}
    elif name == "zotero_recall":
        result = {"candidates": [candidate]}
    elif name == "zotero_extract_preview":
        result = {
            "run_id": uuid4().hex, "dry_run": True, "verified_count": 1,
            "excerpts": [{**candidate, "page": 1, "text": "Synthetic excerpt."}],
        }
    elif name == "zotero_apply":
        result = {"run_id": run_id, "applied": False}
    else:
        result = {"passed": True, "status": "passed", "returncode": 0}
    return {"offline_demo": True, **result}


class ToolPluginRegistry:
    """Use subprocess.run semantics for the injectable runner."""

    def __init__(self, store, registry=None, *, runner=None, subprocess_runner=None):
        if runner is not None and subprocess_runner is not None:
            raise ValueError("Supply one subprocess runner")
        self.store = store
        self.registry = registry if registry is not None else SharedRegistryBridge()
        self._runner = runner if runner is not None else subprocess_runner

    def list_tools(self):
        return [asdict(plugin) for plugin in _PLUGINS.values()]

    def get_settings(self):
        return self._redactor()(self.store.get_tool_settings())

    def update_settings(self, settings):
        redact = self._redactor()
        if redact(settings) != settings:
            raise ValueError("Tool settings must not contain stored credentials.")
        return redact(self.store.update_tool_settings(settings))

    def invoke(self, node, name, payload, capabilities):
        """Adapt the tool-runner protocol for trusted in-process callers."""
        if not isinstance(payload, dict) or not isinstance(capabilities, dict):
            raise ValueError("Tool payload and capabilities must be objects")
        return self.run(
            name, payload, capabilities=capabilities, workdir=node.get("config", {}).get("workdir"),
            approved_gates=payload.get("approved_gates", ()), approved_run_id=payload.get("approved_run_id"),
        )

    def _redactor(self):
        # Retain the credentials present at subprocess launch across registry
        # updates, and mask any new credentials present when the result arrives.
        try:
            raw = _read_json(self.registry.path)
        except (OSError, ValueError):
            raw = {}
        cards = raw.get("cards", []) if isinstance(raw, dict) else []
        known = _card_secrets(cards if isinstance(cards, (list, dict)) else ())
        started = _Redactor(known | _card_secrets(self.store.list_model_cards()))

        def redact(value):
            return self.registry.redact_secrets(started(value), extra_cards=self.store.list_model_cards())

        return redact

    def run(self, name, payload=None, *, approved_gates=(), approved_run_id=None, workdir=None, capabilities=None):
        redact = self._redactor()
        try:
            plugin = _PLUGINS.get(name)
            if plugin is None:
                raise ValueError(f"No tool is registered under {name!r}")
            if payload is None:
                payload = {}
            if not isinstance(payload, dict):
                raise ValueError("Tool payload must be an object")
            run_id = None
            if name == "zotero_apply":
                run_id = validate_zotero_apply(
                    payload.get("run_id"), approved_gates=approved_gates, approved_run_id=approved_run_id,
                )
            if capabilities is not None:
                permission = "workspace_write" if plugin.side_effect == "workspace_edit" else "local_access"
                if capabilities.get("tool_policy", {}).get(permission) is not True:
                    raise ValueError(f"{name} requires the {permission} capability")
            settings = self.store.get_tool_settings()
            mode = settings["zotero_mode"]
            if mode == "demo":
                result = _demo(name, run_id)
            elif mode != "live":
                raise ValueError("zotero_mode must be demo or live")
            elif name == "run_verifier":
                result = self._run_verifier(workdir)
            else:
                result = self._run_zotero(name, payload, run_id, settings["zotero_lib_dir"], redact)
            result = redact(result)
            if name == "zotero_extract_preview" and not is_safe_run_id(result.get("run_id")):
                raise ValueError("Zotero extract preview did not return a safe run_id")
            return result
        except ValueError as exc:
            raise ValueError(redact(str(exc))) from None
        except Exception as exc:
            raise RuntimeError(redact(str(exc) or type(exc).__name__)) from None

    def _process(self, argv, workdir):
        runner = self._runner if self._runner is not None else subprocess.run
        return runner(
            argv, cwd=str(workdir), stdin=subprocess.DEVNULL, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=_PROCESS_TIMEOUT,
            shell=False, check=False,
        )

    def _zotero_result(self, argv, directory, redact):
        process = self._process(argv, directory)
        try:
            result = json.loads(process.stdout, parse_constant=_invalid_json_constant)
        except (ValueError, TypeError):
            result = None
        if process.returncode != 0:
            detail = (result.get("error") or result.get("errors")) if isinstance(result, dict) else None
            detail = redact(detail or process.stderr or result or process.stdout)
            raise RuntimeError(f"Zotero CLI exited with code {process.returncode}: {detail}")
        if not isinstance(result, dict):
            raise RuntimeError("Zotero CLI did not return a JSON object")
        return result

    def _run_zotero(self, name, payload, run_id, lib_dir, redact):
        if not lib_dir:
            raise ValueError("Configure zotero_lib_dir before using Zotero in live mode")
        directory = Path(lib_dir).expanduser().resolve()
        cli = directory / "cli.py"
        if not cli.is_file():
            raise ValueError("zotero_lib_dir must contain cli.py")

        command = name.removeprefix("zotero_").removesuffix("_preview")
        argv = [sys.executable, "-B", str(cli), command]
        if name == "zotero_apply":
            argv.extend(("--run-id", run_id))
        if name in {"zotero_recall", "zotero_extract_preview"}:
            rows = _topic_rows(payload)
            with TemporaryDirectory(prefix="workbench-topics-") as temporary:
                topics = Path(temporary) / "topics.json"
                topics.write_text(json.dumps({"topics": rows}, ensure_ascii=False, allow_nan=False), encoding="utf-8")
                argv.extend(("--topics", str(topics)))
                if name == "zotero_extract_preview":
                    argv.extend(("--dry-run", "--model-source", "registry", "--registry", str(self.registry.path)))
                return self._zotero_result([*argv, "--json"], directory, redact)
        return self._zotero_result([*argv, "--json"], directory, redact)

    def _run_verifier(self, workdir):
        if not isinstance(workdir, (str, Path)) or not str(workdir).strip():
            raise ValueError("run_verifier requires an explicit workdir in live mode")
        directory = Path(workdir).expanduser().resolve()
        if not directory.is_dir():
            raise ValueError("run_verifier workdir must be an existing directory")
        argv = [sys.executable, "-I", "-B", "-m", "unittest", "discover", "-s", "tests"]
        process = self._process(argv, directory)
        passed = process.returncode == 0
        return {
            "offline_demo": False, "passed": passed, "status": "passed" if passed else "failed",
            "returncode": process.returncode, "stdout": process.stdout, "stderr": process.stderr,
        }
