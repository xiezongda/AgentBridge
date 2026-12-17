"""Checkpoint and resume Workbench sessions through the shared SQLite store."""

from contextvars import ContextVar
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
import json
import re
import threading
from uuid import uuid4

from .adapters import AdapterRegistry
from .network_recovery import route_scope
from . import delegation, task_control, workspace_guard
from .executor import WorkflowExecutor
from .graph import REFERENCE_SCOPE, validate_workflow
from .memory_context import project_references
from .models import DEFAULT_SCHEDULE, model_timeout_s, normalize_model_card, normalize_workflow, require_text
from .storage import ConflictError
from .telemetry import normalize_usage, summarize_metrics, summarize_trace_usage
from .tool_plugins import ToolPluginRegistry
from .worker import current_worker, graceful_worker_signals, worker_liveness
from .workflow_v3 import (
    DECISIONS, ZOTERO_V3_TEMPLATE, WorkflowNodeExecutionError, WorkflowV3Executor, _approval_workdirs, _json_data,
    _overrides, _prompt_json, bind_engineering_workdir, validate_workflow_v3,
)


_LEGACY_FLOW_CATEGORIES = ("literature", "research", "engineering", "custom")
_CONTINUABLE_STATUSES = frozenset({"completed", "partial", "revision_requested"})
_WORKER_FIELDS = ("worker_pid", "worker_host", "worker_start_id")
_OWNERLESS_GRACE_SECONDS = 3600
_RECOVERY_BUFFER_SECONDS = 60
_EXITED_REASON = "The workflow worker exited before publishing a result."
_STALE_REASON = "The workflow has no recorded worker and its last activity is stale."
_SHUTDOWN_REASON = "The workflow worker shut down before publishing a result."
_CANCELLED_REASON = "The workflow session was cancelled by request."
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


def _iso_time(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _metric_activity(row):
    started = _iso_time(row.get("created_at"))
    heartbeat = _iso_time(row.get("updated_at"))
    if started is not None:
        elapsed = started + timedelta(milliseconds=row["latency_ms"])
        return max(heartbeat, elapsed) if heartbeat is not None else elapsed
    return heartbeat


def _stale_grace(timeout_s):
    return timedelta(seconds=max(_OWNERLESS_GRACE_SECONDS, timeout_s + _RECOVERY_BUFFER_SECONDS))


class _LegacyRunStore:
    """Supply shared card overrides without modifying the legacy model catalog."""

    def __init__(self, store, extra_cards, revision):
        self.store = store
        self.extra_cards = extra_cards
        self.revision = revision

    def capture_run_context(self, conversation_id):
        conversation, cards = self.store.capture_run_context(conversation_id)
        return conversation, {**cards, **self.extra_cards}

    def create_turn(self, conversation_id, turn):
        return self.store.create_turn(conversation_id, turn)

    def record_node_metric(self, metric):
        return self.store.record_node_metric(metric, session_revision=self.revision)


class SessionExecutionError(RuntimeError):
    """A persisted V3 execution failure with a receipt for workflow clients."""

    def __init__(self, message, *, session_id, failed_node_id, can_retry):
        super().__init__(message)
        self.session_id = session_id
        self.failed_node_id = failed_node_id
        self.can_retry = can_retry

    def as_payload(self):
        return {
            "error": str(self),
            "session_id": self.session_id,
            "failed_node_id": self.failed_node_id,
            "can_retry": self.can_retry,
        }


class SessionRuntime:
    """Run saved workflows and claim each pending gate with a durable SQLite revision."""

    def __init__(self, store, registry, *, adapter_registry=None, model_runner=None, tool_runner=None, tool_plugins=None,
                 recover_on_startup=True, background_receipt=None, expected_revision=None):
        self.store = store
        self.registry = registry
        if hasattr(store, "set_redactor") and registry is not None:
            store.set_redactor(registry=registry)
        self.adapter_registry = adapter_registry if adapter_registry is not None else AdapterRegistry(store=store)
        self.tool_plugins = tool_plugins if tool_plugins is not None else ToolPluginRegistry(store, registry)
        self._active_run = ContextVar("active_workbench_run", default=None)
        self._worker = current_worker()
        self._background_receipt = background_receipt
        self._expected_revision = expected_revision
        self._worker_instance = uuid4().hex
        self._claim_lock = threading.RLock()
        self._shutting_down = False
        self._active_legacy_turns = 0
        self.executor = WorkflowV3Executor(
            registry, model_runner, tool_runner, adapter_registry=self.adapter_registry,
            extra_cards=store.list_model_cards, tool_plugins=self.tool_plugins,
            on_node_event=self._record_metric, before_external_node=self._check_worker_is_running,
        )
        if recover_on_startup:
            self._recover_sessions()

    def _record_metric(self, event):
        if event.get("model_launched") is False:
            return
        ctx = self._active_run.get()
        if ctx is None:
            return
        metric = self._safe({
            **event,
            **self._worker,
            "session_id": ctx["session_id"],
            "flow_id": ctx["flow_id"],
            "flow_name": event.get("flow_name") or ctx["flow_name"],
        })
        self.store.record_node_metric(metric, session_revision=ctx["revision"])

    def get_usage_metrics(self, *, session_id=None, flow_id=None, card_id=None, limit=500):
        if session_id is not None:
            session_id = require_text(session_id, "session_id")
        self._recover_sessions(session_id=session_id)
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
        flows = self._safe([
            {
                **record,
                "flow_id": record["id"],
                "format_version": record["workflow"].get("format_version", 2),
                "group_ids": groups.get(record["id"], []),
            }
            for record in templates
        ])
        for flow in flows:
            if flow["id"] == ZOTERO_V3_TEMPLATE["id"]:
                flow["offline_demo"] = flow["workflow"] == ZOTERO_V3_TEMPLATE["workflow"]
        return flows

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

    @staticmethod
    def _retry_budget_error(workflow, checkpoint):
        remaining_time = checkpoint.get("remaining_turn_budget_s")
        if remaining_time is not None and remaining_time <= 0:
            return "Turn time budget exhausted (turn_timeout_s)."
        max_calls = workflow.get("schedule", {}).get("max_calls_per_turn")
        if (max_calls is not None and checkpoint["failed_node"].get("type") == "model"
                and checkpoint.get("calls_used", 0) >= max_calls):
            return "Model call budget exhausted (max_calls_per_turn)."
        return None

    def _public(self, record):
        checkpoint = record["checkpoint"] or {}
        gate = checkpoint.get("awaiting_gate", {}) if record["status"] == "awaiting_human" else {}
        failed_node = checkpoint.get("failed_node") if record["status"] in {"failed", "interrupted"} else None
        metadata = record["metadata"]
        workflow = record["workflow_snapshot"]
        can_retry = bool(
            failed_node and workflow.get("format_version") == 3
            and not self._retry_budget_error(workflow, checkpoint)
        )
        usage_summary = summarize_trace_usage(record.get("trace"))
        if (record["status"] in {"running", "cancelled", "interrupted"} or not usage_summary["nodes"]):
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
            **{key: value for key, value in record.items() if key != "metadata"},
            "background": metadata.get("background", False),
            **({"reuse_ref": ref, "reuse_workdir": metadata["workdir"]}
               if (ref := delegation.reference(record)) else {}),
            **({"context_reuse": delegation.delivery(metadata["reuse"], record["trace"])}
               if metadata.get("reuse") else {}),
            **{key: metadata[key] for key in ("memory_project", "memory_count", "memory_total", "memory_sources")
               if key in metadata},
            "format_version": workflow.get("format_version", 2),
            "awaiting_gate": gate or None, "gate_id": gate.get("node_id"),
            "prompt_summary": gate.get("prompt_summary"), "preview": gate.get("preview"),
            "failed_node": failed_node, "can_retry": can_retry,
            "can_continue": record["status"] in _CONTINUABLE_STATUSES,
            "created_at": metadata["created_at"], "turn": metadata["turn"], "history": metadata["history"],
            "gate_decisions": metadata.get("gate_decisions", []),
            "error_message": metadata.get("error_message"),
            "usage_summary": usage_summary,
            **({"workdir": metadata["workdir"], "workspace_mode": metadata["workspace_mode"],
                "git_baseline": workspace_guard.git.public_snapshot(metadata["git_baseline"])}
               if metadata.get("workspace_managed") else {}),
            **{key: metadata[key] for key in (*_WORKER_FIELDS, "started_at", "finished_at") if key in metadata},
            **{key: metadata[key] for key in ("conversation_id", "legacy_turn", "project_id", "thread_id", "harness") if key in metadata},
        })

    def _get(self, session_id, *, recover=True):
        record = self.store.get_v3_session(session_id)
        if record is None:
            raise KeyError(f"Unknown session: {session_id}")
        if recover:
            now = datetime.now(UTC)
            record = self._recover_session(record, now)[0]
            self._recover_unattached_metrics(session_id=session_id, now=now)
        return record

    def get_session(self, session_id):
        return self._public(self._get(session_id))

    def list_sessions(self):
        self._recover_sessions()
        return [self._public(record) for record in self.store.list_v3_sessions()]

    @staticmethod
    def _has_worker(owner):
        return bool(owner.get("worker_host") and owner.get("worker_pid"))

    def _stop_session(self, record, *, status, reason, stopped_at, inactive_since=None):
        previous_status = record["status"]
        record.update(status=status, checkpoint_id=None)
        record["metadata"].update(
            error_message=reason, finished_at=stopped_at.isoformat(timespec="milliseconds"),
        )
        try:
            return self.store.update_v3_session(
                self._safe(record), expected_revision=record["revision"], stop_metrics=True,
                inactive_since=inactive_since.isoformat() if inactive_since is not None else None,
            ), True
        except ConflictError:
            latest = self._get(record["session_id"], recover=False)
            if status == "cancelled" and latest["status"] == previous_status:
                raise ConflictError("Session changed while it was being cancelled. Fetch its latest status.") from None
            return latest, False

    def _recover_session(self, record, now):
        if record["status"] != "running":
            return record, False
        metadata = record["metadata"]
        if self._has_worker(metadata):
            if worker_liveness(metadata) is False:
                return self._stop_session(record, status="interrupted", reason=_EXITED_REASON, stopped_at=now)
            return record, False

        turn_timeout = record["workflow_snapshot"].get("schedule", {}).get("turn_timeout_s", DEFAULT_SCHEDULE["turn_timeout_s"])
        grace = _stale_grace(turn_timeout)
        updated = _iso_time(record["updated_at"])
        if updated is None or now - updated < grace:
            return record, False
        activities = map(_metric_activity, self.store.list_running_node_metrics(session_id=record["session_id"]))
        last_activity = max(updated, max((activity for activity in activities if activity is not None), default=updated))
        if now - last_activity < grace:
            return record, False
        return self._stop_session(
            record, status="interrupted", reason=_STALE_REASON, stopped_at=last_activity, inactive_since=now - grace,
        )

    def _recover_sessions(self, *, session_id=None):
        if session_id is None:
            records = self.store.list_v3_sessions(running_only=True)
        else:
            record = self.store.get_v3_session(session_id)
            records = [record] if record is not None else []
        now = datetime.now(UTC)
        recovered = []
        for record in records:
            latest, recovered_now = self._recover_session(record, now)
            if recovered_now:
                recovered.append(latest)
        self._recover_unattached_metrics(session_id=session_id, now=now)
        return recovered

    def _recover_unattached_metrics(self, *, session_id, now):
        for row in self.store.list_running_node_metrics(session_id=session_id, unattached=True):
            if self._has_worker(row):
                if worker_liveness(row) is False:
                    self.store.interrupt_unattached_metric(row, finished_at=now.isoformat(), error_message=_EXITED_REASON)
            else:
                activity = _metric_activity(row)
                if (activity is not None
                        and now - activity >= timedelta(seconds=_OWNERLESS_GRACE_SECONDS)
                        and now - activity >= self._unattached_metric_grace(row)):
                    self.store.interrupt_unattached_metric(row, finished_at=activity.isoformat(), error_message=_STALE_REASON)

    def _unattached_metric_grace(self, row):
        captured_timeout = row.get("recovery_timeout_s")
        if captured_timeout is not None:
            return _stale_grace(captured_timeout)
        # Historical metrics need to infer the timeout from the available workflow and card.
        session = self.store.get_v3_session(row["session_id"])
        if session is not None:
            workflow = session["workflow_snapshot"]
        else:
            source = self.store.get_conversation(row["session_id"]) or self.store.get_template(row["flow_id"])
            workflow = source["workflow"] if source is not None else {}
        schedule = workflow.get("schedule", {})
        turn_timeout = schedule.get("turn_timeout_s", DEFAULT_SCHEDULE["turn_timeout_s"])
        config = next((node["config"] for node in workflow.get("nodes", [])
                       if node["id"] == row["node_id"] and node["type"] == "model"), {})
        card = self.store.get_model_card(row["card_id"]) or {}
        node_timeout = model_timeout_s(config, card.get("timeout_s"), schedule)
        return _stale_grace(max(turn_timeout, node_timeout))

    def cleanup_stale_sessions(self, *, session_id=None):
        if session_id is not None:
            session_id = require_text(session_id, "session_id")
            self._get(session_id, recover=False)
        return [self._public(record) for record in self._recover_sessions(session_id=session_id)]

    def cancel_session(self, session_id):
        record = self._get(session_id, recover=False)
        if record["status"] in {"cancelled", "interrupted"}:
            return self._public(record)
        if record["status"] not in {"running", "awaiting_human"}:
            raise ConflictError("Only a running or paused workflow session can be cancelled.")
        metadata = record["metadata"]
        if record["status"] == "running" and self._has_worker(metadata) and worker_liveness(metadata) is not False:
            raise ConflictError("The workflow worker may still be running. Stop that worker before cancelling its session.")
        return self._public(self._stop_session(
            record, status="cancelled", reason=_CANCELLED_REASON, stopped_at=datetime.now(UTC),
        )[0])

    def interrupt_owned_sessions(self):
        with self._claim_lock:
            if self._shutting_down:
                return
            self._shutting_down = True
            now = datetime.now(UTC)
            owned = [record for record in self.store.list_v3_sessions(running_only=True)
                     if record["metadata"].get("worker_instance") == self._worker_instance]
            try:
                for record in owned:
                    self._stop_session(record, status="interrupted", reason=_SHUTDOWN_REASON, stopped_at=now)
            finally:
                interrupt_processes = getattr(self.adapter_registry, "interrupt_active_processes", None)
                if (owned or self._active_legacy_turns) and callable(interrupt_processes):
                    interrupt_processes()

    def run_conversation_turn(self, executor, conversation_id, message):
        with self._claim_lock:
            self._check_worker_is_running()
            self._active_legacy_turns += 1
        try:
            return executor.run_turn(conversation_id, message, before_external_node=self._check_worker_is_running)
        finally:
            with self._claim_lock:
                self._active_legacy_turns -= 1

    def _run_claimed(self, record, execute, *, rejecting=False):
        # Scope and lease checks precede the durable claim so conflicts never consume a gate.
        with workspace_guard.run_scope(self.store, record, rejecting=rejecting):
            meta = record["metadata"]
            if meta.get("reuse") and not rejecting:
                self._check_reference_sources(record)
            if (not rejecting and record["workflow_snapshot"].get("format_version") == 3
                    and meta.get("workdir") and "task_start_files" not in meta):
                meta["task_start_files"] = delegation.snapshot(meta, None)
            claimed = self._claim(record)
            return self._finish(claimed, lambda: execute(claimed))

    def _claim(self, record):
        with self._claim_lock:
            if self._shutting_down:
                raise ConflictError("The workflow worker is shutting down.")
            if self._expected_revision is not None and record.get("revision") != self._expected_revision:
                raise ConflictError("Session changed before dispatch. Fetch its current state.")
            record["metadata"].update(
                self._worker, worker_instance=self._worker_instance, background=self._background_receipt is not None,
                task_mode="independent" if self._background_receipt is not None else "safe",
                started_at=datetime.now(UTC).isoformat(timespec="milliseconds"), finished_at=None,
            )
            if "revision" not in record:
                claimed = self.store.create_v3_session(record)
            else:
                claimed = self.store.update_v3_session(self._safe(record), expected_revision=record["revision"])
            # Acknowledge only after SQLite commits the worker identity and consumes the gate.
            if self._background_receipt is not None:
                self._background_receipt(self._public(claimed))
            return claimed

    def _check_worker_is_running(self):
        with self._claim_lock:
            if self._shutting_down:
                raise ConflictError("The workflow worker is shutting down.")
        # A source can become unavailable between two model or tool nodes.
        ctx = self._active_run.get()
        if ctx and ctx["references"]:
            self._require_sources(ctx["references"])

    def _thread_context(self, thread_id, *, allow_deleted=False, citations=None, recent=None):
        thread = self.store.get_thread(thread_id, limit=_CONTEXT_TURNS)
        if thread is None:
            if allow_deleted:
                return None
            raise KeyError(f"Unknown thread: {self._safe(thread_id)}")
        entries = self._safe(thread["entries"])
        if recent is not None:
            recent.extend(entries[:1])
        excerpts = [
            _reference_excerpt(entry["user_message"], entry["summary"], entry["deliverables"])
            for entry in entries
        ]
        # Recent real turns take priority. Archived text never supplies the current input or a gate decision.
        if thread.get("history_reference") and len(excerpts) < _CONTEXT_TURNS:
            if citations is not None:
                citations.append({k: thread["history_reference"][k] for k in ("cid", "line", "snapshot")})
            excerpts.extend(self._safe(thread["history_reference"]["excerpts"])[:_CONTEXT_TURNS - len(excerpts)])
        if thread.get("handoff") and len(excerpts) < _CONTEXT_TURNS:
            if citations is not None:
                from .history_links import packet_links
                citations.extend(packet_links(thread["handoff"], self.store))
            excerpts.extend(self._safe(thread["handoff"]["excerpts"])[:_CONTEXT_TURNS - len(excerpts)])
        return _bounded_reference(excerpts)

    def _attach_task(self, source, target, kind):
        # Only task evidence is transferred. A source checkpoint, tool receipt
        # or old gate decision must never become an input or authorization.
        from .history_links import run_links
        links = run_links(self.store, source["metadata"])
        self._require_sources(links)
        output = delegation.evidence(self._safe(source["output"]))
        summary, _ = _output_details(output)
        packet, info, digest = delegation.packet(source, kind, output, summary, _excerpt)
        key = "thread_context" if kind == "thread" else "continuation_context"
        original = target.get(key, [])
        previous = original[1:]
        prior = source["metadata"].get("reuse_prior")
        if not target.get("workdir") and original:
            # Unbound turns keep their existing excerpts and deliverables.
            packet = original[:1]
        elif kind != "thread" and prior:
            # The preceding turn is also in local history on continuations.
            previous = [prior]
        # Retain the most recent result once, rather than recursively nesting
        # every handoff. Current inputs always take priority at render time.
        entries = self._safe([*packet, *previous])
        result = _bounded_reference(entries[:_CONTEXT_TURNS])
        info["limited"] = result != entries
        info["entries"] = len(result)
        target.update({key: result, "reuse": self._safe(info), "reuse_sources": links,
                       "reuse_prior": self._safe("更早一轮的结果，请核对是否已解决：" + digest)})

    def _attach_thread_task(self, recent, target):
        if not recent or not target.get("thread_context"):
            return
        entry = recent[0]
        source = self.store.get_v3_session(entry["session_id"])
        if (source and source["status"] == "completed" and source["metadata"]["turn"] == entry["turn"]
                and source["workflow_snapshot"].get("format_version") == 3
                and delegation.matching_scope(source, target, allow_unbound=True)):
            self._attach_task(source, target, "thread")

    def _harness(self, harness):
        return self._safe(require_text(harness, "harness"))[:64]

    def _thread_entry(self, record):
        metadata = record["metadata"]
        output = self._safe(delegation.evidence(record["output"]))
        summary, deliverables = _output_details(output)
        if record["workflow_snapshot"].get("format_version") == 3:
            summary = delegation.summarize(output, summary, _excerpt)
        return {
            "thread_id": metadata["thread_id"], "harness": metadata["harness"],
            "session_id": record["session_id"], "flow_id": record["flow_id"],
            "flow_name": metadata.get("flow_name") or record["workflow_snapshot"].get("name") or record["flow_id"],
            "turn": metadata["turn"], "user_message": _excerpt(metadata["history"][-1]["user_message"], 320),
            "summary": _excerpt(summary, 640), "deliverables": deliverables,
        }

    @route_scope()
    def _finish(self, record, execute):
        from .history_links import run_links
        token = self._active_run.set({
            "references": run_links(self.store, record["metadata"]),
            "session_id": record["session_id"],
            "flow_id": record["flow_id"],
            "flow_name": record["workflow_snapshot"].get("name") or record["flow_id"],
            "revision": record["revision"],
        })
        control = None
        try:
            with task_control.running_task(self.store, record) as control:
                result = execute()
                if result["status"] != "rejected":
                    workspace_guard.refresh_baseline(record)
        except (KeyboardInterrupt, SystemExit):
            self._stop_session(record, status="interrupted", reason=_SHUTDOWN_REASON, stopped_at=datetime.now(UTC))
            raise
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
                record["metadata"].pop("failed_node_id", None)
                if record["checkpoint"]:
                    record["checkpoint"].pop("failed_node", None)
                record.update(status="failed", checkpoint_id=None)
            if control and control.reason:
                state = "cancelled" if control.cancelled else "interrupted"
                saved, _ = self._stop_session(record, status=state, reason=control.reason, stopped_at=datetime.now(UTC))
                return self._public(saved)
            saved, _ = self._stop_session(record, status="failed", reason=message, stopped_at=datetime.now(UTC))
            if saved["status"] in {"cancelled", "interrupted"}:
                return self._public(saved)
            workflow = saved["workflow_snapshot"]
            if workflow.get("format_version") == 3:
                checkpoint = saved["checkpoint"] or {}
                failed_node = checkpoint.get("failed_node") or {}
                raise SessionExecutionError(
                    message, session_id=saved["session_id"], failed_node_id=failed_node.get("node_id"),
                    can_retry=bool(failed_node and not self._retry_budget_error(workflow, checkpoint)),
                ) from None
            raise RuntimeError(message) from None
        finally:
            self._active_run.reset(token)
        record["metadata"].pop("error_message", None)
        record["metadata"].pop("failed_node_id", None)
        record["metadata"]["finished_at"] = datetime.now(UTC).isoformat(timespec="milliseconds")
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
        if record["status"] == "completed" and record["workflow_snapshot"].get("format_version") == 3:
            if snapshot := delegation.snapshot(record["metadata"], delegation.evidence(record["output"])):
                record["metadata"]["task_files"] = snapshot
            record["metadata"].pop("task_start_files", None)
        if terminal and record["metadata"].get("thread_id"):
            updates["thread_entry"] = self._thread_entry(record)
        try:
            saved = self.store.update_v3_session(record, **updates)
        except ConflictError:
            saved = self._get(record["session_id"], recover=False)
            if saved["status"] not in {"cancelled", "interrupted"}:
                raise
        return self._public(saved)

    def _run(self, record, user_input, overrides):
        workflow = record["workflow_snapshot"]
        if workflow.get("format_version") == 3:
            metadata = record["metadata"]
            history = [] if metadata.get("thread_id") or "continuation_context" in metadata else metadata["history"][:-1]
            shared = metadata.get("thread_context")
            continuation = metadata.get("continuation_context")
            # Keep the same node opt-outs and reference-only prompt budget. Earlier
            # turns rank ahead of extra project notes when space is tight.
            if notes := metadata.get("memory_references"):
                if shared is not None:
                    shared = [*shared, *notes]
                else:
                    continuation = [*(continuation or []), *notes]
            return self.executor.run(
                workflow, user_input, model_overrides=overrides,
                workdir=metadata["workdir"], history=history, project_id=metadata.get("project_id"),
                flow_id=record["flow_id"], thread_context=shared,
                continuation_context=continuation,
                continuation_feedback=metadata.get("continuation_feedback"),
            )
        return self._run_legacy(record, user_input, overrides)

    def start_session(self, flow_ref, user_input, *, model_overrides=None, workdir=None, project_id=None,
                      thread_id=None, harness=None, memory_project=None, context_selection=None,
                      require_offline_demo=False, reuse_from=None, _preview=False):
        # The guided exercise uses a snapshot of the bundled example. Never
        # save it over the user's template or inherit a project binding.
        if require_offline_demo and flow_ref is None:
            flow_ref = ZOTERO_V3_TEMPLATE
        thread_metadata = {}
        recent = []
        if harness is not None or thread_id is not None:
            thread_metadata["harness"] = self._harness("Workbench" if harness is None else harness)
        if thread_id is not None:
            thread_id = require_text(thread_id, "thread_id")
            sources = []
            thread_metadata.update({
                "thread_id": thread_id,
                "thread_context": self._thread_context(thread_id, citations=sources, recent=recent),
            })
            thread_metadata["thread_sources"] = sources
        if project_id is not None:
            project_id = require_text(project_id, "project_id")
            if "\0" in project_id or self._safe(project_id) != project_id:
                raise ValueError("project_id must be a project identifier")
            if flow_ref is None:
                binding = self.store.get_project_flow(project_id)
                if binding is None:
                    raise KeyError(f"No flow bound to project: {project_id}")
                flow_ref = binding["flow_id"]
        from .projects import project_for_run
        from .workspace_guard import bind_project
        project = project_for_run(self.store, project_id)
        if project:
            workdir = bind_project(project, workdir)
        flow_id, workflow, flow_name = self._flow(flow_ref)
        if not isinstance(workflow, dict):
            raise ValueError("Workflow must be an object")
        if workflow.get("format_version") == 3:
            workflow = validate_workflow_v3(workflow)
            workdir = bind_engineering_workdir(workflow, workdir)
        else:
            if workflow.get("format_version", 2) not in (1, 2):
                raise ValueError("Unsupported workflow format version")
            validation = validate_workflow(workflow, require_executable=False)
            if not validation["valid"]:
                raise ValueError("\n".join(validation["errors"]))
            workflow = normalize_workflow(workflow)
        # A saved template can be edited after the guide has opened. Check the
        # actual snapshot the executor will use before creating a session.
        if require_offline_demo and (
            flow_id != ZOTERO_V3_TEMPLATE["id"] or workflow != ZOTERO_V3_TEMPLATE["workflow"]
            or self.executor.model_runner is not None or self.executor.tool_runner is not None
        ):
            raise ValueError("无法保证离线运行，本次未启动。请检查演示模板及自定义执行器。")
        overrides = self._model_overrides(workflow, model_overrides)
        user_input = self._safe(user_input)
        if workflow.get("format_version") != 3 and (not isinstance(user_input, str) or not user_input.strip()):
            raise ValueError("Legacy workflows require a non-empty string user_input.")
        if workdir is not None:
            if not isinstance(workdir, (str, Path)) or not str(workdir).strip():
                raise ValueError("workdir must be a nonempty path")
            explicit_workdir = workflow.get("format_version") == 3 and workflow.get("require_explicit_workdir")
            resolved_workdir = workdir if explicit_workdir else str(Path(workdir).expanduser().resolve())
            workdir = self._safe(resolved_workdir)
            if explicit_workdir and workdir != resolved_workdir:
                raise ValueError("workdir must not contain stored credentials.")
        if memory_project is not None or context_selection is not None:
            thread_metadata.update(self._safe(project_references(
                self.store, workflow, memory_project, user_input, selection=context_selection, project_id=project_id)))
        target = {**thread_metadata, "project_id": project_id, "workdir": workdir}
        if reuse_from is not None:
            if (workflow.get("format_version") != 3 or require_offline_demo
                    or workflow == ZOTERO_V3_TEMPLATE["workflow"]):
                raise ValueError("跨流程复用需要普通 V3 流程，不能发送给离线示例。")
            from .projects import validate_scope
            validate_scope(self.store, project, workflow, target)
            source = delegation.linked_source(self.store, reuse_from, target)
            self._attach_task(source, target, "linked")
        elif recent and workflow.get("format_version") == 3:
            self._attach_thread_task(recent, target)
        if _preview:
            from .projects import preview_run
            return preview_run(self, project, workflow, overrides, target)
        self._recover_sessions()
        record = {
            "session_id": uuid4().hex, "workflow_snapshot": workflow, "flow_id": flow_id,
            "status": "running", "metadata": {
                "created_at": datetime.now(UTC).isoformat(timespec="milliseconds"), "turn": 1,
                **target, "history": [{"user_message": user_input}],
                **({"flow_name": flow_name} if thread_metadata and isinstance(flow_name, str) and flow_name else {}),
            },
        }
        if project_id is None:
            record["metadata"].pop("project_id", None)
        return self._run_claimed(record, lambda claimed: self._run(claimed, user_input, overrides))

    def _check_reference_sources(self, record):
        from .history_links import run_links
        self._require_sources(run_links(self.store, record["metadata"]))

    def _require_sources(self, links):
        from .history_links import eligible
        if not eligible(self.store, links):
            raise ConflictError("任务引用的会话已归档、删除或暂不可用。请恢复来源或重新发起任务。")

    def resume_session(self, session_id, *, decision="approve", checkpoint_id=None, user_input="", model_overrides=None,
                       approval_preview_check=None, harness=None):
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
            if decision != "reject":
                self._check_reference_sources(record)
            if decision == "approve" and approval_preview_check is not None:
                approval_preview_check(record["session_id"], gate)
            overrides = self._model_overrides(workflow, model_overrides)
            user_input = self._safe(user_input)
            self.executor.validate_paper_gate(workflow, checkpoint, decision=decision, user_input=user_input)
            approval_options = {}
            if decision == "approve":
                live_tools = (
                    self.executor.tool_runner is None
                    and self.store.get_tool_settings().get("verification_mode") == "live"
                )
                if _approval_workdirs(
                    workflow, checkpoint,
                    require_live_workdir=live_tools,
                    require_workspace_model_workdir=(self.executor.model_runner is None),
                ):
                    approval_options["approval_dir"] = self.registry.path.resolve().parent / ".agentbridge-approvals"
            if harness is not None:
                record["metadata"]["harness"] = self._harness(harness)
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
            return self._continue(record, user_input, model_overrides, harness=harness, legacy_resume=True)
        else:
            raise ConflictError("Session has no open checkpoint. A completed session requires fresh input for another turn.")

        # Claim first so another process cannot lift the same gate. A process that
        # stops during execution leaves a closed claim rather than retrying a side effect.
        record.update(status="running", checkpoint_id=None)
        return self._run_claimed(record, lambda _: execute(), rejecting=decision == "reject")

    def continue_session(self, session_id, *, user_input, model_overrides=None, harness=None, memory_project=None,
                         context_selection=None, _preview=False):
        """Run a fresh turn with this session's workflow snapshot and a new context snapshot."""
        return self._continue(self._get(session_id), user_input, model_overrides, harness=harness,
                              memory_project=memory_project, context_selection=context_selection, _preview=_preview)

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

    def _continue(self, record, user_input, model_overrides, *, harness=None, legacy_resume=False, memory_project=None,
                  context_selection=None, _preview=False):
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
        workflow = record["workflow_snapshot"]
        if workflow.get("format_version") == 3 and workflow.get("require_explicit_workdir"):
            bound = metadata.get("workdir")
            if bind_engineering_workdir(workflow, bound) != bound:
                raise ConflictError("The session workdir no longer resolves to the bound directory.")
        source = {**record, "metadata": dict(metadata)}
        for key in ("task_start_files", "task_files", "reuse", "reuse_prior", "reuse_sources"):
            metadata.pop(key, None)
        metadata.pop("continuation_feedback", None)
        if record["status"] == "revision_requested":
            feedback = self._revision_feedback(record)
            if feedback is not None:
                metadata["continuation_feedback"] = feedback
        metadata.pop("continuation_context", None)
        if harness is not None:
            metadata["harness"] = self._harness(harness)
        thread_id = metadata.get("thread_id")
        sources = []
        recent = []
        thread_context = self._thread_context(
            thread_id, allow_deleted=True, citations=sources, recent=recent) if thread_id else None
        metadata.pop("thread_sources", None)
        if thread_context is not None:
            metadata["thread_sources"] = sources
            metadata["thread_context"] = thread_context
            if workflow.get("format_version") == 3:
                self._attach_thread_task(recent, metadata)
        elif thread_id or not legacy_resume:
            for key in ("thread_id", "thread_context"):
                metadata.pop(key, None)
            history = [turn for turn in metadata["history"] if "final_response" in turn]
            excerpts = []
            for turn in reversed(history[-_CONTEXT_TURNS:]):
                output = delegation.evidence(turn["final_response"])
                summary, deliverables = _output_details(output)
                if workflow.get("format_version") == 3:
                    summary = delegation.summarize(output, summary, _excerpt)
                excerpts.append(_reference_excerpt(delegation.evidence(turn["user_message"]), summary, deliverables))
            metadata["continuation_context"] = _bounded_reference(excerpts)
            if (not thread_id and record["status"] == "completed" and workflow.get("format_version") == 3
                    and workflow != ZOTERO_V3_TEMPLATE["workflow"]):
                self._attach_task(source, metadata, "turn")
        for key in ("memory_project", "memory_count", "memory_total", "memory_sources", "memory_references"):
            metadata.pop(key, None)
        if memory_project is not None or context_selection is not None:
            metadata.update(self._safe(project_references(
                self.store, workflow, memory_project, user_input, selection=context_selection, project_id=metadata.get("project_id"))))
        if _preview:
            from .projects import preview_run, project_for_run
            return preview_run(self, project_for_run(self.store, metadata.get("project_id")), workflow,
                               overrides, metadata, session=record)
        metadata["turn"] += 1
        metadata["history"].append({"user_message": user_input})
        record.update(status="running", checkpoint_id=None, checkpoint=None, trace=[], active_bindings={}, output=None)
        return self._run_claimed(record, lambda claimed: self._run(claimed, user_input, overrides))

    def retry_session(self, session_id, *, model_overrides=None, user_input="", harness=None):
        """Retry a failed V3 session from its failed node without re-running completed nodes."""
        record = self._get(session_id)
        workflow, checkpoint = record["workflow_snapshot"], record["checkpoint"]
        if record["status"] not in {"failed", "interrupted"} or workflow.get("format_version") != 3:
            raise ConflictError("Only a failed V3 session can be retried from its failed node.")
        try:
            self.executor.validate_checkpoint(workflow, checkpoint, allow_failed=True)
        except ValueError as exc:
            raise ConflictError(str(exc)) from None
        self._check_reference_sources(record)
        if reason := self._retry_budget_error(workflow, checkpoint):
            raise ConflictError(reason)
        if workflow.get("require_explicit_workdir"):
            bound = checkpoint.get("workdir")
            if bound != record["metadata"].get("workdir") or bind_engineering_workdir(workflow, bound) != bound:
                raise ConflictError("The retry workdir no longer resolves to the bound directory.")
        overrides = self._model_overrides(workflow, model_overrides)
        note = self._safe(user_input or "")
        if harness is not None:
            record["metadata"]["harness"] = self._harness(harness)
        record["metadata"].pop("error_message", None)
        record.update(status="running", checkpoint_id=None)
        return self._run_claimed(
            record,
            lambda _: self.executor.retry(workflow, checkpoint, model_overrides=overrides, user_input=note),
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
        run_store = _LegacyRunStore(self.store, extra_cards, record["revision"])
        runner = WorkflowExecutor(run_store, self.adapter_registry, sanitize=lambda turn, cards: self._safe(turn, *cards))
        task_control.check(force=True)
        turn = runner.run_turn(
            conversation_id, user_input, flow_id=record["flow_id"], thread_context=metadata.get("thread_context"),
            continuation_context=metadata.get("continuation_context"),
            include_conversation_history=not (metadata.get("thread_id") or "continuation_context" in metadata),
            metric_session_id=record["session_id"],
            metric_flow_id=record["flow_id"],
            metric_flow_name=metadata.get("flow_name") or record["workflow_snapshot"].get("name") or record["flow_id"],
            effort_overrides=effort_overrides, before_external_node=self._check_worker_is_running,
        )
        task_control.check(force=True)
        return {
            "status": turn["status"], "checkpoint_id": None, "checkpoint": {"model_overrides": overrides},
            "trace": turn["node_runs"], "active_bindings": {}, "output": turn["final_response"],
            "conversation_id": conversation_id, "legacy_turn": turn,
        }
