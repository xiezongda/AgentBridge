"""Offline integration of workstation handover with real detached Python workers."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from workbench.background import dispatch
from workbench.registry_sync import SharedRegistryBridge
from workbench.server import create_server
from workbench.session_runtime import SessionRuntime
from workbench.storage import ConflictError, WorkbenchStore
from workbench.workflow_requests import submit
from workbench.worker import worker_liveness
from workbench.workflow_v3 import compile_intent_to_v3


SECRET = "local-only-secret-4567"
DEADLINE_S = 60  # Test coordination only, never applied to real workflows.
LAUNCHER = """
import json, sys
sys.path.insert(0, sys.argv[1])
from workbench.background import dispatch
from workbench.registry_sync import SharedRegistryBridge
from workbench.session_runtime import SessionRuntime
from workbench.storage import WorkbenchStore
store = WorkbenchStore(sys.argv[2])
runtime = SessionRuntime(store, SharedRegistryBridge(sys.argv[3]))
try:
    print(json.dumps(dispatch(runtime, 'start', json.load(sys.stdin))))
finally:
    runtime.interrupt_owned_sessions()
    store.close()
"""


def workflow(step):
    return compile_intent_to_v3({"name": "Handover", "goal": "test", "steps": [step]})


class BackgroundFlowTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}))
        self.db = root / "session.sqlite3"
        self.registry = SharedRegistryBridge(root / "cards.json")
        self.store = self.enterContext(closing(WorkbenchStore(self.db)))
        self.runtime = SessionRuntime(self.store, self.registry)
        self.gate = workflow({"kind": "human_gate", "prompt": "Continue?"})

    def settled(self, receipt):
        self.assertEqual(receipt["status"], "running")
        self.assertTrue(receipt["background"])
        self.assertNotEqual(receipt["worker_pid"], os.getpid())
        end = time.monotonic() + DEADLINE_S
        while worker_liveness(receipt) is not False:
            if time.monotonic() > end:
                self.fail("Test worker did not exit")
            time.sleep(0.04)
        result = self.runtime.get_session(receipt["session_id"])
        self.assertTrue(result["background"])
        return result

    def provider(self, *, fail_first=False):
        entered, release, calls = Event(), Event(), []

        class LocalProvider(BaseHTTPRequestHandler):
            def do_POST(self):
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append(data["model"])
                entered.set()
                release.wait(DEADLINE_S)
                failed = fail_first and len(calls) == 1
                body = json.dumps({"error": {"message": "fixture failure"}} if failed else
                                  {"choices": [{"message": {"content": "Finished offline"}}]}).encode()
                self.send_response(400 if failed else 200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), LocalProvider)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.addCleanup(release.set)
        self.registry.upsert_card({
            "id": "localmodel", "name": "Fixture", "provider": "openai_compat",
            "model_id": "offline", "base_url": f"http://127.0.0.1:{server.server_port}/v1",
            "api_key": SECRET,
        })
        self.registry.bind_role("planner", "localmodel")
        return workflow({"kind": "model", "role": "planner"}), entered, release, calls

    def test_model_finishes_after_initiating_process_has_closed(self):
        flow, entered, release, calls = self.provider()
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c", LAUNCHER, str(ROOT), str(self.db), str(self.registry.path)],
            input=json.dumps({"flow_ref": flow, "user_input": "离线测试 " + SECRET, "harness": "Antigravity"}),
            capture_output=True, text=True, timeout=DEADLINE_S, check=True,
        )
        self.assertNotIn(SECRET, result.stdout + result.stderr)
        receipt = json.loads(result.stdout)
        try:
            self.assertTrue(entered.wait(DEADLINE_S))
            status = self.runtime.get_session(receipt["session_id"])
            self.assertEqual((status["harness"], status["status"]), ("Antigravity", "running"))
            with self.assertRaises(ConflictError):
                dispatch(self.runtime, "continue", {"session_id": status["session_id"], "user_input": "again"})
        finally:
            release.set()
        done = self.settled(receipt)
        self.assertEqual((done["status"], calls), ("completed", ["offline"]))
        self.assertIn("Finished offline", str(done["output"]))

    def test_linked_worker_uses_pinned_result_and_exits_without_an_extra_model_call(self):
        flow, _, release, calls = self.provider()
        release.set()
        common = {"flow_ref": flow, "workdir": str(self.db.parent), "background": True}
        source = self.settled(submit(self.runtime, "start", {
            **common, "user_input": "initial", "harness": "First client",
        }))
        result = self.settled(submit(self.runtime, "start", {
            **common, "user_input": "follow up", "harness": "Another client", "reuse_from": source["reuse_ref"],
        }))
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["context_reuse"]["harness"], "First client")
        self.assertEqual(result["context_reuse"]["nodes"][0]["entries"], 2)
        self.assertEqual(calls, ["offline", "offline"])

    def test_default_http_runtime_accepts_background_submission(self):
        with create_server(self.db, port=0, registry_path=self.registry.path) as server:
            receipt = submit(server.runtime, "start", {
                "background": True, "flow_ref": self.gate, "user_input": "From browser",
            })
        gate = self.settled(receipt)
        self.assertEqual((gate["harness"], gate["status"]), ("Workbench", "awaiting_human"))

    def test_gate_requires_explicit_decision_and_only_one_claim_survives(self):
        gate = self.settled(dispatch(self.runtime, "start", {
            "flow_ref": self.gate, "user_input": "test", "harness": "Antigravity",
        }))
        self.assertEqual(gate["status"], "awaiting_human")
        sid = gate["session_id"]
        args = {"session_id": sid, "harness": "Codex", "decision": "approve",
                "checkpoint_id": gate["checkpoint_id"], "expected_revision": gate["revision"]}
        for omit in ("decision", "checkpoint_id"):
            with self.assertRaises(ValueError):
                dispatch(self.runtime, "resume", {k: v for k, v in args.items() if k != omit})
        with self.assertRaises(ConflictError):
            dispatch(self.runtime, "resume", {**args, "checkpoint_id": "stale"})

        def approve(_):
            try:
                return dispatch(self.runtime, "resume", args)
            except ConflictError:
                return None

        with ThreadPoolExecutor(max_workers=2) as workers:
            claims = list(workers.map(approve, range(2)))
        self.assertEqual(claims.count(None), 1)
        done = self.settled(next(x for x in claims if x))
        self.assertEqual((done["harness"], done["status"]), ("Codex", "completed"))
        self.assertEqual(len(done["gate_decisions"]), 1)
        another = {"session_id": sid, "user_input": "second", "expected_revision": done["revision"],
                   "harness": "Antigravity"}
        gate2 = self.settled(dispatch(self.runtime, "continue", another))
        self.assertEqual((gate2["turn"], gate2["harness"]), (2, "Antigravity"))
        with self.assertRaises(ConflictError):
            dispatch(self.runtime, "continue", another)
        self.assertNotEqual(gate2["checkpoint_id"], gate["checkpoint_id"])
        stopped = self.runtime.resume_session(sid, checkpoint_id=gate2["checkpoint_id"], decision="reject")
        self.assertFalse(stopped["background"])

    def test_retry_targets_failed_node_and_rejects_previous_revision(self):
        flow, _, release, calls = self.provider(fail_first=True)
        release.set()
        failed = self.settled(dispatch(self.runtime, "start", {"flow_ref": flow, "user_input": "demo"}))
        self.assertEqual((failed["status"], failed["can_retry"]), ("failed", True))
        args = {"session_id": failed["session_id"], "expected_revision": failed["revision"], "harness": "Codex"}
        done = self.settled(dispatch(self.runtime, "retry", args))
        self.assertEqual((done["status"], done["turn"], done["harness"]), ("completed", 1, "Codex"))
        with self.assertRaises(ConflictError):
            dispatch(self.runtime, "retry", args)
        self.assertEqual(calls, ["offline", "offline"])

    def test_lost_worker_is_marked_interrupted_without_replay(self):
        result = self.settled(dispatch(self.runtime, "start", {"flow_ref": self.gate, "user_input": "check"}))
        record = self.store.get_v3_session(result["session_id"])
        # The worker has already exited. Simulate a crash before checkpoint publication.
        record.update(status="running", checkpoint=None, checkpoint_id=None)
        self.store.update_v3_session(record, expected_revision=record["revision"])
        recovered = self.runtime.get_session(result["session_id"])
        self.assertEqual(recovered["status"], "interrupted")
        self.assertIsNone(recovered["checkpoint_id"])
        self.assertEqual(len(self.runtime.list_sessions()), 1)

    def test_invalid_launch_never_silently_uses_real_runner_or_exposes_credentials(self):
        args = {"flow_ref": self.gate, "user_input": "test"}
        with closing(WorkbenchStore(":memory:")) as store:
            with self.assertRaises(ValueError):
                dispatch(SessionRuntime(store, self.registry), "start", args)
        custom = SessionRuntime(self.store, self.registry, model_runner=lambda *_: "fixture")
        with self.assertRaises(ValueError):
            dispatch(custom, "start", args)
        self.registry.upsert_card({
            "id": "secret-card", "name": "Local", "provider": "openai_compat", "api_key": SECRET,
            "base_url": "http://127.0.0.1:9/v1", "model_id": "offline",
        })
        with self.assertRaises(KeyError) as ctx:
            dispatch(self.runtime, "start", {"flow_ref": "unknown-" + SECRET, "user_input": "test"})
        self.assertNotIn(SECRET, str(ctx.exception))
        self.assertEqual(self.runtime.list_sessions(), [])


if __name__ == "__main__":
    unittest.main()
