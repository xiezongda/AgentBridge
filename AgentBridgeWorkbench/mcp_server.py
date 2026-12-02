"""Expose local Workbench workflows through MCP's newline-delimited stdio transport."""

from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
from queue import Queue
import sys
from threading import Event, Lock, Thread
from typing import TextIO

PROJECT_DIR = Path(__file__).resolve().parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from workbench.registry_sync import SafeArgumentParser, SharedRegistryBridge
from workbench.session_runtime import SessionRuntime, graceful_worker_signals
from workbench.storage import WorkbenchStore
from workbench.workflow_v3 import compile_intent_to_v3


PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
APP_URI = "ui://agentbridge/workbench.html"
APP_MIME = "text/html;profile=mcp-app"
DEFAULT_APP_HTML = PROJECT_DIR / "mcp_app" / "workbench_app.html"
STRING = {"type": "string"}
INTEGER = {"type": "integer"}
OBJECT = {"type": "object"}
BOOLEAN = {"type": "boolean"}
OVERRIDES = {
    "type": "object",
    "description": "Bindings keyed by node ID or role, with a card_id or effort.",
    "additionalProperties": {
        "type": "object",
        "properties": {"card_id": STRING, "effort": STRING},
        "additionalProperties": False,
    },
}

_INLINE_UI = {"ui": {"resourceUri": APP_URI}}
_WORKBENCH_ENTRYPOINTS = {
    "ui": {"resourceUri": APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "AgentBridge 工作台"},
            {"type": "global", "title": "AgentBridge"},
        ]
    },
}
_APP_ONLY = {"ui": {"visibility": ["app"]}}
_APP_AND_MODEL = {"ui": {"visibility": ["app", "model"]}}
_HARNESS = {"type": "string", "description": "Source label for the turn, such as Codex or Antigravity."}
_WORKFLOW_CALLS = frozenset({"run_flow", "resume_flow", "retry_flow", "continue_session"})
_QUERY_TOOLS = frozenset({
    "get_session", "get_thread", "list_threads", "list_flows", "list_project_flows", "open_workbench",
    "get_usage_metrics", "list_models", "app_workbench_snapshot",
})
_QUERY_GRACE_SECONDS = 0.25
_GATE_PREVIEW_LIMIT = 4000
_GATE_REVIEW_FIELDS = ("comparisons", "changes", "review_notes", "final_text")
_INSTRUCTIONS = (
    "Use list_threads or get_thread to retrieve the thread_id for an existing Workbench conversation. "
    "Create a thread with manage_thread when the user wants a new shared conversation. "
    "Pass thread_id and your harness name to run_flow to keep context across Workbench hosts or switch flows. "
    "Keep session_id to continue the same finished session with continue_session and fresh user_input. "
    "Use resume_flow for a pending human checkpoint with the user's decision. "
    "If preview_core_truncated is true, review the full preview from get_session before approval. "
    "When the full preview includes full_preview_sha256, pass it when relaying approve for that checkpoint. "
    "In paper_iterative_revision_flow, relay approve only for the author's explicit verbatim decisions or exact final text. "
    "For a new draft or any request to adjust formatting, polish, or rewrite, relay decision=revise without writing, then "
    "send the verbatim draft through author_polish for Astra fact checking and Neon Word-style comparisons and wait for "
    "the author's confirmation. Never put your own unreviewed wording into MERGE or approve it. Handle one section_id per "
    "revision turn. After writing and showing its .diff, stop and wait for the author to sign off on that section. "
    "Start another section only on an explicit author request."
)


def _tool(name, description, properties=None, required=(), *, title=None, meta=None, **rules):
    spec = {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties or {},
            "required": list(required),
            "additionalProperties": False,
            **rules,
        },
    }
    if title:
        spec["title"] = title
    if meta:
        spec["_meta"] = meta
    return spec


TOOLS = {
    tool["name"]: tool for tool in (
        _tool("list_flows", "List saved Workbench flows and their format versions."),
        _tool(
            "run_flow",
            "Start a saved Workbench flow, a project binding, or an inline V3 workflow. "
            "Pass an existing thread_id to share conversation context across clients and workflows.",
            {"flow_id": STRING, "flow_ref": {"type": ["string", "object"]},
             "input": STRING, "user_input": STRING, "workdir": STRING, "project_id": STRING,
             "model_overrides": OVERRIDES, "thread_id": STRING, "harness": _HARNESS},
            meta=_APP_AND_MODEL,
            allOf=[
                {"anyOf": [{"required": ["flow_id"]}, {"required": ["flow_ref"]}, {"required": ["project_id"]}]},
                {"not": {"required": ["flow_id", "flow_ref"]}},
                {"oneOf": [{"required": ["input"]}, {"required": ["user_input"]}]},
            ],
        ),
        _tool(
            "resume_flow",
            "Relay the human's decision for a paused checkpoint. Pass its checkpoint_id. "
            "If preview_core_truncated is true, review get_session before approval. "
            "Pass full_preview_sha256 when supplied with the full preview.",
            {"session_id": STRING, "checkpoint_id": STRING, "user_input": STRING,
             "model_overrides": OVERRIDES, "full_preview_sha256": STRING,
             "decision": {"type": "string", "enum": ["approve", "reject", "revise"]}},
            ("session_id", "decision"),
        ),
        _tool(
            "retry_flow",
            "Retry a failed V3 session from its failed node without re-running already completed nodes. Supports model_overrides to switch model or effort.",
            {"session_id": STRING, "user_input": STRING, "model_overrides": OVERRIDES},
            ("session_id",),
        ),
        _tool("get_session", "Read a persistent session, its trace, and the full preview of its pending checkpoint.",
              {"session_id": STRING}, ("session_id",)),
        _tool("list_threads", "List shared Workbench conversations and their reusable thread IDs.",
              meta=_APP_AND_MODEL),
        _tool("get_thread", "Read a shared Workbench conversation and its entries by thread_id.",
              {"thread_id": STRING}, ("thread_id",), meta=_APP_AND_MODEL),
        _tool(
            "manage_thread",
            "Create, rename, clear, or delete a shared Workbench conversation. "
            "Create accepts optional title, project_id and workdir. Rename requires thread_id and title. "
            "Clear and delete require thread_id.",
            {"action": {"type": "string", "enum": ["create", "rename", "clear", "delete"]},
             "thread_id": STRING, "title": STRING, "project_id": STRING, "workdir": STRING},
            ("action",), meta=_APP_AND_MODEL,
        ),
        _tool(
            "continue_session", "Send fresh user_input to a finished workflow session and keep its thread_id.",
            {"session_id": STRING, "user_input": STRING, "model_overrides": OVERRIDES, "harness": _HARNESS},
            ("session_id", "user_input"), meta=_APP_AND_MODEL,
        ),
        _tool("list_models", "Read the redacted shared models, bindings, and profiles."),
        _tool(
            "switch_model_binding", "Set a shared global or per-project role binding.",
            {"role": STRING, "card_id": STRING, "effort": STRING, "project_id": STRING},
            ("role", "card_id"),
        ),
        _tool("activate_model_profile", "Activate an explicitly saved profile.",
              {"name": STRING, "profile": STRING},
              oneOf=[{"required": ["name"]}, {"required": ["profile"]}]),
        _tool(
            "compile_intent_flow", "Compile a v3 workflow and save it unless save_as_template is false.",
            {"intent": OBJECT, "save_as_template": {**BOOLEAN, "default": True}, "template_id": STRING,
             "name": STRING, "goal": STRING, "steps": {"type": "array", "items": OBJECT}},
            oneOf=[{"required": ["intent"]}, {"required": ["name", "goal", "steps"]}],
        ),
        _tool(
            "bind_project_flow", "Bind a project to a saved v3 workflow and optionally set shared role overrides.",
            {"project_id": STRING, "flow_id": STRING, "role_overrides": {
                "type": "object",
                "additionalProperties": {
                    "type": "object", "properties": {"card_id": STRING, "effort": STRING},
                    "required": ["card_id"], "additionalProperties": False,
                },
            }},
            ("project_id", "flow_id"),
        ),
        _tool(
            "clone_flow", "Clone an existing saved flow in the Flow Library into a new editable flow template.",
            {
                "source_flow_id": STRING,
                "name": STRING,
                "description": STRING,
                "category": {"type": "string", "enum": ["literature", "research", "engineering", "custom"]},
                "template_id": STRING,
            },
            ("source_flow_id",),
        ),
        _tool(
            "get_usage_metrics",
            "Read per-node and per-session token consumption, cache hit rates, latencies, and optimization hints.",
            {"session_id": STRING, "flow_id": STRING, "card_id": STRING, "limit": INTEGER},
            title="节点消耗监控",
            meta=_INLINE_UI,
        ),
        _tool(
            "open_workbench",
            "Open the interactive AgentBridge Workbench UI (token monitor, human gate approvals, shared model switch, and flow library).",
            {
                "tab": {"type": "string", "enum": ["monitor", "sessions", "models", "flows"]},
                "session_id": STRING,
                "flow_id": STRING,
            },
            title="AgentBridge 工作台",
            meta=_WORKBENCH_ENTRYPOINTS,
        ),
        _tool(
            "app_workbench_snapshot",
            "Fetch fresh Workbench monitor, sessions, threads, models, flows, and groups for the MCP App UI.",
            {"flow_id": STRING, "card_id": STRING, "session_id": STRING, "limit": INTEGER},
            meta=_APP_ONLY,
        ),
        _tool(
            "app_clear_usage_metrics",
            "Clear stored node usage metrics from the MCP App UI.",
            {"session_id": STRING},
            meta=_APP_ONLY,
        ),
    )
}


class _InvalidParams(ValueError):
    """The MCP request does not match its tool schema."""


def _validate(value, schema, label):
    types = {"string": str, "integer": int, "object": dict, "array": list, "boolean": bool}
    expected = schema.get("type")
    expected = [expected] if isinstance(expected, str) else expected
    if expected and type(value) not in tuple(types[name] for name in expected):
        raise _InvalidParams(f"Invalid {label}.")
    if "enum" in schema and value not in schema["enum"]:
        raise _InvalidParams(f"Invalid {label}.")
    if isinstance(value, list) and "items" in schema:
        for item in value:
            _validate(item, schema["items"], label)
    if not isinstance(value, dict):
        return
    required = schema.get("required", ())
    if any(key not in value for key in required):
        raise _InvalidParams(f"Missing required field in {label}.")
    for group in (schema, *schema.get("allOf", ())):
        alternatives = group.get("oneOf", ())
        if alternatives and sum(all(key in value for key in option["required"])
                                for option in alternatives) != 1:
            raise _InvalidParams(f"Invalid combination of fields in {label}.")
        alternatives = group.get("anyOf", ())
        if alternatives and not any(all(key in value for key in option["required"]) for option in alternatives):
            raise _InvalidParams(f"Missing required field in {label}.")
        excluded = group.get("not", {}).get("required", ())
        if excluded and all(key in value for key in excluded):
            raise _InvalidParams(f"Invalid combination of fields in {label}.")
    properties = schema.get("properties", {})
    additional = schema.get("additionalProperties", True)
    for key, item in value.items():
        if key in properties:
            _validate(item, properties[key], key)
        elif additional is False:
            raise _InvalidParams(f"Unexpected field in {label}.")
        elif isinstance(additional, dict):
            _validate(item, additional, label)


def _error(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _invalid_constant(token):
    raise ValueError(f"Invalid JSON constant: {token}")


def _display_preview(value):
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)


def _compact_gate_preview(value):
    """Show review content before paper baseline and file-integrity metadata."""
    folded = False
    core_truncated = False
    if isinstance(value, dict):
        core = {key: value[key] for key in _GATE_REVIEW_FIELDS if key in value}
        details_keys = {"baselines"} if core else set()
        if core and "section_id" in value and "operation_type" in value:
            details_keys.update(("source", "evidence"))
        if "final_text" in core and core["final_text"] == value.get("reference_section"):
            details_keys.add("reference_section")
        core.update((key, item) for key, item in value.items() if key not in core and key not in details_keys)
        details = {key: item for key, item in value.items() if key in details_keys}
        core_truncated = len(_display_preview(core)) > _GATE_PREVIEW_LIMIT
        baselines = details.get("baselines")
        if isinstance(baselines, dict) and len(_display_preview({**core, **details})) > _GATE_PREVIEW_LIMIT:
            folded_baselines = {
                path: {key: item for key, item in baseline.items() if key != "text"}
                if isinstance(baseline, dict) else baseline
                for path, baseline in baselines.items()
            }
            if folded_baselines != baselines:
                details["baselines"] = folded_baselines
                folded = True
        value = {**core, **details}
    preview = None if value is None else _display_preview(value)
    truncated = preview is not None and len(preview) > _GATE_PREVIEW_LIMIT
    if not isinstance(value, dict):
        core_truncated = truncated
    return {
        "preview": preview[:_GATE_PREVIEW_LIMIT].rstrip() + "\n…" if truncated else preview,
        "preview_core_truncated": core_truncated,
        "preview_baseline_text_folded": folded,
        "preview_details_truncated": truncated and not core_truncated,
    }


def _full_preview_sha256(session_id, checkpoint_id, preview):
    data = json.dumps([session_id, checkpoint_id, preview], sort_keys=True, separators=(",", ":"))
    return sha256(data.encode("ascii")).hexdigest()


class GlobalMCPServer:
    def __init__(self, runtime: SessionRuntime, registry: SharedRegistryBridge):
        self.runtime = runtime
        self.registry = registry

    def _redact(self, value, *, redact_keys=True):
        return self.registry.redact_secrets(
            value, redact_keys=redact_keys, extra_cards=self.runtime.store.list_model_cards(),
        )

    def _invoke(self, name, args):
        if name == "list_flows":
            return {"flows": self.runtime.list_flows()}
        if name == "run_flow":
            return self.runtime.start_session(
                args.get("flow_id", args.get("flow_ref")), args.get("user_input", args.get("input")),
                model_overrides=args.get("model_overrides"), workdir=args.get("workdir"),
                project_id=args.get("project_id"), thread_id=args.get("thread_id"), harness=args.get("harness"),
            )
        if name == "resume_flow":
            def check_preview(session_id, gate):
                preview = self._redact(gate.get("preview"))
                if _compact_gate_preview(preview)["preview_core_truncated"] and (
                    args.get("full_preview_sha256") != _full_preview_sha256(session_id, gate["checkpoint_id"], preview)
                ):
                    raise ValueError("Approval preview is truncated. Review the full preview from get_session and "
                                     "pass its full_preview_sha256 for this checkpoint.")

            return self.runtime.resume_session(
                args["session_id"], decision=args["decision"], checkpoint_id=args.get("checkpoint_id"),
                user_input=args.get("user_input", ""), model_overrides=args.get("model_overrides"),
                approval_preview_check=check_preview,
            )
        if name == "retry_flow":
            return self.runtime.retry_session(
                args["session_id"],
                model_overrides=args.get("model_overrides"),
                user_input=args.get("user_input", ""),
            )
        if name == "get_session":
            session = self.runtime.get_session(args["session_id"])
            if session is None:
                raise KeyError(args["session_id"])
            return session
        if name == "list_threads":
            return {"threads": self.runtime.store.list_threads()}
        if name == "get_thread":
            thread_id = args["thread_id"]
            thread = self.runtime.store.get_thread(thread_id)
            if thread is None:
                raise KeyError(thread_id)
            return {"thread": thread}
        if name == "manage_thread":
            return self._manage_thread(args)
        if name == "continue_session":
            return self.runtime.continue_session(
                args["session_id"], user_input=args["user_input"],
                model_overrides=args.get("model_overrides"), harness=args.get("harness"),
            )
        if name == "switch_model_binding":
            self.registry.bind_role(
                args["role"], args["card_id"], effort=args.get("effort"), project_id=args.get("project_id"),
            )
        if name == "activate_model_profile":
            self.registry.activate_profile(args.get("name", args.get("profile")))
        if name == "bind_project_flow":
            return self.runtime.bind_project_flow(
                args["project_id"], args["flow_id"], role_overrides=args.get("role_overrides"),
            )
        if name == "clone_flow":
            created = self.runtime.clone_flow(
                args["source_flow_id"],
                name=args.get("name"),
                description=args.get("description"),
                category=args.get("category"),
                template_id=args.get("template_id"),
            )
            return {
                "template": created,
                "template_id": created["id"],
                "flow_id": created["id"],
                "workflow": created["workflow"],
            }
        if name == "get_usage_metrics":
            limit = args.get("limit", 500)
            return {
                "view": "monitor",
                **self.runtime.get_usage_metrics(
                    session_id=args.get("session_id"),
                    flow_id=args.get("flow_id"),
                    card_id=args.get("card_id"),
                    limit=limit,
                ),
            }
        if name in ("open_workbench", "app_workbench_snapshot"):
            return self._workbench_snapshot(
                tab=args.get("tab") or "monitor",
                flow_id=args.get("flow_id"),
                card_id=args.get("card_id"),
                session_id=args.get("session_id"),
                limit=args.get("limit", 500),
            )
        if name == "app_clear_usage_metrics":
            session_id = args.get("session_id")
            if session_id is not None and not str(session_id).strip():
                raise ValueError("session_id must not be blank.")
            self.runtime.clear_usage_metrics(session_id=session_id)
            return {"ok": True}
        if name == "compile_intent_flow":
            intent = args.get("intent")
            if intent is None:
                intent = {key: args[key] for key in ("name", "goal", "steps")}
            workflow = compile_intent_to_v3(intent)
            result = {"workflow": workflow}
            if args.get("save_as_template", True):
                fields = {"id": args["template_id"]} if "template_id" in args else {}
                if self._redact(fields) != fields:
                    raise ValueError("Template IDs must not contain stored credentials.")
                template = self.runtime.store.create_template({
                    **fields, "name": self._redact(workflow["name"]), "workflow": self._redact(workflow),
                })
                result.update(template=template, template_id=template["id"])
            return result
        return self.registry.snapshot()

    def _manage_thread(self, args):
        store = self.runtime.store
        action = args["action"]
        if action == "create":
            fields = self._redact({
                field: args[field] for field in ("title", "project_id", "workdir") if field in args
            }, redact_keys=False)
            return {"thread": store.create_thread(**fields)}
        thread_id = args.get("thread_id")
        if thread_id is None:
            raise ValueError("thread_id is required for this action.")
        if action == "rename":
            title = self._redact(args.get("title"))
            return {"thread": store.rename_thread(thread_id, title)}
        if action == "clear":
            store.clear_thread_entries(thread_id)
        elif action == "delete":
            store.delete_thread(thread_id)
        return {"ok": True}

    def _flow_model_node(self, workflow, node, workbench_cards):
        cfg = node.get("config") or {}
        role = cfg.get("role")
        card_id = cfg.get("card_id")
        node_effort = cfg.get("effort_override") or None
        resolved = None
        if role or card_id:
            options = {
                "project_id": cfg.get("project_id", workflow.get("project_id")),
                "card_override": card_id,
                "effort_override": node_effort,
                "workbench_cards": workbench_cards,
            }
            if profile := cfg.get("profile", workflow.get("profile")):
                options["profile"] = profile
            try:
                resolved = self.registry.resolve_role(role, **options)
            except ValueError:
                resolved = None
        effort_source = (
            "node_override" if node_effort
            else (resolved.get("effort_source") if resolved else ("model_card" if card_id else None))
        )
        return {
            "id": node.get("id"),
            "label": node.get("label") or node.get("id"),
            "role": role,
            "card_id": card_id,
            "effort": node_effort,
            "resolved_card_id": resolved.get("card_id") if resolved else card_id,
            "resolved_effort": resolved.get("effort") if resolved else node_effort,
            "effort_source": effort_source,
        }

    def _workbench_snapshot(self, *, tab="monitor", flow_id=None, card_id=None, session_id=None, limit=500):
        metrics = self.runtime.get_usage_metrics(flow_id=flow_id, card_id=card_id, limit=limit)
        metrics_compact = {k: v for k, v in metrics.items() if k != "metrics"}
        workbench_cards = self.runtime.store.list_model_cards()
        flows = [
            {
                "id": item["id"],
                "name": item.get("name") or item["id"],
                "description": item.get("description") or item.get("workflow", {}).get("goal") or "",
                "format_version": item.get("format_version", 2),
                "group_ids": item.get("group_ids", []),
                "node_count": len(item.get("workflow", {}).get("nodes") or []),
                "turn_timeout_s": (item.get("workflow", {}).get("schedule") or {}).get("turn_timeout_s"),
                "model_nodes": [
                    self._flow_model_node(item.get("workflow") or {}, node, workbench_cards)
                    for node in (item.get("workflow", {}).get("nodes") or [])
                    if node.get("type") == "model"
                ],
            }
            for item in self.runtime.list_flows()
            if item.get("format_version") == 3
        ]
        recent_sessions = self.runtime.list_sessions()[:25]
        if session_id and all(item["session_id"] != session_id for item in recent_sessions):
            try:
                selected = self.runtime.get_session(session_id)
            except KeyError:
                selected = None
            if selected is not None:
                recent_sessions = [selected, *recent_sessions]
        sessions = [
            {
                "session_id": item["session_id"],
                "flow_id": item.get("flow_id"),
                "flow_name": (item.get("workflow_snapshot") or {}).get("name") or item.get("flow_id"),
                "status": item.get("status"),
                "thread_id": item.get("thread_id"),
                "harness": item.get("harness"),
                "gate_id": item.get("gate_id"),
                "checkpoint_id": item.get("checkpoint_id"),
                "prompt_summary": item.get("prompt_summary"),
                **_compact_gate_preview(item.get("preview")),
                "error_message": item.get("error_message"),
                "failed_node": item.get("failed_node"),
                "can_retry": bool(item.get("can_retry")),
                "can_continue": bool(item.get("can_continue")),
                "updated_at": item.get("updated_at"),
                "usage_summary": item.get("usage_summary"),
                "active_bindings": item.get("active_bindings"),
            }
            for item in recent_sessions
        ]
        return {
            "view": tab,
            "selected_session_id": session_id,
            "metrics": metrics_compact,
            "models": self.registry.snapshot(),
            "flows": flows,
            "groups": self.runtime.store.list_flow_groups(),
            "sessions": sessions,
            "threads": self.runtime.store.list_threads(),
        }

    def _read_app_html(self):
        override = os.environ.get("AGENTBRIDGE_MCP_APP_HTML")
        path = Path(override) if override else DEFAULT_APP_HTML
        if not path.is_file():
            raise FileNotFoundError(f"MCP App HTML not found: {path.name}")
        return path.read_text(encoding="utf-8")

    def _call(self, params):
        name = params.get("name")
        args = params.get("arguments", {})
        if not isinstance(name, str) or name not in TOOLS:
            raise _InvalidParams("Unknown tool.")
        _validate(args, TOOLS[name]["inputSchema"], "tool arguments")
        try:
            payload = self._invoke(name, args)
            is_error = False
        except (KeyError, ValueError, OSError, RuntimeError) as exc:
            payload = {"error": str(exc)}
            is_error = True
        safe_payload = self._redact(payload)
        if (not is_error and name in _WORKFLOW_CALLS | {"get_session"}
                and safe_payload.get("status") == "awaiting_human"
                and _compact_gate_preview(safe_payload.get("preview"))["preview_core_truncated"]):
            safe_payload["full_preview_sha256"] = _full_preview_sha256(
                safe_payload["session_id"], safe_payload["checkpoint_id"], safe_payload["preview"],
            )
        content = json.dumps(safe_payload, ensure_ascii=False, allow_nan=False)
        result = {"content": [{"type": "text", "text": content}], "isError": is_error}
        if isinstance(safe_payload, dict):
            result["structuredContent"] = safe_payload
        return result

    def _handle(self, message):
        if (not isinstance(message, dict) or message.get("jsonrpc") != "2.0"
                or not isinstance(message.get("method"), str)):
            return _error(None, -32600, "Invalid Request")
        if "id" not in message:
            return None
        request_id = message["id"]
        if type(request_id) not in (str, int):
            return _error(None, -32600, "Invalid Request")
        params = message.get("params", {})
        if not isinstance(params, dict):
            return _error(request_id, -32602, "Invalid params")
        method = message["method"]
        try:
            if method == "initialize":
                version = params.get("protocolVersion", PROTOCOL_VERSIONS[0])
                if not isinstance(version, str):
                    raise _InvalidParams("protocolVersion must be a string.")
                result = {
                    "protocolVersion": version if version in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                    },
                    "serverInfo": {"name": "agentbridge-workbench", "version": "3.1.0"},
                    "instructions": _INSTRUCTIONS,
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": list(TOOLS.values())}
            elif method == "tools/call":
                result = self._call(params)
            elif method == "resources/list":
                result = {
                    "resources": [{
                        "uri": APP_URI,
                        "name": "AgentBridge Workbench",
                        "description": "AgentBridge 交互式工作台（消耗监控 / 人工审批 / 模型总开关 / 流程库）。",
                        "mimeType": APP_MIME,
                        "_meta": {"ui": {"prefersBorder": False}},
                    }]
                }
            elif method == "resources/read":
                uri = params.get("uri")
                if not isinstance(uri, str) or uri != APP_URI:
                    raise _InvalidParams("Unknown resource URI.")
                result = {
                    "contents": [{
                        "uri": APP_URI,
                        "mimeType": APP_MIME,
                        "text": self._read_app_html(),
                        "_meta": {"ui": {"prefersBorder": False}},
                    }]
                }
            else:
                return _error(request_id, -32601, "Method not found")
        except _InvalidParams as exc:
            return _error(request_id, -32602, str(exc))
        except Exception:
            return _error(request_id, -32603, "Internal error")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def handle_request(self, message):
        """Process a JSON-RPC request, returning None for notifications."""
        response = self._handle(message)
        return self._redact(response) if response is not None else None

    def serve_stdio(self, stdin: TextIO | None = None, stdout: TextIO | None = None):
        stdin = sys.stdin if stdin is None else stdin
        stdout = sys.stdout if stdout is None else stdout
        jobs = Queue()
        output_lock = Lock()

        def reply(response):
            if response is not None:
                with output_lock:
                    stdout.write(json.dumps(response, allow_nan=False, separators=(",", ":")) + "\n")
                    stdout.flush()

        def execute_workflows():
            for message, done in iter(jobs.get, (None, None)):
                try:
                    try:
                        response = self.handle_request(message)
                    except Exception:
                        request_id = message.get("id")
                        response = _error(request_id if type(request_id) in (str, int) else None, -32603, "Internal error")
                    reply(response)
                finally:
                    done.set()

        worker = Thread(target=execute_workflows, name="mcp-workflow", daemon=True)
        worker.start()
        last_execution = None
        for line in stdin:
            try:
                message = json.loads(line, parse_constant=_invalid_constant)
            except ValueError:
                reply(self._redact(_error(None, -32700, "Parse error")))
                continue
            params = message.get("params") if isinstance(message, dict) else None
            if isinstance(params, dict) and message.get("method") == "tools/call" and "id" in message:
                name = params.get("name")
                if isinstance(name, str) and (name in _WORKFLOW_CALLS or (
                    last_execution is not None and not last_execution.is_set() and name in TOOLS and name not in _QUERY_TOOLS
                )):
                    last_execution = Event()
                    jobs.put((message, last_execution))
                    continue
            # Preserve the usual response order for quick runs while bounding how long a status read waits.
            if last_execution is not None:
                last_execution.wait(_QUERY_GRACE_SECONDS)
            reply(self.handle_request(message))
        jobs.put((None, None))
        worker.join()


def main(argv=None):
    parser = SafeArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path,
                        default=os.environ.get("AGENTBRIDGE_WORKBENCH_DB") or PROJECT_DIR / "workbench.sqlite3")
    parser.add_argument("--registry", type=Path)
    args = parser.parse_args(argv)
    for stream in (sys.stdin, sys.stdout):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    registry = SharedRegistryBridge(args.registry)
    try:
        store = WorkbenchStore(args.db)
        try:
            runtime = SessionRuntime(store, registry)
            with graceful_worker_signals():
                try:
                    GlobalMCPServer(runtime, registry).serve_stdio()
                finally:
                    runtime.interrupt_owned_sessions()
        finally:
            store.close()
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(registry.redact_secrets(f"MCP server error: {exc}"), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
