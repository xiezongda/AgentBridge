"""Offline task control through the HTTP API, including real detached workers."""

from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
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

from workbench.registry_sync import SharedRegistryBridge
from workbench.server import create_server
from workbench.worker import worker_liveness
from workbench.workflow_v3 import compile_intent_to_v3


TIMEOUT = 60  # Only for synchronization of the local test fixtures.
MODELS = ("first", "second")


def workflow(*, gate=False):
    steps = [{"kind": "model", "card_id": name} for name in MODELS]
    if gate:
        steps.insert(0, {"kind": "human_gate", "prompt": "Proceed?"})
    return compile_intent_to_v3({"name": "Task control", "goal": "Offline test", "steps": steps})


class TaskCenterTests(unittest.TestCase):
    def serve(self, server):
        thread = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return server.server_port

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}))
        self.entered, self.release, self.calls = Event(), Event(), []
        fixture = self

        class Model(BaseHTTPRequestHandler):
            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fixture.calls.append(request["model"])
                fixture.entered.set()
                fixture.release.wait(TIMEOUT)
                body = json.dumps({"choices": [{"message": {"content": "Offline response"}}]}).encode()
                try:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except ConnectionError:
                    pass  # A stop request may have already closed the connection.

            def log_message(self, *_):
                pass

        port = self.serve(ThreadingHTTPServer(("127.0.0.1", 0), Model))
        registry = SharedRegistryBridge(root / "cards.json")
        for name in MODELS:
            registry.upsert_card({
                "id": name, "name": name, "provider": "openai_compat", "model_id": name,
                "base_url": f"http://127.0.0.1:{port}/v1", "api_key": "offline-test-key",
            })
        self.port = self.serve(create_server(root / "tasks.sqlite3", port=0, registry_path=registry.path))

    def api(self, path, payload=None, *, expected=200):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=TIMEOUT)
        try:
            body = None if payload is None else json.dumps(payload)
            conn.request("GET" if body is None else "POST", "/api/" + path, body,
                         {"Content-Type": "application/json"})
            response = conn.getresponse()
            data = json.loads(response.read())
            self.assertEqual(response.status, expected, (path, data))
            return data
        finally:
            conn.close()

    def tasks(self):
        result = self.api("tasks")
        self.assertEqual(result["heartbeat_timeout_s"], 30)
        return {item["session_id"]: item for item in result["tasks"]}

    def control(self, task, action, *, expected=200):
        response = self.api("tasks/control", {
            "action": action, "session_id": task["session_id"], "revision": task["revision"],
        }, expected=expected)
        if expected == 200:
            self.assertEqual(response["count"], 1)

    def wait_worker(self, receipt):
        deadline = time.monotonic() + TIMEOUT
        while worker_liveness(receipt) is not False:
            if time.monotonic() >= deadline:
                self.fail("The detached test worker did not exit")
            time.sleep(0.05)

    def cleanup_worker(self, receipt):
        self.release.set()
        if worker_liveness(receipt) is not False:
            self.api("tasks/control", {"action": "stop_all"})
            self.wait_worker(receipt)

    def running(self, receipt):
        self.addCleanup(self.cleanup_worker, receipt)
        self.assertNotEqual(receipt["worker_pid"], os.getpid())
        self.assertTrue(self.entered.wait(TIMEOUT))
        task = self.tasks()[receipt["session_id"]]
        self.assertEqual((task["mode"], task["state"]), ("independent", "running"))
        self.assertTrue(task["can_pause"] and task["can_stop"])
        return task

    def pause_first(self):
        receipt = self.api("sessions", {
            "flow_ref": workflow(), "user_input": "test", "background": True,
        }, expected=201)
        task = self.running(receipt)
        sid = task["session_id"]
        self.control(task, "pause")
        self.assertEqual(self.tasks()[sid]["state"], "pausing")
        self.release.set()
        deadline = time.monotonic() + TIMEOUT
        while (task := self.tasks()[sid])["state"] != "paused":
            self.assertEqual(task["status"], "running", task)
            if time.monotonic() >= deadline:
                self.fail(f"Pause never reached the next node boundary: {task}")
            time.sleep(0.05)
        self.assertTrue(task["can_resume"] and task["can_stop"])
        self.assertEqual(self.calls, ["first"])
        return receipt, task

    def test_resume_runs_only_the_remaining_node(self):
        receipt, paused = self.pause_first()
        self.control(paused, "resume")
        self.wait_worker(receipt)
        self.assertEqual(self.tasks()[paused["session_id"]]["status"], "completed")
        self.assertEqual(self.calls, ["first", "second"])

    def test_stop_while_paused_does_not_launch_next_node(self):
        receipt, paused = self.pause_first()
        self.control(paused, "stop")
        self.wait_worker(receipt)
        self.assertIn(self.tasks()[paused["session_id"]]["status"], ("interrupted", "cancelled"))
        self.assertEqual(self.calls, ["first"])

    def test_stale_control_is_rejected_and_stop_all_preserves_pending_gate(self):
        payload = {"flow_ref": workflow(gate=True), "user_input": "test"}
        pending = self.api("sessions", payload, expected=201)
        previous = self.api("sessions", payload, expected=201)
        sid = previous["session_id"]
        receipt = self.api(f"sessions/{sid}/resume", {
            "background": True, "decision": "approve", "checkpoint_id": previous["checkpoint_id"],
            "expected_revision": previous["revision"],
        })
        task = self.running(receipt)
        self.assertGreater(task["revision"], previous["revision"])
        self.control(previous, "stop", expected=409)
        self.assertEqual(self.tasks()[sid]["state"], "running")
        self.assertEqual(self.api("tasks/control", {"action": "stop_all"})["count"], 1)
        self.release.set()
        self.wait_worker(receipt)
        self.assertIn(self.tasks()[sid]["status"], ("interrupted", "cancelled"))
        self.assertEqual(self.calls, ["first"])
        saved = self.api("sessions/" + pending["session_id"])
        self.assertEqual(saved["status"], "awaiting_human")
        self.assertEqual(saved["checkpoint_id"], pending["checkpoint_id"])

    def test_safe_client_disconnect_prevents_next_node(self):
        client = {"client_token": str(uuid4())}
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.api, "sessions", {
                "flow_ref": workflow(), "user_input": "test", **client,
            }, expected=201)
            try:
                self.assertTrue(self.entered.wait(TIMEOUT))
                task, = self.tasks().values()
                self.assertEqual((task["mode"], task["state"]), ("safe", "running"))
                self.api("tasks/heartbeat", client)
                self.api("tasks/disconnect", client)
            finally:
                self.release.set()
            future.result(timeout=TIMEOUT)
        self.assertIn(self.tasks()[task["session_id"]]["status"], ("interrupted", "failed", "cancelled"))
        self.assertEqual(self.calls, ["first"])


if __name__ == "__main__":
    unittest.main()
