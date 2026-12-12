"""Offline checks for node metrics and legacy executor recovery accounting."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from run_flow import run_cli
from workbench.adapters import AdapterRegistry, _CodexStalledError
from workbench.executor import WorkflowExecutor, _TurnExecution
from workbench.models import normalize_workflow
from workbench.registry_sync import SharedRegistryBridge
from workbench.session_runtime import SessionRuntime, graceful_worker_signals
from workbench.storage import ConflictError, WorkbenchStore
from workbench.telemetry import summarize_metrics, summarize_trace_usage
from workbench.worker import WorkerInterrupted, current_worker, process_identity


class NodeTelemetryTests(unittest.TestCase):
    def test_elapsed_grows_until_terminal_and_averages_use_finished_nodes(self):
        start = datetime(2026, 1, 2, tzinfo=timezone.utc)
        rows = [
            {"id": "first", "node_type": "model", "session_id": "session", "status": "completed",
             "created_at": start.isoformat(), "latency_ms": 10_000},
            {"id": "second", "node_type": "model", "session_id": "session", "status": "running",
             "created_at": (start + timedelta(seconds=5)).isoformat(), "latency_ms": 1200},
        ]
        first = summarize_metrics(rows, now=start + timedelta(seconds=17))
        second = summarize_metrics(rows, now=start + timedelta(seconds=20))
        self.assertEqual(first["totals"]["avg_latency_ms"], 10_000)
        self.assertEqual(first["active_runs"][0]["latency_ms"], 12_000)
        self.assertEqual(second["active_runs"][0]["latency_ms"], 15_000)
        session = second["recent_sessions"][0]
        self.assertEqual(session["total_latency_ms"], 25_000)
        self.assertEqual(session["wall_clock_latency_ms"], 20_000)
        self.assertEqual(session["status"], "running")
        rows[1].update(status="partial", latency_ms=15_000)
        rows.append({"node_type": "model", "session_id": "session", "status": "skipped"})
        rows.append({
            "id": "tool", "node_type": "tool", "session_id": "session", "status": "completed",
            "created_at": (start + timedelta(seconds=22)).isoformat(), "latency_ms": 10_000,
        })
        later = summarize_metrics(rows, now=start + timedelta(seconds=50))
        self.assertEqual(later["active_runs"], [])
        session = later["recent_sessions"][0]
        self.assertEqual((session["avg_latency_ms"], session["wall_clock_latency_ms"]), (12_500, 20_000))
        self.assertEqual((session["status"], session["calls"], session["failed"], session["skipped"]),
                         ("partial", 2, 0, 1))
        self.assertEqual((session["nodes"][-1]["node_type"], session["nodes"][-1]["status"]), ("tool", "completed"))

    def test_trace_retry_marker_and_running_snapshots_are_not_billable_calls(self):
        node = {"type": "model", "node_id": "m", "metric_id": "m1", "started_at": "2026-01-02T00:00:00+00:00"}
        trace = [
            {**node, "event": "running", "usage": {"total_tokens": 10}},
            {**node, "event": "retry_scheduled"},
            {**node, "type": "model_recovery", "event": "attempt_failed"},
            {**node, "event": "running", "usage": {"total_tokens": 15}},
            {**node, "event": "completed", "latency_ms": 3000, "usage": {"total_tokens": 22}},
            {"type": "model", "node_id": "unused", "event": "skipped"},
        ]
        summary = summarize_trace_usage(trace)
        self.assertEqual((summary["calls"], summary["failed"], summary["total_tokens"]), (1, 0, 22))
        self.assertEqual((summary["skipped"], summary["nodes"][-1]["status"]), (1, "skipped"))
        self.assertEqual((summary["avg_latency_ms"], summary["wall_clock_latency_ms"]), (3000, 3000))

    def test_unknown_status_does_not_roll_up_as_completed_and_runtime_metrics_reconcile(self):
        start = datetime(2026, 1, 2, tzinfo=timezone.utc)
        rows = [
            {"id": "a", "node_type": "model", "session_id": "s1", "status": "completed",
             "created_at": start.isoformat(), "latency_ms": 1000},
            {"id": "b", "node_type": "model", "session_id": "s1", "status": "future_state",
             "created_at": start.isoformat(), "latency_ms": 500},
        ]
        summary = summarize_metrics(rows, now=start + timedelta(seconds=2))
        self.assertEqual(summary["recent_sessions"][0]["status"], "future_state")

        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = WorkbenchStore(root / "test.sqlite3")
            try:
                registry = SharedRegistryBridge(root / "registry.json")
                registry.load_or_seed()

                class FakeAdapter:
                    def invoke(self, _card, _prompt, *, on_usage=None, **_kwargs):
                        if on_usage:
                            on_usage({"input_tokens": 10, "output_tokens": 5, "total_tokens": 15})
                        return {"output_text": '{"route":"a"}', "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}}

                runtime = SessionRuntime(store, registry, adapter_registry=FakeAdapter())
                # 1. Router-skipped V3 model node must be visible as skipped in usage metrics.
                branch_flow = {
                    "format_version": 3, "name": "Branch", "goal": "Skip branch B",
                    "nodes": [
                        {"id": "in", "type": "user_input", "label": "In", "config": {}},
                        {"id": "r", "type": "router", "label": "Route", "config": {
                            "field": "go", "routes": {"a": "branch_a"}, "default": "branch_b",
                        }},
                        {"id": "branch_a", "type": "model", "label": "A", "config": {"role": "executor", "card_id": "sol"}},
                        {"id": "branch_b", "type": "model", "label": "B", "config": {"role": "executor", "card_id": "sol"}},
                        {"id": "out", "type": "final_output", "label": "Out", "config": {}},
                    ],
                    "edges": [
                        {"source": "in", "target": "r"},
                        {"source": "r", "target": "branch_a"},
                        {"source": "r", "target": "branch_b"},
                        {"source": "branch_a", "target": "out"},
                        {"source": "branch_b", "target": "out"},
                    ],
                }
                ran = runtime.start_session({"id": "branch_flow", "workflow": branch_flow}, {"go": "a"})
                metrics = runtime.get_usage_metrics(session_id=ran["session_id"])
                statuses = {n["node_id"]: n["status"] for n in metrics["recent_sessions"][0]["nodes"]}
                self.assertEqual(statuses["branch_b"], "skipped")
                self.assertEqual(metrics["totals"]["skipped"], 1)

                # 2. Running session detail exposes live node_metrics usage & elapsed time.
                live_session = store.create_v3_session({
                    "session_id": "live-sess-1", "workflow_snapshot": branch_flow, "flow_id": "branch_flow",
                    "status": "running", "metadata": {"created_at": start.isoformat(), "turn": 1, "workdir": None, "history": []},
                })
                store.record_node_metric({
                    "id": "m-live", "session_id": live_session["session_id"], "flow_id": "branch_flow",
                    "flow_name": "Branch", "node_id": "branch_a", "node_label": "A", "node_type": "model",
                    "card_id": "sol", "status": "running", "total_tokens": 15, "input_tokens": 10,
                    "output_tokens": 5, "latency_ms": 2000, "created_at": start.isoformat(),
                })
                detail = runtime.get_session(live_session["session_id"])
                self.assertEqual(detail["usage_summary"]["total_tokens"], 15)
                self.assertEqual(detail["usage_summary"]["running"], 1)
                self.assertEqual(len(detail["usage_summary"]["nodes"]), 1)

                # 3. Legacy V2 session metrics reconcile across global, session_id, and flow_id queries.
                legacy = runtime.start_session("direct_sol", "hello legacy")
                by_sid = runtime.get_usage_metrics(session_id=legacy["session_id"])
                by_fid = runtime.get_usage_metrics(flow_id="direct_sol")
                self.assertEqual(by_sid["totals"]["total_tokens"], 15)
                self.assertEqual(by_fid["totals"]["total_tokens"], 15)
            finally:
                store.close()


class WorkerRecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.db_path = root / "test.sqlite3"
        self.store = WorkbenchStore(self.db_path)
        self.addCleanup(self.store.close)
        self.registry = SharedRegistryBridge(root / "registry.json")
        self.registry.load_or_seed()
        self.runtime = SessionRuntime(self.store, self.registry)
        self.flow = {
            "format_version": 3, "name": "Worker recovery", "goal": "Exercise running node state",
            "nodes": [
                {"id": "in", "type": "user_input", "label": "In", "config": {}},
                {"id": "model", "type": "model", "label": "Model", "config": {"role": "executor", "card_id": "sol"}},
                {"id": "out", "type": "final_output", "label": "Out", "config": {}},
            ],
            "edges": [{"source": "in", "target": "model"}, {"source": "model", "target": "out"}],
        }

    def seed_running(self, session_id, owner=None, *, old=False):
        from workbench.models import DEFAULT_SCHEDULE
        stale_seconds = DEFAULT_SCHEDULE["turn_timeout_s"] + 3600
        started_at = (datetime.now(timezone.utc) - timedelta(seconds=stale_seconds if old else 0)).isoformat()
        owner = owner or {}
        session = self.store.create_v3_session({
            "session_id": session_id, "flow_id": "worker-recovery", "workflow_snapshot": self.flow, "status": "running",
            "metadata": {"created_at": started_at, "history": [], "turn": 1, **owner},
        })
        self.store.record_node_metric({
            "id": f"{session_id}-model", "session_id": session_id, "flow_id": session["flow_id"],
            "node_id": "model", "status": "running", "created_at": started_at, "total_tokens": 12, **owner,
        }, session_revision=session["revision"])
        if old:
            with self.store._lock, self.store._conn:
                self.store._conn.execute("UPDATE v3_sessions SET updated_at = ? WHERE session_id = ?", (started_at, session_id))
                self.store._conn.execute("UPDATE node_metrics SET updated_at = NULL WHERE session_id = ?", (session_id,))
        return session

    def test_query_preserves_live_worker_then_telemetry_reconciles_exit(self):
        child = subprocess.Popen([sys.executable, "-B", "-c", "import time; time.sleep(60)"])
        try:
            alive, start_id = process_identity(child.pid)
            self.assertTrue(alive)
            self.assertTrue(start_id)
            owner = {**current_worker(), "worker_pid": child.pid, "worker_start_id": start_id}
            session = self.seed_running("real-child", owner)
            live = self.runtime.get_session("real-child")
            self.assertEqual(live["status"], "running")
            self.assertEqual(live["worker_start_id"], start_id)
            self.assertTrue(self.runtime.get_usage_metrics()["active_runs"])
            with self.assertRaises(ConflictError):
                self.runtime.cancel_session("real-child")
        finally:
            child.terminate()
            child.wait(timeout=5)

        recovered = self.runtime.get_usage_metrics(session_id="real-child")
        self.assertEqual(recovered["active_runs"], [])
        for bucket in (recovered["totals"], recovered["by_node"][0]):
            self.assertEqual((bucket["interrupted"], bucket["failed"], bucket["total_tokens"]), (1, 1, 12))
        node = recovered["metrics"][0]
        self.assertEqual((node["status"], node["total_tokens"]), ("interrupted", 12))
        detail = self.runtime.get_session("real-child")
        self.assertEqual(detail["status"], "interrupted")
        self.assertEqual(detail["finished_at"], node["finished_at"])
        self.assertEqual(detail["trace"][-1]["event"], "interrupted")
        self.assertEqual(detail["usage_summary"]["running"], 0)
        for id in ("real-child-model", "late-node"):
            self.store.record_node_metric({
                "id": id, "session_id": "real-child", "status": "running",
            }, session_revision=session["revision"])
        self.assertEqual(self.runtime.get_usage_metrics(session_id="real-child")["metrics"], [node])

    def test_startup_recovery_handles_pid_reuse_and_ownerless_staleness(self):
        self.seed_running("reused", {**current_worker(), "worker_start_id": "different-process-birth"})
        self.seed_running("stale", old=True)
        self.seed_running("fresh")
        self.seed_running("other-host", {**current_worker(), "worker_host": "different-host"}, old=True)
        restarted = SessionRuntime(self.store, self.registry)
        sessions = {record["session_id"]: record for record in restarted.list_sessions()}
        self.assertEqual(sessions["reused"]["status"], "interrupted")
        self.assertEqual(sessions["stale"]["status"], "interrupted")
        stopped = self.store.list_node_metrics(session_id="stale")[0]
        self.assertLess(stopped["latency_ms"], 1000)
        self.assertEqual(sessions["fresh"]["status"], "running")
        self.assertEqual(sessions["other-host"]["status"], "running")
        self.assertEqual(restarted.cancel_session("fresh")["status"], "cancelled")
        self.assertEqual(self.store.list_node_metrics(session_id="fresh")[0]["status"], "cancelled")
        self.assertEqual(restarted.cleanup_stale_sessions(), [])

    def test_cli_reports_sessions_closed_by_cleanup_or_cancel(self):
        options = ["--db", str(self.db_path), "--registry", str(self.registry.path)]
        owner = {**current_worker(), "worker_start_id": "different-process-birth"}
        self.seed_running("stale", owner)
        with redirect_stdout(StringIO()) as stdout:
            self.assertEqual(run_cli([*options, "--v3-cleanup"]), 0)
        [session] = json.loads(stdout.getvalue())["interrupted_sessions"]
        self.assertEqual((session["session_id"], session["status"]), ("stale", "interrupted"))
        self.assertEqual(self.store.list_node_metrics(session_id="stale")[0]["status"], "interrupted")

        self.seed_running("cancel-target", owner)
        with redirect_stdout(StringIO()) as stdout:
            self.assertEqual(run_cli([*options, "--v3-cancel", "cancel-target"]), 0)
        session = json.loads(stdout.getvalue())
        self.assertEqual((session["session_id"], session["status"]), ("cancel-target", "cancelled"))
        self.assertEqual(self.store.list_node_metrics(session_id="cancel-target")[0]["status"], "cancelled")

    def test_signal_unwinds_running_model_and_preserves_partial_usage_from_thread(self):
        for signum in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signum=signum):
                def invoke(_card, _prompt, *, on_usage, **_options):
                    callback = Thread(target=on_usage, args=({"total_tokens": 23},))
                    callback.start()
                    callback.join(timeout=5)
                    signal.raise_signal(signum)

                runtime = SessionRuntime(self.store, self.registry, adapter_registry=SimpleNamespace(invoke=invoke))
                with self.assertRaises(WorkerInterrupted), graceful_worker_signals():
                    runtime.start_session(self.flow, "Run test")
                detail = runtime.list_sessions()[0]
                self.assertEqual(detail["status"], "interrupted")
                metric = self.store.list_node_metrics(session_id=detail["session_id"])[0]
                self.assertEqual((metric["status"], metric["total_tokens"]), ("interrupted", 23))
                self.assertEqual(metric["worker_pid"], detail["worker_pid"])
                self.assertEqual(metric["worker_start_id"], detail["worker_start_id"])

    def test_worker_shutdown_is_scoped_to_its_runtime_and_finalizes_running_tools(self):
        entered, release = Event(), Event()
        results, shutdowns, tool_calls = [], [], []

        def tool_runner(node, *_args):
            tool_calls.append(node["id"])
            entered.set()
            release.wait(5)
            return "Tool returned after shutdown"

        adapter = SimpleNamespace(interrupt_active_processes=lambda: shutdowns.append(True))
        runtime = SessionRuntime(self.store, self.registry, adapter_registry=adapter, tool_runner=tool_runner)
        self.flow["nodes"][1].update(type="tool", config={"tool_name": "test_tool"})
        self.flow["nodes"].insert(2, {**self.flow["nodes"][1], "id": "next_tool"})
        self.flow["edges"][1:2] = [{"source": "model", "target": "next_tool"}, {"source": "next_tool", "target": "out"}]
        worker = Thread(target=lambda: results.append(runtime.start_session(self.flow, "Run a tool")))
        worker.start()
        try:
            self.assertTrue(entered.wait(5))
            active = runtime.get_usage_metrics()["active_runs"][0]
            self.assertEqual(active["node_type"], "tool")
            observer = SessionRuntime(self.store, self.registry)
            observer.interrupt_owned_sessions()
            self.assertEqual(runtime.get_session(active["session_id"])["status"], "running")
            runtime.interrupt_owned_sessions()
            runtime.interrupt_owned_sessions()
            self.assertEqual(shutdowns, [True])
        finally:
            release.set()
            worker.join(timeout=5)
        self.assertEqual(tool_calls, ["model"])
        self.assertEqual(results[0]["status"], "interrupted")
        summary = self.runtime.get_usage_metrics()
        self.assertEqual(summary["totals"]["calls"], 0)
        self.assertEqual(summary["recent_sessions"][0]["status"], "interrupted")
        self.assertEqual(summary["recent_sessions"][0]["finished_at"], results[0]["finished_at"])
        self.assertEqual(summary["metrics"][0]["status"], "interrupted")

    def test_ownerless_legacy_metric_honors_configured_timeout_during_usage_query(self):
        workflow = self.store.get_template("direct_sol")["workflow"]
        workflow["schedule"]["turn_timeout_s"] = 7200
        model = next(node for node in workflow["nodes"] if node["type"] == "model")
        model["config"]["timeout_s_override"] = 7200
        conversation_id = self.store.create_conversation("Long Sol run", workflow)["id"]
        entered, release = Event(), Event()

        def invoke(_card, _prompt, *, timeout_s, **_options):
            self.assertGreater(timeout_s, 3601)
            self.assertLessEqual(timeout_s, 7200)
            entered.set()
            self.assertTrue(release.wait(5))
            return {"output_text": "done", "usage": {"total_tokens": 123}}

        executor = WorkflowExecutor(self.store, SimpleNamespace(invoke=invoke))
        with ThreadPoolExecutor(max_workers=1) as workers, patch("workbench.executor.current_worker", return_value={}):
            pending = workers.submit(executor.run_turn, conversation_id, "Long request", flow_id="direct_sol")
            try:
                self.assertTrue(entered.wait(5))
                [row] = self.store.list_node_metrics(session_id=conversation_id)
                self.assertIsNone(row["worker_pid"])
                started = datetime.fromisoformat(row["created_at"])
                with patch("workbench.session_runtime.datetime", wraps=datetime) as clock:
                    clock.now.return_value = started + timedelta(seconds=3601)
                    running = self.runtime.get_usage_metrics(session_id=conversation_id)
                    self.assertEqual([item["status"] for item in running["active_runs"]], ["running"])
                    clock.now.return_value = started + timedelta(seconds=7201)
                    running = self.runtime.get_usage_metrics(session_id=conversation_id)
                    self.assertEqual([item["status"] for item in running["active_runs"]], ["running"])
            finally:
                release.set()
            self.assertEqual(pending.result(timeout=5)["status"], "completed")

        metrics = self.runtime.get_usage_metrics(session_id=conversation_id)
        self.assertEqual(metrics["active_runs"], [])
        self.assertEqual([(item["status"], item["total_tokens"]) for item in metrics["metrics"]],
                         [("completed", 123)])

    def test_legacy_shutdown_while_waiting_never_starts_downstream_model(self):
        entered, release = Event(), Event()
        called_nodes = []

        def invoke(_card, _prompt, *, node_id, on_usage, **_options):
            called_nodes.append(node_id)
            if node_id == "neon":
                on_usage({"total_tokens": 42})
                entered.set()
                self.assertTrue(release.wait(5))
            return {"output_text": "node returned", "usage": {"total_tokens": 123}}

        runtime = SessionRuntime(self.store, self.registry, adapter_registry=SimpleNamespace(invoke=invoke))
        with ThreadPoolExecutor(max_workers=1) as workers:
            pending = workers.submit(runtime.start_session, "draft_review", "Review this draft")
            try:
                self.assertTrue(entered.wait(5))
                [active] = runtime.list_sessions()
                self.assertEqual(active["status"], "running")
                runtime.interrupt_owned_sessions()
                self.assertEqual(runtime.get_session(active["session_id"])["status"], "interrupted")
            finally:
                release.set()
            done = pending.result(timeout=5)

        self.assertEqual(called_nodes, ["neon"])
        self.assertEqual(done["status"], "interrupted")
        [metric] = self.store.list_node_metrics(session_id=done["session_id"])
        self.assertEqual((metric["node_id"], metric["status"], metric["total_tokens"]), ("neon", "interrupted", 42))


class LegacyRecoveryTests(unittest.TestCase):
    class RecoveringAdapter(AdapterRegistry):
        def invoke(self, _card, _prompt, *, before_attempt, on_usage, on_recovery, max_attempts, **options):
            self.invocations = getattr(self, "invocations", 0) + 1
            self.options = {**options, "max_attempts": max_attempts}
            before_attempt()
            on_usage({"total_tokens": 10})
            on_usage({"total_tokens": 15})
            if max_attempts == 1:
                raise RuntimeError("Connection interrupted")
            on_recovery({"event": "retry_scheduled"})
            before_attempt()
            on_recovery({"event": "attempt_started"})
            on_usage({"total_tokens": 22})
            return {"output_text": "fixture", "usage": {"total_tokens": 22}}

    def run_turn(self, *, retries, max_calls, adapter=None):
        workflow = normalize_workflow({
            "nodes": [
                {"id": "in", "type": "user_input"},
                {"id": "m", "type": "model", "config": {"model_card_id": "card", "timeout_s_override": 1500}},
                {"id": "out", "type": "final_output"},
            ],
            "edges": [{"source": "in", "target": "m"}, {"source": "m", "target": "out"}],
            "schedule": {"default_max_retries": retries, "max_calls_per_turn": max_calls},
        })
        if adapter is None:
            adapter = self.RecoveringAdapter()
        metrics = []
        with TemporaryDirectory() as directory:
            store = WorkbenchStore(Path(directory) / "test.sqlite3")
            try:
                def record(metric):
                    metrics.append(metric)
                    store.record_node_metric({**metric, "session_id": "fixture"})

                execution = _TurnExecution(
                    workflow, {"card": {"provider": "codex_cli", "model_id": "fixture", "effort": "high"}},
                    "fixture", [], adapter,
                    {"active_node_ids": ["in", "m", "out"], "layers": [["in"], ["m"], ["out"]]},
                    on_metric=record,
                )
                turn = execution.run()
                rows = store.list_node_metrics(session_id="fixture")
            finally:
                store.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["id"], rows[0]["status"], rows[0]["total_tokens"]),
                         (metrics[-1]["id"], metrics[-1]["status"], metrics[-1]["total_tokens"]))
        return turn, adapter, metrics

    def test_same_tick_rounding_never_extends_model_or_attempt_budget(self):
        # The deadline crosses a binary precision boundary on this clock tick.
        tick = 65535.002
        self.assertGreater((tick + 1500) - tick, 1500)
        with patch("workbench.executor.monotonic", return_value=tick):
            turn, adapter, _ = self.run_turn(retries=1, max_calls=2)
        self.assertEqual(turn["status"], "completed")
        self.assertEqual(adapter.options["timeout_s"], 1500)
        logs = turn["node_runs"][1]["attempt_log"]
        self.assertEqual([attempt["timeout_s"] for attempt in logs], [1500, 1500])

    def test_recovery_occurs_inside_one_invocation_and_one_metric(self):
        turn, adapter, metrics = self.run_turn(retries=4, max_calls=4)
        self.assertEqual((turn["status"], turn["total_model_calls"], adapter.invocations), ("completed", 2, 1))
        self.assertGreater(adapter.options["timeout_s"], 1499)
        self.assertLessEqual(adapter.options["timeout_s"], 1500)
        self.assertEqual([attempt["status"] for attempt in turn["node_runs"][1]["attempt_log"]], ["retried", "success"])
        self.assertEqual(len({metric["id"] for metric in metrics}), 1)
        self.assertTrue(all(metric["status"] == "running" for metric in metrics[:-1]))
        self.assertEqual((metrics[-2]["total_tokens"], metrics[-1]["status"], metrics[-1]["total_tokens"]),
                         (22, "completed", 22))

    def test_existing_lower_node_and_turn_call_caps_keep_failed_partial_usage(self):
        for retries, max_calls in ((0, 4), (4, 1)):
            with self.subTest(retries=retries, max_calls=max_calls):
                turn, adapter, metrics = self.run_turn(retries=retries, max_calls=max_calls)
                self.assertEqual((turn["status"], turn["total_model_calls"], adapter.invocations), ("failed", 1, 1))
                self.assertEqual((metrics[-1]["status"], metrics[-1]["total_tokens"]), ("failed", 15))
                self.assertEqual(turn["node_runs"][1]["usage"]["total_tokens"], 15)

    def test_codex_stall_diagnostics_and_deadline_keep_redacted_partial_usage(self):
        executable = "codex-sk-fixtureSecret123"
        for reason, idle_s in (("reconnect_stalled", 90), ("thinking_stalled", 900),
                               ("tool_stalled", 900), ("process_pipes_stalled", None), ("deadline", None)):
            with self.subTest(reason=reason):
                error = _CodexStalledError(executable, 1500, reason, idle_s=idle_s)
                error.usage = {"input_tokens": 23, "output_tokens": 5}
                adapter = SimpleNamespace(invoke=Mock(side_effect=error))
                turn, _, metrics = self.run_turn(retries=0, max_calls=4, adapter=adapter)

                node = turn["node_runs"][1]
                self.assertEqual((turn["status"], turn["total_model_calls"]), ("failed", 1))
                self.assertEqual(node["usage"], error.usage)
                self.assertEqual((metrics[-1]["status"], metrics[-1]["total_tokens"]), ("failed", 28))
                message = node["error_message"]
                self.assertEqual(turn["error_message"], message)
                self.assertEqual(node["attempt_log"][0]["error_message"], message)
                self.assertEqual(metrics[-1]["error_message"], message)
                if reason == "deadline":
                    self.assertEqual(message, "Model timed out after 1500 seconds.")
                else:
                    self.assertIn(reason, message)
                    self.assertIn("node timeout 1500s", message)
                    self.assertIn("[redacted]", message)
                    self.assertNotIn(executable, message)
                    if idle_s is not None:
                        self.assertIn(f"after {idle_s}s idle", message)
