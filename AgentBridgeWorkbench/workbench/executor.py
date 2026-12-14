"""Execute one workflow snapshot and record its result as an immutable turn."""

import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextvars import copy_context
from copy import deepcopy
from datetime import datetime, timezone
from subprocess import TimeoutExpired
from time import monotonic
from uuid import uuid4

from .adapters import AdapterRegistry, _CodexStalledError, agy_prompt_fits
from .graph import build_node_prompt, thread_model_nodes, validate_workflow
from .models import WORKSPACE_DEFAULTS, model_timeout_s, normalize_workflow, redact_model_card
from .telemetry import normalize_usage, sanitize_error_text
from . import task_control
from .network_recovery import route_scope
from .worker import current_worker


def _incoming(workflow):
    incoming = {node["id"]: [] for node in workflow["nodes"]}
    for edge in workflow["edges"]:
        incoming[edge["target"]].append(edge["source"])
    return incoming


def _milliseconds(start):
    return round((monotonic() - start) * 1000)


def _error_message(exc):
    if isinstance(exc, TimeoutExpired) and (
        not isinstance(exc, _CodexStalledError) or exc.reason == "deadline"
    ):
        return f"Model timed out after {exc.timeout:g} seconds."
    return sanitize_error_text(str(exc) or type(exc).__name__)


def _workspace_overrides(settings):
    overrides = {key: settings[key] for key in WORKSPACE_DEFAULTS if settings.get(key) is not None}
    if settings.get("sandbox_mode_override") is not None:
        overrides["sandbox_mode"] = settings["sandbox_mode_override"]
    return overrides


class _TurnExecution:
    def __init__(
        self, workflow, cards, user_message, history, registry, validation, *, on_metric=None,
        flow_id=None, thread_context=None, continuation_context=None, effort_overrides=None,
        before_external_node=None,
    ):
        self.workflow = workflow
        self.effort_overrides = effort_overrides or {}
        self.cards = cards
        self.user_message = user_message
        self.history = history
        self.registry = registry
        self.on_metric = on_metric
        self.before_external_node = before_external_node
        self.thread_context = thread_context
        self.continuation_context = continuation_context
        self.reference_targets = (
            thread_model_nodes(flow_id, workflow) if (thread_context or continuation_context) else set()
        )
        self.first_model = None
        self.schedule = workflow["schedule"]
        self.deadline = monotonic() + self.schedule["turn_timeout_s"]
        self.incoming = _incoming(workflow)
        self.nodes = {node["id"]: node for node in workflow["nodes"]}
        workspace = _workspace_overrides(workflow.get("workspace") or {})
        self.model_settings = {}
        self.effective_workspaces = {}
        for node_id, node in self.nodes.items():
            if node["type"] != "model":
                continue
            config = node["config"]
            card = self.cards[config["model_card_id"]]
            settings = {**card, **workspace, **_workspace_overrides(config)}
            self.model_settings[node_id] = settings
            self.effective_workspaces[node_id] = deepcopy({
                key: settings[key] if settings.get(key) is not None else default
                for key, default in WORKSPACE_DEFAULTS.items()
            })
        active = set(validation["active_node_ids"])
        self.order = [
            node_id for layer in validation["layers"] for node_id in layer if node_id in active
        ]
        self.outputs = {}
        self.runs = {}
        self.attempts = {}
        self.calls = 0
        self.lock = threading.Lock()
        self.active_metrics = {}
        self.aborted = False
        self.stop_on_error = self.schedule["failure_policy"] == "stop_on_error"

    def _run_record(self, node_id, status, *, start=None, output="", error=None, **details):
        node = self.nodes[node_id]
        card_id = node["config"]["model_card_id"] if node["type"] == "model" else None
        workspace = self.effective_workspaces.get(node_id)
        if workspace is not None:
            details = {**workspace, "effective_workspace": workspace, **details}
        return {
            "node_id": node_id,
            "node_type": node["type"],
            "label": node.get("label") or node_id,
            "model_card_id": card_id,
            "model_id": self.cards.get(card_id, {}).get("model_id"),
            "status": status,
            "latency_ms": _milliseconds(start) if start is not None else 0,
            "output_text": output,
            "error_message": error,
            **details,
        }

    def _final_output(self, node_id):
        return "\n\n".join(
            self.outputs[source] for source in self.incoming[node_id] if self.outputs.get(source)
        )

    def _run_non_model(self, node_id):
        node = self.nodes[node_id]
        if node["type"] == "user_input":
            output = self.user_message
        elif node["type"] == "context_input":
            output = node["config"].get("text", "")
        else:
            output = self._final_output(node_id)
        return self._run_record(node_id, "success", output=output)

    def _reserve_call(self, deadline, attempts, previous_start, budget_s):
        if self.before_external_node is not None:
            self.before_external_node()
        with self.lock:
            if self.aborted:
                raise RuntimeError("Turn execution stopped.")
            remaining = min(budget_s, deadline - monotonic())
            if remaining <= 0:
                raise RuntimeError("Turn timeout exceeded." if deadline == self.deadline else "Node timeout exceeded.")
            if self.calls >= self.schedule["max_calls_per_turn"]:
                raise RuntimeError("Model call budget exhausted (max_calls_per_turn).")
            if attempts:
                attempts[-1]["status"] = "retried"
                attempts[-1].setdefault("latency_ms", _milliseconds(previous_start))
            self.calls += 1
            attempts.append({
                "attempt": len(attempts) + 1,
                "status": "running",
                "timeout_s": remaining,
            })

    def _publish_metric(self, node_id, metric):
        # Serialize terminal publication with turn cancellation and discard late updates.
        with self.lock:
            if self.aborted:
                return
            if metric["status"] == "running":
                self.active_metrics[node_id] = metric
            else:
                self.active_metrics.pop(node_id, None)
            self._write_metric(metric)

    def _write_metric(self, metric):
        if self.on_metric is not None:
            try:
                self.on_metric(metric)
            except Exception:
                pass

    def _run_model(self, node_id, upstream, include_reference):
        start = monotonic()
        started_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        node = self.nodes[node_id]
        config = node["config"]
        card = self.model_settings[node_id]
        workspace = self.effective_workspaces[node_id]
        run_effort = self.effort_overrides.get(node_id)
        node_effort = config.get("effort_override")
        effort = run_effort or node_effort or card["effort"]
        effort_source = "run_override" if run_effort else "node_override" if node_effort else "model_card"
        timeout_s = model_timeout_s(config, card.get("timeout_s"), self.schedule)
        deadline = min(self.deadline, start + timeout_s)
        # Subtracting the clock from a rounded absolute deadline can add a fraction
        # of a tick. Never give the adapter or the audit log more than either limit.
        budget_s = min(timeout_s, self.schedule["turn_timeout_s"])
        sandbox = workspace["sandbox_mode"]
        retries = config.get("max_retries_override")
        if retries is None:
            retries = self.schedule["default_max_retries"]
        attempts = self.attempts[node_id]
        last_usage = {}
        details = {
            "effective_effort": effort,
            "effort": effort,
            "effort_source": effort_source,
            "sandbox_mode": sandbox,
            "timeout_s": timeout_s,
            "rendered_prompt": "",
        }
        try:
            max_chars = self.schedule["max_context_chars"]
            provider = card["provider"]

            def fits(prompt):
                return provider != "agy_cli" or agy_prompt_fits(
                    card, prompt, effort=effort, timeout_s=timeout_s, max_chars=max_chars,
                )

            protect = self.thread_context is not None or self.continuation_context is not None
            options = {"max_context_chars": max_chars, "provider": provider}
            prompt = build_node_prompt(
                node, self.workflow, upstream, self.history, **options,
                thread_context=self.thread_context if include_reference else None,
                continuation_context=self.continuation_context if include_reference else None,
                fits=fits if protect else None,
            )
            if not protect and config.get("system_prompt"):
                mandatory = f"[System prompt]\n{config['system_prompt']}"
                if not prompt["prompt"].startswith(mandatory) or not fits(prompt["prompt"]):
                    prompt = build_node_prompt(node, self.workflow, upstream, self.history, **options, fits=fits)
            details["rendered_prompt"] = prompt["prompt"]
            metric_id = uuid4().hex
            attempt_started = None

            def emit_metric(status, *, usage=None, out_chars=0, err=""):
                nonlocal last_usage
                if isinstance(usage, dict) and usage:
                    last_usage = usage
                self._publish_metric(node_id, {
                    "id": metric_id,
                    "node_id": node_id,
                    "node_label": node.get("label") or node_id,
                    "node_type": "model",
                    "role": config.get("role") or "model",
                    "card_id": config.get("model_card_id") or "",
                    "model_id": card.get("model_id") or "",
                    "provider": card.get("provider") or "",
                    "effort": effort or "",
                    "status": status,
                    **normalize_usage(last_usage),
                    "prompt_chars": len(prompt["prompt"]),
                    "output_chars": out_chars,
                    "latency_ms": _milliseconds(start),
                    "recovery_timeout_s": max(self.schedule["turn_timeout_s"], timeout_s),
                    "error_message": sanitize_error_text(err) if err else "",
                    "created_at": started_at,
                })

            def before_attempt():
                nonlocal attempt_started
                self._reserve_call(deadline, attempts, attempt_started, budget_s)
                attempt_started = monotonic()

            def on_recovery(event):
                kind = event["event"]
                if kind == "attempt_failed":
                    with self.lock:
                        if attempt_started is not None and not self.aborted:
                            attempts[-1].setdefault("latency_ms", _milliseconds(attempt_started))
                            if event.get("reason"):
                                attempts[-1].setdefault("reason", event["reason"])
                elif kind in {"reconnect_wait", "retry_scheduled", "attempt_started"}:
                    emit_metric("running")

            emit_metric("running")
            try:
                recovery = {}
                if isinstance(self.registry, AdapterRegistry):
                    recovery = {
                        "deadline": deadline, "max_attempts": retries + 1,
                        "before_attempt": before_attempt, "on_recovery": on_recovery,
                    }
                else:
                    before_attempt()
                effective_timeout = min(budget_s, deadline - monotonic())
                if effective_timeout <= 0:
                    raise TimeoutExpired(card.get("provider", "model"), timeout_s)
                result = self.registry.invoke(
                    card, prompt["prompt"], effort=effort, timeout_s=effective_timeout,
                    sandbox_mode=sandbox, workdir=workspace["workdir"], node_id=node_id,
                    on_usage=lambda usage: emit_metric("running", usage=usage), **recovery,
                )
                output = result["output_text"]
            except Exception as exc:
                error = _error_message(exc)
                with self.lock:
                    if attempts:
                        attempts[-1].update(status="failed", error_message=error)
                        attempts[-1].setdefault("latency_ms", _milliseconds(attempt_started))
                emit_metric("failed", usage=getattr(exc, "usage", None), err=error)
            else:
                with self.lock:
                    if attempts:
                        attempts[-1].update(status="success", latency_ms=_milliseconds(attempt_started))
                emit_metric("completed", usage=result.get("usage"), out_chars=len(output or ""))
                return self._run_record(
                    node_id, "success", start=start, output=output,
                    session_id=result.get("session_id"), usage=last_usage, **details,
                )
        except Exception as exc:
            error = _error_message(exc)
        return self._run_record(
            node_id, "failed", start=start, error=error, usage=last_usage, **details,
        )

    def _record(self, node_id, run):
        self.runs[node_id] = run
        if run["status"] == "success":
            self.outputs[node_id] = run["output_text"]

    def run(self):
        pending = set(self.order)
        running = {}
        failure = None
        stopped_by = None
        concurrency = self.schedule["max_concurrency"]
        pool = ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="workbench-model")
        try:
            while pending or running:
                # Finish the current parallel batch before acknowledging a pause.
                if not running:
                    self.deadline += task_control.boundary()
                if monotonic() >= self.deadline:
                    stopped_by = "Turn timeout exceeded."
                    break
                for node_id in self.order:
                    if running and task_control.check(force=True) == "pausing":
                        break
                    if node_id not in pending or not all(
                        source in self.runs for source in self.incoming[node_id]
                    ):
                        continue
                    if self.nodes[node_id]["type"] == "model":
                        if len(running) >= concurrency:
                            continue
                        if self.before_external_node is not None:
                            self.before_external_node()
                        upstream = {
                            source: self.outputs[source] for source in self.incoming[node_id]
                            if source in self.outputs
                        }
                        with self.lock:
                            self.attempts[node_id] = []
                        if self.first_model is None:
                            self.first_model = node_id
                        include_reference = node_id in self.reference_targets or (
                            not self.reference_targets and node_id == self.first_model
                        )
                        running[pool.submit(copy_context().run, self._run_model, node_id, upstream, include_reference)] = (
                            node_id, monotonic()
                        )
                    else:
                        self._record(node_id, self._run_non_model(node_id))
                    pending.remove(node_id)
                if running:
                    done, _ = wait(
                        running, timeout=max(0, self.deadline - monotonic()),
                        return_when=FIRST_COMPLETED,
                    )
                    if self.before_external_node is not None:
                        self.before_external_node()
                    if not done:
                        stopped_by = "Turn timeout exceeded."
                        break
                    for future in list(running):
                        if future not in done:
                            continue
                        node_id, _ = running.pop(future)
                        run = future.result()
                        self._record(node_id, run)
                        if run["status"] == "failed" and failure is None:
                            failure = run["error_message"]
                    if failure is not None and self.stop_on_error:
                        stopped_by = failure
                        break
        finally:
            with self.lock:
                self.aborted = True
                attempts = deepcopy(self.attempts)
                calls = self.calls
                active_metrics = self.active_metrics.copy()
            pool.shutdown(wait=False, cancel_futures=True)

        if stopped_by is not None:
            for _, (node_id, started) in running.items():
                metric = active_metrics.get(node_id)
                if metric is not None:
                    self._write_metric({
                        **metric,
                        "status": "failed",
                        "latency_ms": _milliseconds(started),
                        "error_message": sanitize_error_text(stopped_by),
                    })
                active_attempts = attempts.get(node_id, [])
                for attempt in active_attempts:
                    if attempt["status"] == "running":
                        attempt.update(
                            status="failed", latency_ms=_milliseconds(started),
                            error_message=stopped_by,
                        )
                self.runs[node_id] = self._run_record(
                    node_id, "failed", start=started, error=stopped_by,
                    usage=normalize_usage(metric) if metric else {},
                )
            for node_id in pending:
                self.runs[node_id] = self._run_record(node_id, "skipped", error=stopped_by)

        final_id = next(node_id for node_id in self.order if self.nodes[node_id]["type"] == "final_output")
        error = stopped_by or failure
        status = "completed"
        final_response = self.outputs.get(final_id, "")
        if error is not None:
            status = "failed" if self.stop_on_error else "partial"
            if not self.stop_on_error and final_id not in self.outputs:
                final_response = self._final_output(final_id)
        return {
            "node_runs": [
                {
                    **self.runs[node_id],
                    "attempts": len(attempts.get(node_id, [])),
                    "attempt_count": len(attempts.get(node_id, [])),
                    "attempt_log": attempts.get(node_id, []),
                }
                for node_id in self.order
            ],
            "total_model_calls": calls,
            "final_response": final_response,
            "status": status,
            "error_message": error,
        }


class WorkflowExecutor:
    def __init__(self, store, adapter_registry, *, sanitize=None):
        self.store = store
        self.adapter_registry = adapter_registry
        self.sanitize = sanitize

    def preview_prompt(self, conversation_id, workflow, node_id, sample_user_message):
        if not isinstance(sample_user_message, str):
            raise ValueError("sample_user_message must be a string.")
        if conversation_id is not None:
            conversation, cards = self.store.capture_run_context(conversation_id)
            history = conversation["turns"]
        else:
            cards = {card["id"]: card for card in self.store.list_model_cards()}
            history = []
        validation = validate_workflow(workflow, cards, require_executable=False)
        if not validation["valid"]:
            raise ValueError("\n".join(validation["errors"]))
        workflow = normalize_workflow(workflow)
        nodes = {node["id"]: node for node in workflow["nodes"]}
        if node_id not in nodes:
            raise KeyError(node_id)
        node = nodes[node_id]
        if node["type"] != "model":
            raise ValueError("Select a model node to preview its prompt.")
        card = cards.get(node.get("config", {}).get("model_card_id"), {})
        upstream = {}
        for source in _incoming(workflow)[node_id]:
            source_node = nodes[source]
            if source_node["type"] == "user_input":
                upstream[source] = sample_user_message
            elif source_node["type"] == "context_input":
                upstream[source] = source_node.get("config", {}).get("text", "")
            else:
                label = source_node.get("label") or source
                upstream[source] = f"[Preview output from {label}]"
        return build_node_prompt(
            node, workflow, upstream, history,
            max_context_chars=workflow["schedule"]["max_context_chars"],
            provider=card.get("provider"),
        )

    @route_scope()
    def run_turn(
        self, conversation_id, user_message, *, flow_id=None, thread_context=None,
        continuation_context=None, include_conversation_history=True,
        metric_session_id=None, metric_flow_id=None, metric_flow_name=None, effort_overrides=None,
        before_external_node=None,
    ):
        if not isinstance(user_message, str) or not user_message.strip():
            raise ValueError("A non-empty user message is required.")
        conversation, cards = self.store.capture_run_context(conversation_id)
        workflow = conversation["workflow"]
        validation = validate_workflow(workflow, cards)
        if not validation["valid"]:
            raise ValueError("\n".join(validation["errors"]))
        workflow = normalize_workflow(workflow)
        model_ids = dict.fromkeys(
            node.get("config", {}).get("model_card_id")
            for node in workflow["nodes"] if node["type"] == "model"
        )
        run_cards = {card_id: cards[card_id] for card_id in model_ids if card_id in cards}
        resolved_session_id = metric_session_id or conversation_id
        resolved_flow_id = metric_flow_id or flow_id or workflow.get("name") or f"conversation:{conversation_id}"
        resolved_flow_name = metric_flow_name or conversation.get("title") or workflow.get("name") or "对话流程"
        worker = current_worker()

        def _record_legacy_metric(event):
            if not hasattr(self.store, "record_node_metric"):
                return
            payload = {
                **event,
                **worker,
                "session_id": resolved_session_id,
                "flow_id": resolved_flow_id,
                "flow_name": resolved_flow_name,
            }
            if self.sanitize is not None:
                payload = self.sanitize(payload, run_cards.values())
            self.store.record_node_metric(payload)

        execution = _TurnExecution(
            workflow, run_cards, user_message, conversation["turns"] if include_conversation_history else [],
            self.adapter_registry, validation, on_metric=_record_legacy_metric,
            flow_id=flow_id, thread_context=thread_context, continuation_context=continuation_context,
            effort_overrides=effort_overrides, before_external_node=before_external_node,
        )
        from .workspace_guard import legacy_scope
        with legacy_scope(execution.effective_workspaces, resolved_session_id):
            result = execution.run()
        record = {
            "user_message": user_message,
            "workflow_version": conversation["workflow_version"],
            "workflow_snapshot": workflow,
            "model_cards_snapshot": {card_id: redact_model_card(card) for card_id, card in run_cards.items()},
            **result,
        }
        if self.sanitize is not None:
            record = self.sanitize(record, run_cards.values())
        return self.store.create_turn(conversation_id, record)
