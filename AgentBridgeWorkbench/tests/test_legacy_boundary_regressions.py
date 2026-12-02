"""Exercise shutdown and stale-run recovery through the legacy entry points."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from datetime import datetime, timedelta
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from workbench.executor import WorkflowExecutor
from workbench.registry_sync import SharedRegistryBridge
from workbench.server import create_server
from workbench.session_runtime import SessionRuntime
from workbench.storage import WorkbenchStore


class LegacyBoundaryTests(unittest.TestCase):
    def test_server_shutdown_stops_legacy_messages_before_the_next_model(self):
        entered, release, adapter_interrupted = Event(), Event(), Event()
        called_nodes = []

        def invoke(_card, _prompt, *, node_id, **_options):
            called_nodes.append(node_id)
            if node_id == "neon":
                entered.set()
                if not release.wait(10):
                    raise TimeoutError("The first model was never released.")
            return {"output_text": "Fixture response"}

        adapter = SimpleNamespace(invoke=invoke, interrupt_active_processes=adapter_interrupted.set)
        with TemporaryDirectory() as directory:
            registry = SharedRegistryBridge(Path(directory) / "registry.json")
            with create_server(Path(directory) / "workbench.sqlite3", port=0, registry=registry,
                               adapter_registry=adapter) as server, ThreadPoolExecutor(max_workers=1) as requests:
                workflow = server.store.get_template("draft_review")["workflow"]
                conversation_id = server.store.create_conversation("Shutdown fixture", workflow)["id"]

                def post_message():
                    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=10)
                    try:
                        connection.request(
                            "POST", f"/api/conversations/{conversation_id}/messages",
                            json.dumps({"message": "Review this draft"}), {"Content-Type": "application/json"},
                        )
                        response = connection.getresponse()
                        return response.status, json.loads(response.read())
                    finally:
                        connection.close()

                listener = Thread(target=server.serve_forever, daemon=True)
                listener.start()
                try:
                    pending = requests.submit(post_message)
                    self.assertTrue(entered.wait(5))
                    server.shutdown()
                    self.assertTrue(adapter_interrupted.is_set())
                finally:
                    release.set()
                    server.shutdown()
                    listener.join(timeout=5)

                self.assertEqual(pending.result(timeout=5), (409, {"error": "The workflow worker is shutting down."}))
                self.assertEqual(called_nodes, ["neon"])
                self.assertEqual(server.store.list_turns(conversation_id), [])

    def test_ownerless_legacy_metric_keeps_original_timeout_after_configuration_changes(self):
        entered, release = Event(), Event()

        def invoke(*_args, **_options):
            entered.set()
            if not release.wait(10):
                raise TimeoutError("The model was never released.")
            return {"output_text": "Fixture response"}

        with TemporaryDirectory() as directory, ExitStack() as resources:
            db_path = Path(directory) / "workbench.sqlite3"
            store = resources.enter_context(closing(WorkbenchStore(db_path)))
            workflow = store.get_template("direct_sol")["workflow"]
            workflow["schedule"]["turn_timeout_s"] = 7200
            model = next(node for node in workflow["nodes"] if node["type"] == "model")
            model["config"]["timeout_s_override"] = 7200
            conversation_id = store.create_conversation("Staleness fixture", workflow)["id"]
            store.record_node_metric({
                "id": "historical", "session_id": conversation_id, "flow_id": "direct_sol",
                "node_id": model["id"], "card_id": model["config"]["model_card_id"], "status": "running",
            })
            store.close()
            with closing(sqlite3.connect(db_path)) as connection:
                connection.execute("ALTER TABLE node_metrics DROP COLUMN recovery_timeout_s")

            store = resources.enter_context(closing(WorkbenchStore(db_path)))
            registry = SharedRegistryBridge(Path(directory) / "registry.json")
            runtime = SessionRuntime(store, registry)
            executor = WorkflowExecutor(store, SimpleNamespace(invoke=invoke))
            with ThreadPoolExecutor(max_workers=1) as workers, patch("workbench.executor.current_worker", return_value={}):
                pending = workers.submit(executor.run_turn, conversation_id, "Run before editing the timeout")
                try:
                    self.assertTrue(entered.wait(5))
                    running = {row["id"]: row for row in store.list_running_node_metrics(session_id=conversation_id)}
                    self.assertIsNone(running.pop("historical")["recovery_timeout_s"])
                    [captured] = running.values()
                    self.assertIsNone(captured["worker_pid"])
                    self.assertEqual(captured["recovery_timeout_s"], 7200)
                    started = datetime.fromisoformat(captured["updated_at"])

                    workflow["schedule"]["turn_timeout_s"] = 3600
                    model["config"]["timeout_s_override"] = 3600
                    store.update_conversation_workflow(conversation_id, workflow)

                    with patch("workbench.session_runtime.datetime", wraps=datetime) as clock:
                        for elapsed_seconds, active_ids in (
                            (3601, {"historical", captured["id"]}),
                            (3661, {captured["id"]}),
                            (7259, {captured["id"]}),
                            (7261, set()),
                        ):
                            with self.subTest(elapsed_seconds=elapsed_seconds):
                                clock.now.return_value = started + timedelta(seconds=elapsed_seconds)
                                usage = runtime.get_usage_metrics(session_id=conversation_id)
                                self.assertEqual({item["id"] for item in usage["active_runs"]}, active_ids)
                finally:
                    release.set()
                pending.result(timeout=5)

            self.assertEqual(
                {row["status"] for row in store.list_node_metrics(session_id=conversation_id)}, {"interrupted"},
            )


if __name__ == "__main__":
    unittest.main()
