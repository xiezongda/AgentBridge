"""Client liveness with an offline model and a private Workbench database."""

from contextlib import closing
import json
from pathlib import Path
from queue import Queue
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp_server import GlobalMCPServer
from workbench import task_control
from workbench.registry_sync import SharedRegistryBridge
from workbench.session_runtime import SessionRuntime
from workbench.storage import ConflictError, WorkbenchStore
from workbench.workflow_v3 import compile_intent_to_v3


class TaskClientTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.store = self.enterContext(closing(WorkbenchStore(root / "sessions.sqlite3")))
        self.registry = SharedRegistryBridge(root / "cards.json")
        self.registry.upsert_card({
            "id": "fixture", "name": "Fixture", "provider": "codex_cli",
            "model_id": "offline", "executable": "fixture-only",
        })
        self.flow = compile_intent_to_v3({
            "name": "Client lifetime", "goal": "Offline test",
            "steps": [{"id": name, "kind": "model", "card_id": "fixture"} for name in ("first", "second")],
        })
        self.calls = []

    def runtime(self, on_first):
        def model(node, *_):
            self.calls.append(node["id"])
            if node["id"] == "first":
                on_first()
            return "Offline response"

        return SessionRuntime(self.store, self.registry, model_runner=model)

    def test_mcp_controls_bypass_queue_and_eof_interrupts_paused_and_queued_work(self):
        entered, release = Event(), Event()
        incoming, outgoing = Queue(), Queue()

        def block_model():
            entered.set()
            if not release.wait(30):
                raise RuntimeError("Test did not release the first node")

        class Output:
            def write(self, line):
                outgoing.put(json.loads(line))

            def flush(self):
                pass

        def send(request_id, name, **args):
            incoming.put(json.dumps({
                "jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                "params": {"name": name, "arguments": args},
            }) + "\n")

        def receive(request_id, *, error=False):
            reply = outgoing.get(timeout=10)
            self.assertEqual(reply["id"], request_id, reply)
            result = reply["result"]
            self.assertEqual(result["isError"], error, result)
            return result["structuredContent"]

        runtime = self.runtime(block_model)
        server = GlobalMCPServer(runtime, self.registry)
        self.addCleanup(server.close)
        thread = Thread(target=server.serve_stdio, args=(iter(incoming.get, None), Output()), daemon=True)
        thread.start()
        try:
            incoming.put(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"clientInfo": {"name": "Codex fixture", "version": "1"}},
            }) + "\n")
            self.assertIn("serverInfo", outgoing.get(timeout=10)["result"])
            send(2, "run_flow", flow_ref=self.flow, input="first run")
            self.assertTrue(entered.wait(10))
            send(3, "run_flow", flow_ref=self.flow, input="queued run")

            # Neither workflow has returned, yet both controls must be usable on this connection.
            send(4, "list_tasks")
            task, = receive(4)["tasks"]
            self.assertEqual((task["mode"], task["state"]), ("safe", "running"))
            send(5, "control_task", action="pause", session_id=task["session_id"], revision=task["revision"])
            self.assertEqual(receive(5)["count"], 1)
            self.assertEqual(self.calls, ["first"])
            release.set()
            deadline = time.monotonic() + 10
            while task_control.directory(runtime)["tasks"][0]["state"] != "paused":
                if time.monotonic() >= deadline:
                    self.fail("The first workflow never paused")
                time.sleep(0.05)
        finally:
            incoming.put(None)  # EOF on the initialized stdio connection
            release.set()
            thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(receive(2)["status"], "interrupted")
        receive(3, error=True)
        saved, = runtime.list_sessions()
        self.assertEqual(saved["status"], "interrupted")
        self.assertEqual(self.calls, ["first"])

    def check_heartbeat(self, *, late):
        clients = task_control.WebClients()
        token = {"client_token": str(uuid4())}
        accepted = []
        # The request socket stays open. Advance only the task controller's clock.
        with patch.object(task_control, "time") as clock, patch.object(task_control, "select") as selector:
            selector.select.return_value = ([], [], [])
            clock.monotonic.return_value = 100.0

            def expire_during_first_node():
                clock.monotonic.return_value += clients.timeout
                if late:
                    # The first heartbeat after expiry races the next worker poll.
                    accepted.append(clients.event(token)["ok"])
                    accepted.append(clients.event(token)["ok"])

            runtime = self.runtime(expire_during_first_node)
            with clients.watch(token, object()):
                clock.monotonic.return_value += clients.timeout - 1
                self.assertTrue(clients.event(token)["ok"])
                clock.monotonic.return_value += 1
                result = runtime.start_session(self.flow, "test")

        self.assertEqual(accepted, [False, False] if late else [])
        self.assertEqual(result["status"], "interrupted")
        self.assertEqual(self.calls, ["first"])

    def test_emergency_stop_invalidates_queued_claim_but_accepts_new_work(self):
        runtime = self.runtime(lambda: None)
        queued = task_control.generation(self.store)
        self.assertEqual(task_control.command(self.store, {"action": "stop_all"}), {"count": 0})
        with task_control.admission(queued), self.assertRaises(ConflictError):
            runtime.start_session(self.flow, "queued")
        self.assertEqual(self.calls, [])
        self.assertEqual(runtime.list_sessions(), [])
        result = runtime.start_session(self.flow, "fresh")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.calls, ["first", "second"])

    def test_web_heartbeat_expiry_interrupts_even_with_open_socket(self):
        self.check_heartbeat(late=False)

    def test_late_web_heartbeat_cannot_revive_expired_task(self):
        self.check_heartbeat(late=True)


if __name__ == "__main__":
    unittest.main()
