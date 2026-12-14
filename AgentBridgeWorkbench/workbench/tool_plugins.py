"""Execute the Workbench's declared local tools in demo or live mode."""

from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
from typing import Literal
from uuid import uuid4

from . import task_control
from .adapters import (
    _PROCESS_CLEANUP_S, _close_process_job, _env_timeout_seconds, _kill_process_tree, _start_process,
)
from .registry_sync import SharedRegistryBridge, _Redactor, _card_secrets, _invalid_json_constant, _read_json


@dataclass(frozen=True)
class ToolPlugin:
    name: str
    side_effect: Literal["read_only", "workspace_edit"]


PAPER_STYLE_COLLECT = "paper_style_collect"
PAPER_STYLE_PREVIEW = "paper_style_preview"
PAPER_STYLE_WRITE = "paper_style_write"
_PAPER_STYLE_TOOLS = {PAPER_STYLE_COLLECT, PAPER_STYLE_PREVIEW, PAPER_STYLE_WRITE}

_PLUGINS = {
    plugin.name: plugin for plugin in (
        ToolPlugin("zotero_status", "read_only"),
        ToolPlugin("zotero_inventory", "read_only"),
        ToolPlugin("zotero_recall", "read_only"),
        ToolPlugin("zotero_extract_preview", "read_only"),
        ToolPlugin("zotero_apply", "workspace_edit"),
        ToolPlugin("run_verifier", "read_only"),
        ToolPlugin(PAPER_STYLE_COLLECT, "read_only"),
        ToolPlugin(PAPER_STYLE_PREVIEW, "read_only"),
        ToolPlugin(PAPER_STYLE_WRITE, "workspace_edit"),
    )
}
_RUN_ID = re.compile(r"[A-Za-z0-9]{1,128}")
_PDF_TOKEN = re.compile(
    r"`([^`\r\n]+\.pdf)`|\"([^\"\r\n]+\.pdf)\"|“([^”\r\n]+\.pdf)”"
    r"|((?:[a-z]:/|~/|\.{1,2}/|/|[\w.-]+/)"
    r"(?:[^:`\",，、;；\r\n()（）<>]|\([^:`\",，、;；\r\n()（）<>]+\)|（[^:`\",，、;；\r\n()（）<>]+）)+?\.pdf)"
    r"|([\w.-]+(?:\s*(?:\([^:`\",，、;；\r\n()（）<>]+\)|（[^:`\",，、;；\r\n()（）<>]+）))?\.pdf)",
)
_TOKEN_START = r"(?<![^\s`'\"“‘([{<（【《：:,，、;；=])"
_TOKEN_END = r"(?=$|[\s`'\"”’\])}>）】》。，、,;；！？?!]|\.(?:\s|$))"
_PROCESS_TIMEOUT = _env_timeout_seconds("AGENTBRIDGE_TOOL_TIMEOUT_S", 3600)
_VERIFICATION_STREAM_CHARS = 16_000
_VERIFICATION_COMMANDS = {
    "unittest": ("-I", "-B", "-m", "unittest", "discover", "-s", "tests"),
    "pytest": ("-B", "-m", "pytest", "-p", "no:cacheprovider", "-q", "tests"),
}


def _bound_verification_output(text, limit=_VERIFICATION_STREAM_CHARS):
    if not isinstance(text, str) or len(text) <= limit:
        return text, False
    head_len = limit // 3
    tail_len = max(0, limit - head_len - 80)
    omitted = len(text) - head_len - tail_len
    marker = f"\n... [truncated {omitted} chars of {len(text)} total] ...\n"
    return f"{text[:head_len]}{marker}{text[-tail_len:] if tail_len else ''}", True


def _run_bounded_subprocess(argv, *, cwd, timeout, deadline=None):
    hard_deadline = time.monotonic() + timeout
    if deadline is not None:
        hard_deadline = min(hard_deadline, deadline)
    task_control.check(force=True)
    proc = _start_process(
        argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", shell=False,
    )
    captured = {"stdout": [], "stderr": []}

    def _drain(stream, key):
        if stream is None:
            return
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                captured[key].append(chunk)
        except OSError:
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    readers = [
        threading.Thread(target=_drain, args=(proc.stdout, "stdout"), daemon=True),
        threading.Thread(target=_drain, args=(proc.stderr, "stderr"), daemon=True),
    ]
    for thread in readers:
        thread.start()
    try:
        timed_out = False
        remaining = hard_deadline - time.monotonic()
        if remaining <= 0:
            timed_out = True
        else:
            while True:
                try:
                    proc.wait(timeout=min(task_control.POLL_S, remaining) if task_control.active() else remaining)
                    break
                except subprocess.TimeoutExpired:
                    remaining = hard_deadline - time.monotonic()
                    if not task_control.active() or remaining <= 0:
                        timed_out = True
                        break
                    task_control.check(force=True)
        if not timed_out:
            for thread in readers:
                remaining = hard_deadline - time.monotonic()
                while remaining > 0 and thread.is_alive():
                    thread.join(timeout=min(task_control.POLL_S, remaining) if task_control.active() else remaining)
                    if not task_control.active():
                        break
                    task_control.check(force=True)
                    remaining = hard_deadline - time.monotonic()
                if thread.is_alive():
                    timed_out = True
                    break
        if timed_out:
            _kill_process_tree(proc, time.monotonic() + _PROCESS_CLEANUP_S)
            for thread in readers:
                thread.join(timeout=0.1)
            raise subprocess.TimeoutExpired(
                argv, timeout,
                output="".join(captured["stdout"]),
                stderr="".join(captured["stderr"]),
            )
        return subprocess.CompletedProcess(
            argv, proc.returncode, "".join(captured["stdout"]), "".join(captured["stderr"]),
        )
    except BaseException:
        if proc.poll() is None or any(t.is_alive() for t in readers):
            _kill_process_tree(proc, time.monotonic() + _PROCESS_CLEANUP_S)
        raise
    finally:
        _close_process_job(proc)


class _ToolDeadlineExceeded(TimeoutError):
    pass


def validate_verification_commands(commands):
    if (not isinstance(commands, list) or not commands
            or any(not isinstance(name, str) or name not in _VERIFICATION_COMMANDS for name in commands)
            or len(set(commands)) != len(commands)):
        raise ValueError("verification_commands must be a nonempty list of distinct supported suites (unittest, pytest)")
    return commands


def _verification_receipt(commands, *, demo=False, legacy_demo=False):
    passed = (legacy_demo if demo else all(command["passed"] for command in commands))
    failure = next((command for command in commands if not command["passed"]), None)
    receipt = {
        "offline_demo": demo, "executed": any(command["executed"] for command in commands),
        "passed": passed, "status": "passed" if passed else "demo_only" if demo else "failed",
        "returncode": 0 if passed else failure["returncode"], "commands": commands,
    }
    if len(commands) == 1:
        receipt.update(stdout=commands[0]["stdout"], stderr=commands[0]["stderr"])
    return receipt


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


def _style_request(payload):
    if "clues" not in payload:
        return payload, 0
    from .workflow_v3 import _structured

    clues = payload["clues"]
    if not isinstance(clues, dict):
        raise ValueError("The style request parser must return a JSON object")
    request = _structured(payload.get("request"))
    settings = {key: value for key, value in clues.items() if key in {"target_journal", "search_terms"}}
    if "timeout_s" in payload:
        settings["timeout_s"] = payload["timeout_s"]
    if isinstance(request, dict):
        settings.update((key, request[key]) for key in ("target_journal", "search_terms", "benchmarks", "timeout_s")
                        if key in request)
        if "benchmarks" in settings:
            return settings, 0
        request = json.dumps(request, ensure_ascii=False)
    submitted = request.casefold().replace("\\", "/") if isinstance(request, str) else ""
    pdf_tokens = {next(value for value in match.groups() if value is not None)
                  for match in _PDF_TOKEN.finditer(submitted)
                  if re.match(_TOKEN_END, submitted[match.end():]) or match.group(1) or match.group(2) or match.group(3)}
    candidates = clues.get("benchmarks", [])
    if not isinstance(candidates, list):
        raise ValueError("Style benchmarks parsed from the request must be an array")
    accepted = []
    for clue in candidates:
        if isinstance(clue, dict):
            if "pdf_path" in clue:
                continue  # Structured author input may use aliases. Model clues use the declared fields.
            clue = {key: clue[key] for key in ("path", "doi", "title", "journal") if key in clue
                    and (key in ("path", "doi") or (isinstance(clue[key], str) and clue[key].casefold() in submitted))}
        locations = ([clue[key] for key in ("path", "doi") if clue.get(key)] if isinstance(clue, dict) else [clue])
        if locations and all(_matches_style_benchmark(item, submitted, pdf_tokens) for item in locations):
            accepted.append(clue)
    return {**settings, "benchmarks": accepted}, len(candidates) - len(accepted)


def _matches_style_benchmark(item, submitted, pdf_tokens):
    if not isinstance(item, str) or not (value := item.strip().casefold().replace("\\", "/")):
        return False
    if value.endswith(".pdf"):
        return value in pdf_tokens
    # A DOI may be supplied as a link or as a bare identifier. Match the
    # complete token so a shortened DOI cannot redirect collection.
    doi_link = r"(?:https?://(?:dx\.)?doi\.org/)?" if value.startswith("10.") else ""
    return re.search(_TOKEN_START + doi_link + re.escape(value) + _TOKEN_END, submitted) is not None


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
        config = node.get("config", {})
        return self.run(
            name, payload, capabilities=capabilities, workdir=config.get("workdir"),
            approved_gates=payload.get("approved_gates", ()), approved_run_id=payload.get("approved_run_id"),
            verification_commands=config.get("verification_commands"),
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

    def run(self, name, payload=None, *, approved_gates=(), approved_run_id=None, workdir=None, capabilities=None,
            verification_commands=None, deadline=None):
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
            if name in _PAPER_STYLE_TOOLS:
                if name == PAPER_STYLE_WRITE and not (capabilities or {}).get("tool_policy", {}).get("workspace_write"):
                    raise ValueError("paper_style_write requires the workspace_write capability")
                return redact(self._run_paper_style(name, payload, workdir, approved_gates, deadline=deadline))
            settings = self.store.get_tool_settings()
            mode = settings.get("verification_mode", "demo") if name == "run_verifier" else settings["zotero_mode"]
            if name == "run_verifier" and mode in ("live", "demo"):
                commands = (["unittest"] if verification_commands is None
                            else validate_verification_commands(verification_commands))
                if mode == "demo":
                    result = _verification_receipt([
                        self._command_receipt(suite, executed=False) for suite in commands
                    ], demo=True, legacy_demo=verification_commands is None)
                else:
                    result = self._run_verifier(workdir, commands, deadline=deadline)
            elif mode == "demo":
                result = _demo(name, run_id)
            elif mode != "live":
                raise ValueError("zotero_mode must be demo or live")
            else:
                result = self._run_zotero(name, payload, run_id, settings["zotero_lib_dir"], redact, deadline=deadline)
            result = redact(result)
            if name == "zotero_extract_preview" and not is_safe_run_id(result.get("run_id")):
                raise ValueError("Zotero extract preview did not return a safe run_id")
            return result
        except ValueError as exc:
            raise ValueError(redact(str(exc))) from None
        except Exception as exc:
            raise RuntimeError(redact(str(exc) or type(exc).__name__)) from None

    @staticmethod
    def _run_paper_style(name, payload, workdir, approved_gates, *, deadline):
        from .workflow_v3 import _paper_tx, _read_write_approval_record

        root = _paper_tx()._workdir(workdir)
        if name == PAPER_STYLE_COLLECT:
            from .paper_style_sources import collect_paper_style_sources

            request, dropped = _style_request(payload)
            result = collect_paper_style_sources(
                root, request.get("target_journal"), benchmarks=request.get("benchmarks", ()),
                search_terms=request.get("search_terms", ""), timeout=request.get("timeout_s"), deadline=deadline,
            )
            if dropped:
                diagnostic = {"source": "benchmark", "message": f"Ignored {dropped} clues absent from the author request."}
                result = {**result, "diagnostics": [*result["diagnostics"], diagnostic]}
            return result
        from .paper_style_profile import apply_profile, preview_profile

        if name == PAPER_STYLE_PREVIEW:
            return preview_profile(root, payload.get("markdown", payload.get("input")))
        approval = payload.get("write_approval")
        record = _read_write_approval_record(approval)
        if record["gate_id"] not in approved_gates or record["workdir"] != str(root):
            raise ValueError("paper_style_write requires the approved checkpoint for this project")
        preview = record.get("preview")
        if not isinstance(preview, dict) or preview.get("workdir") != str(root):
            raise ValueError("Style profile preview does not match the approved workdir")
        return {**apply_profile(root, preview.get("plan")), "op_id": approval["op_id"]}

    def _process(self, argv, workdir, *, deadline=None):
        timeout = _PROCESS_TIMEOUT if deadline is None else min(_PROCESS_TIMEOUT, deadline - time.monotonic())
        if timeout <= 0:
            raise _ToolDeadlineExceeded("Tool deadline exceeded before execution.")
        if self._runner is not None:
            return self._runner(
                argv, cwd=str(workdir), stdin=subprocess.DEVNULL, capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=timeout,
                shell=False, check=False,
            )
        return _run_bounded_subprocess(argv, cwd=str(workdir), timeout=timeout, deadline=deadline)

    def _zotero_result(self, argv, directory, redact, *, deadline=None):
        process = self._process(argv, directory, deadline=deadline)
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

    def _run_zotero(self, name, payload, run_id, lib_dir, redact, *, deadline=None):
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
                return self._zotero_result([*argv, "--json"], directory, redact, deadline=deadline)
        return self._zotero_result([*argv, "--json"], directory, redact, deadline=deadline)

    @staticmethod
    def _command_receipt(name, *, executed, returncode=None, stdout="", stderr="", **details):
        return {
            "name": name, "argv": [sys.executable, *_VERIFICATION_COMMANDS[name]],
            "executed": executed, "passed": executed and returncode == 0,
            "returncode": returncode, "stdout": stdout, "stderr": stderr, **details,
        }

    def _run_verifier(self, workdir, commands, *, deadline=None):
        if not isinstance(workdir, (str, Path)) or not str(workdir).strip():
            raise ValueError("run_verifier requires an explicit workdir in live mode")
        directory = Path(workdir).expanduser().resolve()
        if not directory.is_dir():
            raise ValueError("run_verifier workdir must be an existing directory")
        receipts = []
        for name in commands:
            receipt = self._command_receipt(name, executed=False)
            try:
                process = self._process(receipt["argv"], directory, deadline=deadline)
            except _ToolDeadlineExceeded as exc:
                receipt["error"] = str(exc)
            except subprocess.TimeoutExpired as exc:
                receipt.update(executed=True, timed_out=True, error=f"Command exceeded its {exc.timeout:g}s timeout.")
                raw_lengths = {}
                truncated = False
                for stream in ("stdout", "stderr"):
                    output = getattr(exc, stream) or ""
                    decoded = output.decode("utf-8", errors="replace") if isinstance(output, bytes) else output
                    bounded, was_truncated = _bound_verification_output(decoded)
                    receipt[stream] = bounded
                    raw_lengths[stream] = len(decoded)
                    truncated = truncated or was_truncated
                if truncated:
                    receipt["output_truncated"] = True
                    receipt["original_output_chars"] = raw_lengths
            else:
                bounded_out, out_trunc = _bound_verification_output(process.stdout)
                bounded_err, err_trunc = _bound_verification_output(process.stderr)
                receipt.update(executed=True, passed=process.returncode == 0, returncode=process.returncode,
                               stdout=bounded_out, stderr=bounded_err)
                if out_trunc or err_trunc:
                    receipt["output_truncated"] = True
                    receipt["original_output_chars"] = {
                        "stdout": len(process.stdout), "stderr": len(process.stderr),
                    }
            receipts.append(receipt)
        return _verification_receipt(receipts)
