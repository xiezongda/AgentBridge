"""Checkpoint and resume Workbench sessions through the shared SQLite store."""

from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
import json
import re
import threading
from uuid import uuid4

from .adapters import AdapterRegistry
from .executor import WorkflowExecutor
from .graph import REFERENCE_SCOPE, validate_workflow
from .models import normalize_model_card, normalize_workflow, require_text
from .storage import ConflictError
from .telemetry import normalize_usage, summarize_metrics, summarize_trace_usage
from .tool_plugins import ToolPluginRegistry
from .workflow_v3 import (
    DECISIONS, ZOTERO_V3_TEMPLATE, WorkflowNodeExecutionError, WorkflowV3Executor, _approval_workdirs, _json_data,
    _overrides, _prompt_json, validate_workflow_v3,
)


_LEGACY_FLOW_CATEGORIES = ("literature", "research", "engineering", "custom")
_CONTINUABLE_STATUSES = frozenset({"completed", "partial", "revision_requested"})
_CONTEXT_TURNS = 3
_CONTEXT_ITEM_CHARS = 768
_CONTEXT_CHARS = 2400
_DELIVERY_KEYS = {
    "delivery", "deliverables", "artifacts", "files",
    "path", "paths", "file_path", "output_path", "output_paths", "plan_path", "report_path", "artifact_path",
}
_DELIVERY_PATH = re.compile(r"^(?:[a-zA-Z]:[\\/]|[\\/]|\.{1,2}[\\/]|[^\s\\/]+[\\/]|[\w.-]+\.[a-zA-Z0-9]{1,12}$)")
_TEXT_PATH_OR_URL = re.compile(
    r"(?:https?|file)://\S+"
    r"|(?P<path>"
    r"[a-zA-Z]:[\\/][^\s\"'`<>|()\[\]{},;]+"
    r"|(?<![A-Za-z0-9_/:])(?:\.{1,2}[\\/]|/)?(?:[\w.-]+[\\/])+[\w.-]+\.(?:[A-Za-z][A-Za-z0-9]{0,11}|[0-9]+[A-Za-z][A-Za-z0-9]{0,10})"
    r")"
)
_PATH_TRIM_TAIL = ".,;:!?。，；：！？'\"`)]}"


def _excerpt(value, limit, *, compact_whitespace=True):
    if value is None:
        return ""
    if isinstance(value, str) and compact_whitespace:
        value = " ".join(value.split())
    elif not isinstance(value, str):
        value = _prompt_json(value)
    return value if len(value) <= limit else value[:limit - 1] + "…"


def _reference_excerpt(request, summary, deliverables=()):
    request_text = f"Request: {_excerpt(request, 160)}\n" if request else ""
    delivery_text = f"\nDeliverables: {_excerpt(', '.join(deliverables), 240, compact_whitespace=False)}" if deliverables else ""
    result_label = "Result: "
    result_budget = _CONTEXT_ITEM_CHARS - len(request_text + result_label + delivery_text)
    return request_text + result_label + _excerpt(summary, result_budget) + delivery_text


def _bounded_reference(excerpts):
    context = []
    # Include the reference instructions and the longer JSON field name in the cap.
    header_chars = len(f',"reference_scope":{_prompt_json(REFERENCE_SCOPE)},"continuation_context":')
    context_budget = _CONTEXT_CHARS - header_chars
    for excerpt in excerpts:
        budget = min(_CONTEXT_ITEM_CHARS, context_budget - len(_prompt_json(context)) - bool(context))
        if budget < 4:
            break
        if len(_prompt_json(excerpt)) > budget:
            excerpt = WorkflowV3Executor._trim_text(excerpt, budget)
        if excerpt:
            context.append(excerpt)
    return context


def _new_input(value):
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (dict, list)):
        return bool(value)
    return value is not None


def _extract_text_paths(text, deliverables):
    for match in _TEXT_PATH_OR_URL.finditer(text):
        candidate = match.group("path")
        if not candidate:
            continue
        path = candidate.rstrip(_PATH_TRIM_TAIL)
        if not path or "://" in path:
            continue
        if any(existing == path or existing.startswith(path + " ") for existing in deliverables):
            continue
        if len(deliverables) < 4:
            deliverables.append(path)


def _output_details(value):
    summary = None
    deliverables = []
    texts = []

    def collect(item, field=""):
        nonlocal summary
        if isinstance(item, dict):
            if summary is None and isinstance(item.get("summary"), str) and item["summary"].strip():
                summary = item["summary"]
            for key, child in item.items():
                collect(child, key.casefold())
        elif isinstance(item, list):
            for child in item:
                collect(child, field)
        elif isinstance(item, str):
            matched_delivery = False
            if field in _DELIVERY_KEYS:
                path = item.strip()
                if path and (field != "delivery" or _DELIVERY_PATH.match(path)):
                    matched_delivery = True
                    if path not in deliverables and len(deliverables) < 4:
                        deliverables.append(path)
            if not matched_delivery and item.strip():
                texts.append(item)

    collect(value)
    if len(deliverables) < 4:
        for text in texts:
            _extract_text_paths(text, deliverables)
            if len(deliverables) >= 4:
                break
    return summary if summary is not None else value, deliverables


class _LegacyRunStore:
    """Supply shared card overrides without modifying the legacy model catalog."""

    def __init__(self, store, extra_cards):
        self.store = store
        self.extra_cards = extra_cards

    def capture_run_context(self, conversation_id):
        conversation, cards = self.store.capture_run_context(conversation_id)
        return conversation, {**cards, **self.extra_cards}

    def create_turn(self, conversation_id, turn):
        return self.store.create_turn(conversation_id, turn)

    def record_node_metric(self, metric):
        if hasattr(self.store, "record_node_metric"):
            return self.store.record_node_metric(metric)
        return metric


class SessionRuntime:
    """Run saved workflows and claim each pending gate with a durable SQLite revision."""

    def __init__(self, store, registry, *, adapter_registry=None, model_runner=None, tool_runner=None, tool_plugins=None):
        self.store = store
        self.registry = registry
        if hasattr(store, "set_redactor") and registry is not None:
            store.set_redactor(registry=registry)
        self.adapter_registry = adapter_registry if adapter_registry is not None else AdapterRegistry()
        self.tool_plugins = tool_plugins if tool_plugins is not None else ToolPluginRegistry(store, registry)
        self._active_run = threading.local()
        self.executor = WorkflowV3Executor(
            registry, model_runner, tool_runner, adapter_registry=self.adapter_registry,
            extra_cards=store.list_model_cards, tool_plugins=self.tool_plugins,
            on_node_event=self._record_metric,
        )

    def _record_metric(self, event):
        if event.get("model_launched") is False:
            return
        ctx = getattr(self._active_run, "context", None) or {}
        metric = self._safe({
            **event,
            "session_id": ctx.get("session_id") or "",
            "flow_id": ctx.get("flow_id") or "",
            "flow_name": event.get("flow_name") or ctx.get("flow_name") or ctx.get("flow_id") or "",
        })
        self.store.record_node_metric(metric)

    def get_usage_metrics(self, *, session_id=None, flow_id=None, card_id=None, limit=500):
        rows = self.store.list_node_metrics(
            session_id=session_id, flow_id=flow_id, card_id=card_id, limit=limit,
        )
        summary = summarize_metrics(rows)
        summary["truncated"] = len(rows) >= limit
        summary["limit"] = limit
        return self._safe(summary)

    def clear_usage_metrics(self, *, session_id=None):
        return self.store.clear_node_metrics(session_id=session_id)

    def _safe(self, value, *cards):
        return _json_data(self.registry.redact_secrets(value, extra_cards=(*self.store.list_model_cards(), *cards)))

    def list_flows(self):
        templates, groups = self.store.snapshot_templates_and_groups()
        return self._safe([
            {
                **record,
                "flow_id": record["id"],
                "format_version": record["workflow"].get("format_version", 2),
                "group_ids": groups.get(record["id"], []),
            }
            for record in templates
        ])

    def clone_flow(
        self, source_flow_id, *, name=None, description=None, category=None, group_ids=None, template_id=None,
    ):
        source_ref = require_text(source_flow_id, "source_flow_id")
        all_templates, source_group_map = self.store.snapshot_templates_and_groups()
        record = next((item for item in all_templates if item["id"] == source_ref), None)
        if record is None:
            record = next((item for item in all_templates if item["name"] == source_ref), None)
        if record is None:
            raise KeyError(f"Unknown flow: {source_ref}")

        workflow = deepcopy(record["workflow"])
        if name is not None:
            new_name = require_text(name, "name")
        else:
            existing_names = {item["name"] for item in all_templates}
            base_name = f"{record['name']}（副本）"
            new_name = base_name
            suffix = 2
            while new_name in existing_names:
                new_name = f"{base_name} {suffix}"
                suffix += 1

        if description is not None:
            if not isinstance(description, str):
                raise ValueError("description must be a string")
            new_description = description
        else:
            new_description = record.get("description", "")

        is_v3 = workflow.get("format_version") == 3
        if category is not None:
            new_category = require_text(category, "category")
            if is_v3 and self.store.get_flow_group(new_category) is None:
                raise KeyError(new_category)
            if not is_v3 and new_category not in _LEGACY_FLOW_CATEGORIES:
                raise ValueError(f"category must be one of: {', '.join(_LEGACY_FLOW_CATEGORIES)}")
        else:
            inherited = (
                record.get("category")
                or workflow.get("category")
                or ("literature" if record["id"] == ZOTERO_V3_TEMPLATE["id"] else "custom")
            )
            new_category = inherited if isinstance(inherited, str) and (
                is_v3 or inherited in _LEGACY_FLOW_CATEGORIES
            ) else "custom"

        if is_v3:
            if group_ids is None:
                if category is not None:
                    group_ids = [new_category]
                else:
                    group_ids = list(source_group_map.get(record["id"], []))
            workflow["name"] = new_name
            workflow["category"] = new_category
            workflow.pop("flow_id", None)
            if description is not None and description.strip():
                workflow["goal"] = description.strip()

        fields = {}
        if template_id is not None:
            clean_id = require_text(template_id, "template_id")
            if self._safe({"id": clean_id}) != {"id": clean_id}:
                raise ValueError("Template IDs must not contain stored credentials.")
            fields["id"] = clean_id

        created = self.store.create_template({
            **fields,
            "name": self._safe(new_name),
            "description": self._safe(new_description),
            "category": new_category,
            "workflow": self._safe(workflow),
        }, group_ids=group_ids)
        return self._safe({
            **created,
            "flow_id": created["id"],
            "format_version": created["workflow"].get("format_version", 2),
            "group_ids": self.store.flow_group_map().get(created["id"], []),
        })

    def list_project_flows(self):
        return self._safe(self.store.list_project_flows())

    def bind_project_flow(self, project_id, flow_id, *, role_overrides=None):
        binding = {"project_id": project_id, "flow_id": flow_id, "role_overrides": role_overrides}
        if self._safe(binding) != binding:
            raise ValueError("Project bindings require project, flow, and role identifiers")

        def update_roles(normalized_project):
            return self.registry.bind_project_roles(normalized_project, role_overrides)

        return self._safe(self.store.bind_project_flow(
            project_id, flow_id, update_roles=update_roles if role_overrides is not None else None,
        ))

    def _flow(self, flow_ref):
        flow_name = None
        if isinstance(flow_ref, dict):
            workflow = flow_ref.get("workflow", flow_ref)
            flow_id = flow_ref.get("id") or flow_ref.get("flow_id") or "inline"
            flow_name = flow_ref.get("name")
        elif isinstance(flow_ref, str) and flow_ref.strip():
            flow_ref = flow_ref.strip()
            record = self.store.get_template(flow_ref)
            if record is None:
                record = next((item for item in self.store.list_templates(include_v3=True) if item["name"] == flow_ref), None)
            if record is None:
                raise KeyError(f"Unknown flow: {flow_ref}")
            flow_id, workflow = record["id"], record["workflow"]
            flow_name = record["name"]
        else:
            raise ValueError("flow_ref must be a flow ID or a workflow object")
        return self._safe(flow_id), self._safe(workflow), self._safe(flow_name)

    def _model_overrides(self, workflow, proposed):
        values = _overrides(proposed)
        if self._safe(values) != values:
            raise ValueError("Model overrides require card IDs and efforts")
        targets = set()
        for node in workflow["nodes"]:
            if node["type"] == "model":
                targets.add(node["id"])
                config = node["config"]
                role = config.get("role") if workflow.get("format_version") == 3 else config.get("model_card_id")
                if role:
                    targets.add(role)
        if invalid := values.keys() - targets:
            raise ValueError(f"Unknown model override node or role: {', '.join(sorted(invalid))}")
        selected = {value["card_id"] for value in values.values() if "card_id" in value}
        if selected:
            known = {card["id"] for card in self.registry.snapshot(redacted=False)["cards"]}
            known.update(card["id"] for card in self.store.list_model_cards())
            if missing := selected - known:
                raise ValueError(f"Unknown model card: {', '.join(sorted(missing))}")
        return values

    def _public(self, record):
        checkpoint = record["checkpoint"] or {}
        gate = checkpoint.get("awaiting_gate", {}) if record["status"] == "awaiting_human" else {}
        failed_node = checkpoint.get("failed_node") if record["status"] == "failed" else None
        metadata = record["metadata"]
        can_retry = bool(
            record["status"] == "failed"
            and failed_node
            and record["workflow_snapshot"].get("format_version") == 3
        )
        usage_summary = summarize_trace_usage(record.get("trace"))
        if (record["status"] == "running" or not usage_summary["nodes"]) and hasattr(self.store, "list_node_metrics"):
            live_rows = self.store.list_node_metrics(session_id=record["session_id"], limit=200)
            if live_rows:
                sessions = summarize_metrics(live_rows).get("recent_sessions") or []
                match = next((item for item in sessions if item.get("session_id") == record["session_id"]), None)
                if match is not None:
                    usage_summary = {
                        key: value for key, value in match.items()
                        if key not in {"session_id", "flow_id", "flow_name", "last_at", "status"}
                    }
        return self._safe({
            **{key: value for key, value in record.items() if key not in {"revision", "metadata"}},
            "format_version": record["workflow_snapshot"].get("format_version", 2),
            "awaiting_gate": gate or None, "gate_id": gate.get("node_id"),
            "prompt_summary": gate.get("prompt_summary"), "preview": gate.get("preview"),
            "failed_node": failed_node, "can_retry": can_retry,
            "can_continue": record["status"] in _CONTINUABLE_STATUSES,
            "created_at": metadata["created_at"], "turn": metadata["turn"], "history": metadata["history"],
            "gate_decisions": metadata.get("gate_decisions", []),
            "error_message": metadata.get("error_message"),
            "usage_summary": usage_summary,
            **{key: metadata[key] for key in ("conversation_id", "legacy_turn", "project_id", "thread_id", "harness") if key in metadata},
        })

    def _get(self, session_id):
        record = self.store.get_v3_session(session_id)
        if record is None:
            raise KeyError(f"Unknown session: {session_id}")
        return record

    def get_session(self, session_id):
        return self._public(self._get(session_id))

    def list_sessions(self):
        return [self._public(record) for record in self.store.list_v3_sessions()]

    def _thread_context(self, thread_id, *, allow_deleted=False):
        thread = self.store.get_thread(thread_id, limit=_CONTEXT_TURNS)
        if thread is None:
            if allow_deleted:
                return None
            raise KeyError(f"Unknown thread: {self._safe(thread_id)}")
        entries = self._safe(thread["entries"])
        return _bounded_reference(
            _reference_excerpt(entry["user_message"], entry["summary"], entry["deliverables"])
            for entry in entries
        )

    def _harness(self, harness):
        return self._safe(require_text(harness, "harness"))[:64]

    def _thread_entry(self, record):
        metadata = record["metadata"]
        output = record["output"]
        if isinstance(output, str) and output.lstrip().startswith(("{", "[")):
            try:
                output = self._safe(json.loads(output))
            except ValueError:
                pass
        summary, deliverables = _output_details(output)
        return {
            "thread_id": metadata["thread_id"], "harness": metadata["harness"],
            "session_id": record["session_id"], "flow_id": record["flow_id"],
            "flow_name": metadata.get("flow_name") or record["workflow_snapshot"].get("name") or record["flow_id"],
            "turn": metadata["turn"], "user_message": _excerpt(metadata["history"][-1]["user_message"], 320),
            "summary": _excerpt(summary, 640), "deliverables": deliverables,
        }

    def _finish(self, record, execute):
        previous_ctx = getattr(self._active_run, "context", None)
        self._active_run.context = {
            "session_id": record["session_id"],
            "flow_id": record["flow_id"],
            "flow_name": record["workflow_snapshot"].get("name") or record["flow_id"],
        }
        try:
            result = execute()
        except Exception as exc:
            message = self._safe(str(exc) or type(exc).__name__)
            record["metadata"]["error_message"] = message
            if isinstance(exc, WorkflowNodeExecutionError):
                record["metadata"]["failed_node_id"] = exc.node_id
                record.update(
                    status="failed", checkpoint_id=None, checkpoint=exc.checkpoint,
                    trace=exc.trace, active_bindings=exc.active_bindings,
                )
            else:
                record.update(status="failed", checkpoint_id=None)
            self.store.update_v3_session(self._safe(record), expected_revision=record["revision"])
            raise RuntimeError(message) from None
        finally:
            self._active_run.context = previous_ctx
        record["metadata"].pop("error_message", None)
        record["metadata"].pop("failed_node_id", None)
        record.update({key: result[key] for key in (
            "status", "checkpoint_id", "checkpoint", "trace", "active_bindings", "output",
        )})
        if "legacy_turn" in result:
            record["metadata"].update(
                legacy_turn=result["legacy_turn"], conversation_id=result["conversation_id"],
                error_message=result["legacy_turn"].get("error_message"),
            )
        updates = {"expected_revision": record["revision"]}
        terminal = record["status"] in {"completed", "partial"}
        if terminal:
            record["metadata"]["history"][-1]["final_response"] = record["output"]
        record = self._safe(record)
        if terminal and record["metadata"].get("thread_id"):
            updates["thread_entry"] = self._thread_entry(record)
        saved = self.store.update_v3_session(record, **updates)
        return self._public(saved)

    def _run(self, record, user_input, overrides):
        workflow = record["workflow_snapshot"]
        if workflow.get("format_version") == 3:
            metadata = record["metadata"]
            history = [] if metadata.get("thread_id") or "continuation_context" in metadata else metadata["history"][:-1]
            return self.executor.run(
                workflow, user_input, model_overrides=overrides,
                workdir=metadata["workdir"], history=history, project_id=metadata.get("project_id"),
                flow_id=record["flow_id"], thread_context=metadata.get("thread_context"),
                continuation_context=metadata.get("continuation_context"),
                continuation_feedback=metadata.get("continuation_feedback"),
            )
        return self._run_legacy(record, user_input, overrides)

    def start_session(self, flow_ref, user_input, *, model_overrides=None, workdir=None, project_id=None,
                      thread_id=None, harness=None):
        thread_metadata = {}
        if harness is not None or thread_id is not None:
            thread_metadata["harness"] = self._harness("Workbench" if harness is None else harness)
        if thread_id is not None:
            thread_id = require_text(thread_id, "thread_id")
            thread_metadata.update({
                "thread_id": thread_id,
                "thread_context": self._thread_context(thread_id),
            })
        if project_id is not None:
            project_id = require_text(project_id, "project_id")
            if "\0" in project_id or self._safe(project_id) != project_id:
                raise ValueError("project_id must be a project identifier")
            if flow_ref is None:
                binding = self.store.get_project_flow(project_id)
                if binding is None:
                    raise KeyError(f"No flow bound to project: {project_id}")
                flow_ref = binding["flow_id"]
        flow_id, workflow, flow_name = self._flow(flow_ref)
        if not isinstance(workflow, dict):
            raise ValueError("Workflow must be an object")
        if workflow.get("format_version") == 3:
            workflow = validate_workflow_v3(workflow)
        else:
            if workflow.get("format_version", 2) not in (1, 2):
                raise ValueError("Unsupported workflow format version")
            validation = validate_workflow(workflow, require_executable=False)
            if not validation["valid"]:
                raise ValueError("\n".join(validation["errors"]))
            workflow = normalize_workflow(workflow)
        overrides = self._model_overrides(workflow, model_overrides)
        user_input = self._safe(user_input)
        if workflow.get("format_version") != 3 and (not isinstance(user_input, str) or not user_input.strip()):
            raise ValueError("Legacy workflows require a non-empty string user_input.")
        if workdir is not None:
            if not isinstance(workdir, (str, Path)) or not str(workdir).strip():
                raise ValueError("workdir must be a nonempty path")
            workdir = self._safe(str(Path(workdir).resolve()))
        record = self.store.create_v3_session({
            "session_id": uuid4().hex, "workflow_snapshot": workflow, "flow_id": flow_id,
            "status": "running", "metadata": {
                "created_at": datetime.now(UTC).isoformat(timespec="milliseconds"), "turn": 1,
                "workdir": workdir, "history": [{"user_message": user_input}], **thread_metadata,
                **({"flow_name": flow_name} if thread_metadata and isinstance(flow_name, str) and flow_name else {}),
                **({"project_id": project_id} if project_id is not None else {}),
            },
        })
        return self._finish(record, lambda: self._run(record, user_input, overrides))

    def resume_session(self, session_id, *, decision="approve", checkpoint_id=None, user_input="", model_overrides=None):
        if decision not in DECISIONS:
            raise ValueError("decision must be approve, reject, or revise")
        record = self._get(session_id)
        workflow, checkpoint = record["workflow_snapshot"], record["checkpoint"]
        if record["status"] == "awaiting_human":
            if checkpoint_id is not None and checkpoint_id != record["checkpoint_id"]:
                raise ConflictError("checkpoint_id does not match the pending human gate")
            self.executor.validate_checkpoint(workflow, checkpoint)
            gate = checkpoint["awaiting_gate"]
            if gate["checkpoint_id"] != record["checkpoint_id"]:
                raise ConflictError("Stored checkpoint no longer matches the pending human gate")
            gate_config = next(node["config"] for node in workflow["nodes"] if node["id"] == gate["node_id"])
            if checkpoint_id is None and gate_config.get("require_checkpoint_id"):
                raise ConflictError("Pass the pending checkpoint_id to decide this human gate")
            if (checkpoint_id is None and decision == "approve" and gate["node_id"] == "gate_confirm_write"
                    and workflow != ZOTERO_V3_TEMPLATE["workflow"] and any(
                        node["type"] == "tool" and node["config"].get("tool_name") in {"zotero_apply", "zotero_figure_apply"}
                        for node in workflow["nodes"]
                    )):
                raise ConflictError("Pass the pending checkpoint_id to approve a Zotero write preview")
            overrides = self._model_overrides(workflow, model_overrides)
            user_input = self._safe(user_input)
            approval_options = {}
            if decision == "approve":
                live_tools = (
                    self.executor.tool_runner is None
                    and self.store.get_tool_settings().get("zotero_mode") == "live"
                )
                if _approval_workdirs(workflow, checkpoint, require_live_workdir=live_tools):
                    approval_options["approval_dir"] = self.registry.path.resolve().parent / ".agentbridge-approvals"
            pending_id = record["checkpoint_id"]
            record["metadata"].setdefault("gate_decisions", []).append({
                "checkpoint_id": pending_id, "gate_id": gate["node_id"],
                "decision": decision, "user_input": user_input,
            })
            def execute():
                return self.executor.resume(
                    workflow, checkpoint, decision=decision, checkpoint_id=pending_id,
                    user_input=user_input, model_overrides=overrides, **approval_options,
                )
        elif record["status"] in {"completed", "partial"} and checkpoint_id is None and decision == "approve" and _new_input(user_input):
            return self._continue(record, user_input, model_overrides, legacy_resume=True)
        else:
            raise ConflictError("Session has no open checkpoint. A completed session requires fresh input for another turn.")

        # Claim first so another process cannot lift the same gate. A process that
        # stops during execution leaves a closed claim rather than retrying a side effect.
        record.update(status="running", checkpoint_id=None)
        record = self.store.update_v3_session(self._safe(record), expected_revision=record["revision"])
        return self._finish(record, execute)

    def continue_session(self, session_id, *, user_input, model_overrides=None, harness=None):
        """Run a fresh turn with this session's workflow snapshot and a new context snapshot."""
        return self._continue(self._get(session_id), user_input, model_overrides, harness=harness)

    @staticmethod
    def _revision_feedback(record):
        """Find the decision that ended this turn, scoped to its exact gate claim."""
        event = next((event for event in reversed(record["trace"])
                      if event.get("type") == "human_gate" and event.get("event") == "decision"), None)
        if not event or event.get("decision") != "revise":
            return None
        metadata = record["metadata"]
        for decision in reversed(metadata.get("gate_decisions", [])):
            if (decision["gate_id"] == event["node_id"]
                    and decision["checkpoint_id"] == event["checkpoint_id"]
                    and decision["decision"] == "revise"):
                return {**decision, "source_turn": metadata["turn"]}
        return None

    def _continue(self, record, user_input, model_overrides, *, harness=None, legacy_resume=False):
        if record["status"] not in _CONTINUABLE_STATUSES:
            raise ConflictError("Only completed, partial, or revision-requested sessions can start another turn.")
        user_input = self._safe(user_input)
        if record["workflow_snapshot"].get("format_version") != 3:
            if not isinstance(user_input, str) or not user_input.strip():
                raise ValueError("Legacy workflows require a non-empty string user_input.")
        elif not _new_input(user_input):
            raise ValueError("A non-empty user input is required to continue a session.")
        overrides = self._model_overrides(record["workflow_snapshot"], model_overrides)
        metadata = record["metadata"]
        metadata.pop("continuation_feedback", None)
        if record["status"] == "revision_requested":
            feedback = self._revision_feedback(record)
            if feedback is not None:
                metadata["continuation_feedback"] = feedback
        metadata.pop("continuation_context", None)
        if harness is not None:
            metadata["harness"] = self._harness(harness)
        thread_id = metadata.get("thread_id")
        thread_context = self._thread_context(thread_id, allow_deleted=True) if thread_id else None
        if thread_context is not None:
            metadata["thread_context"] = thread_context
        elif thread_id or not legacy_resume:
            for key in ("thread_id", "thread_context"):
                metadata.pop(key, None)
            history = [turn for turn in metadata["history"] if "final_response" in turn]
            excerpts = []
            for turn in reversed(history[-_CONTEXT_TURNS:]):
                summary, deliverables = _output_details(turn["final_response"])
                excerpts.append(_reference_excerpt(turn["user_message"], summary, deliverables))
            metadata["continuation_context"] = _bounded_reference(excerpts)
        metadata["turn"] += 1
        metadata["history"].append({"user_message": user_input})
        record.update(status="running", checkpoint_id=None, checkpoint=None, trace=[], active_bindings={}, output=None)
        record = self.store.update_v3_session(self._safe(record), expected_revision=record["revision"])
        return self._finish(record, lambda: self._run(record, user_input, overrides))

    def retry_session(self, session_id, *, model_overrides=None, user_input=""):
        """Retry a failed V3 session from its failed node without re-running completed nodes."""
        record = self._get(session_id)
        workflow, checkpoint = record["workflow_snapshot"], record["checkpoint"]
        if record["status"] != "failed" or workflow.get("format_version") != 3:
            raise ConflictError("Only a failed V3 session can be retried from its failed node.")
        try:
            self.executor.validate_checkpoint(workflow, checkpoint, allow_failed=True)
        except ValueError as exc:
            raise ConflictError(str(exc)) from None
        overrides = self._model_overrides(workflow, model_overrides)
        note = self._safe(user_input or "")
        record["metadata"].pop("error_message", None)
        record.update(status="running", checkpoint_id=None)
        record = self.store.update_v3_session(self._safe(record), expected_revision=record["revision"])
        return self._finish(
            record,
            lambda: self.executor.retry(workflow, checkpoint, model_overrides=overrides, user_input=note),
        )

    def _run_legacy(self, record, user_input, overrides):
        workflow = deepcopy(record["workflow_snapshot"])
        metadata = record["metadata"]
        if metadata["workdir"]:
            workflow["workspace"] = {**(workflow.get("workspace") or {}), "workdir": metadata["workdir"]}
        extra_cards = {}
        effort_overrides = {}
        for node in workflow["nodes"]:
            if node["type"] != "model":
                continue
            config = node["config"]
            old_card = config["model_card_id"]
            binding = {**overrides.get(old_card, {}), **overrides.get(node["id"], {})}
            if "card_id" in binding:
                card_id = binding["card_id"]
                if self.store.get_model_card(card_id) is None:
                    card = self.registry.resolve_role(None, card_override=card_id)["card"]
                    extra_cards[card_id] = normalize_model_card({
                        **card, "default_effort": card.get("default_effort") or "high",
                    })
                config["model_card_id"] = card_id
            if "effort" in binding:
                effort_overrides[node["id"]] = binding["effort"]
        conversation_id = metadata.get("conversation_id")
        if conversation_id is None:
            conversation_id = self.store.create_conversation(f"Session {record['flow_id']}", workflow)["id"]
        elif self.store.get_conversation(conversation_id)["workflow"] != workflow:
            self.store.update_conversation_workflow(conversation_id, workflow)
        run_store = _LegacyRunStore(self.store, extra_cards) if extra_cards else self.store
        runner = WorkflowExecutor(run_store, self.adapter_registry, sanitize=lambda turn, cards: self._safe(turn, *cards))
        turn = runner.run_turn(
            conversation_id, user_input, flow_id=record["flow_id"], thread_context=metadata.get("thread_context"),
            continuation_context=metadata.get("continuation_context"),
            include_conversation_history=not (metadata.get("thread_id") or "continuation_context" in metadata),
            metric_session_id=record["session_id"],
            metric_flow_id=record["flow_id"],
            metric_flow_name=metadata.get("flow_name") or record["workflow_snapshot"].get("name") or record["flow_id"],
            effort_overrides=effort_overrides,
        )
        return {
            "status": turn["status"], "checkpoint_id": None, "checkpoint": {"model_overrides": overrides},
            "trace": turn["node_runs"], "active_bindings": {}, "output": turn["final_response"],
            "conversation_id": conversation_id, "legacy_turn": turn,
        }
