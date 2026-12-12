"""Exercise real process ownership and a loopback proxy without public network traffic."""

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

from workbench import task_control
from workbench.adapters import AdapterRegistry
from workbench.network_recovery import save_settings
from workbench.proxy_route import Route, RouteUnavailable
from workbench.registry_sync import SharedRegistryBridge
from workbench.session_runtime import SessionRuntime
from workbench.storage import WorkbenchStore
from workbench.worker import process_identity
from workbench.workflow_v3 import compile_intent_to_v3


class ManagedProcessTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = self.enterContext(closing(WorkbenchStore(self.root / "sessions.sqlite3")))
        self.registry = SharedRegistryBridge(self.root / "cards.json")
        save_settings(self.store, dict(enabled=True, wait_s=120))
        self.route = Route("http://127.0.0.1:7890", "rule", "fixture", False)

    def test_disconnect_wins_over_network_grace_and_never_relaunches(self):
        self.registry.upsert_card(dict(id="local", name="test", model_id="offline", provider="codex_cli",
                                       executable=sys.executable))
        flow = compile_intent_to_v3({"name": "interrupt", "goal": "test",
                                     "steps": [{"kind": "model", "card_id": "local"}]})
        # Python opens the local script named 'exec' instead of invoking any model program.
        (self.root / "exec").write_text(
            "import os,sys,time\n"
            "sys.stdin.read()\n"
            "with open('calls.txt','a') as f: print(os.getpid(),file=f)\n"
            "print('Reconnecting... 1/5 (stream disconnected)',file=sys.stderr,flush=True)\n"
            "time.sleep(15)\n", encoding="utf-8")
        runtime = SessionRuntime(self.store, self.registry)
        lost = Event()

        def run():
            with task_control.client_watch(lost.is_set):
                return runtime.start_session(flow, "fixture", workdir=str(self.root))

        with (patch("workbench.proxy_route.snapshot", return_value=self.route),
              patch("workbench.network_recovery.probe", side_effect=AssertionError("Unexpected probe")),
              ThreadPoolExecutor(max_workers=1) as executor):
            result = executor.submit(run)
            try:
                end = time.monotonic() + 10
                while not any(row["state"] == "network_wait" for row in task_control.directory(runtime)["tasks"]):
                    if result.done():
                        self.fail(str(result.result().get("error_message")))
                    if time.monotonic() >= end:
                        self.fail("No reconnect event received")
                    time.sleep(0.04)
            finally:
                lost.set()
            session = result.result(timeout=8)
        self.assertEqual(session["status"], "interrupted")
        self.assertTrue(session["can_retry"])
        pid, = (self.root / "calls.txt").read_text().splitlines()
        self.assertFalse(process_identity(int(pid))[0])
        self.assertFalse(runtime.adapter_registry._active_cli_processes)
        self.assertFalse(task_control.directory(runtime)["tasks"][0]["can_stop"])

    def test_protected_http_does_not_bypass_local_proxy(self):
        paths = []

        class LocalProxy(BaseHTTPRequestHandler):
            def do_POST(self):
                paths.append(self.path)
                self.rfile.read(int(self.headers["Content-Length"]))
                body = json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        registry = AdapterRegistry(store=self.store)
        card = dict(provider="openai_compat", model_id="fixture", base_url="http://fixture.invalid/v1")
        opts = dict(effort="high", timeout_s=10, sandbox_mode="read-only")
        with ThreadingHTTPServer(("127.0.0.1", 0), LocalProxy) as proxy:
            thread = Thread(target=proxy.serve_forever, args=(0.05,), daemon=True)
            thread.start()
            try:
                route = Route(f"http://127.0.0.1:{proxy.server_port}", "rule", "fake", False)
                with (patch("workbench.proxy_route.snapshot", return_value=route) as snapshot,
                      patch.dict(os.environ, {"NO_PROXY": "*", "no_proxy": "*"})):
                    self.assertEqual(registry.invoke(card, "offline", **opts)["output_text"], "ok")
                    snapshot.side_effect = RouteUnavailable("off")
                    with self.assertRaisesRegex(RuntimeError, "off"):
                        registry.invoke(card, "offline", **opts)
            finally:
                proxy.shutdown()
                thread.join()
        self.assertEqual(paths, ["http://fixture.invalid/v1/chat/completions"])

    @unittest.skipUnless(sys.platform == "win32", "Windows job ownership")
    def test_lost_worker_handle_does_not_orphan_managed_child(self):
        owner = """
import os,sys,subprocess
sys.path.insert(0,sys.argv[1])
from workbench import adapters,task_control
record=dict(session_id="fixture",revision=1,metadata={})
with task_control.running_task(None,record):
    p=adapters._start_process([sys.executable,'-I','-B','-c','import time; time.sleep(15)'],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(p.pid,flush=True)
    os._exit(0)
"""
        child = subprocess.run([sys.executable, "-I", "-B", "-c", owner, str(ROOT)],
                               capture_output=True, text=True, timeout=12, check=True)
        pid = int(child.stdout.strip())
        deadline = time.monotonic() + 5
        while process_identity(pid)[0] is not False and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertIs(process_identity(pid)[0], False)


if __name__ == "__main__":
    unittest.main()
