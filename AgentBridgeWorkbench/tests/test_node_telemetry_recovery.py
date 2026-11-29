"""Offline checks for node metrics and legacy executor recovery accounting."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from workbench.adapters import AdapterRegistry
from workbench.executor import _TurnExecution
from workbench.models import normalize_workflow
from workbench.storage import WorkbenchStore
from workbench.telemetry import summarize_metrics, summarize_trace_usage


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
        later = summarize_metrics(rows, now=start + timedelta(seconds=50))
        self.assertEqual(later["active_runs"], [])
        session = later["recent_sessions"][0]
        self.assertEqual((session["avg_latency_ms"], session["wall_clock_latency_ms"]), (12_500, 20_000))
        self.assertEqual((session["status"], session["calls"], session["failed"], session["skipped"]),
                         ("partial", 2, 0, 1))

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
        from workbench.registry_sync import SharedRegistryBridge
        from workbench.session_runtime import SessionRuntime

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

    def run_turn(self, *, retries, max_calls):
        workflow = normalize_workflow({
            "nodes": [
                {"id": "in", "type": "user_input"},
                {"id": "m", "type": "model", "config": {"model_card_id": "card", "timeout_s_override": 1500}},
                {"id": "out", "type": "final_output"},
            ],
            "edges": [{"source": "in", "target": "m"}, {"source": "m", "target": "out"}],
            "schedule": {"default_max_retries": retries, "max_calls_per_turn": max_calls},
        })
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
