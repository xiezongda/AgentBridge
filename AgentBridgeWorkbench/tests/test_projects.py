"""Project centre, history → Web → shared MCP handoff and non-executing run preview."""

from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import test_history_mcp as archive
from test_shared_threads import CaptureAdapter, flow, model
from workbench.project_handoff import outcomes
from workbench.registry_sync import SharedRegistryBridge
from workbench.server import create_server
from workbench.storage import ConflictError
from workbench.tool_plugins import ToolPluginRegistry


class ProjectTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch("workbench.workspace_guard._home", return_value=self.root / ".agentbridge"))
        self.folder = self.root / "first project"
        self.folder.mkdir()
        self.registry = SharedRegistryBridge(self.root / "registry.json")
        self.registry.load_or_seed()
        self.adapter = CaptureAdapter(output="complete")
        self.server = self.enterContext(create_server(self.root / "workbench.sqlite3", port=0, registry=self.registry,
                                                      adapter_registry=self.adapter))
        thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.store = self.server.store
        self.runtime = self.server.runtime
        self.store.create_template(dict(id="sample", name="sample", workflow=flow(model("model1"))))
        self.params = dict(id="Alpha", name="First", workdir=str(self.folder), goal="Check project",
                           next_step="Read results", flow_id="sample", history_project="Example")
        self.profile = self.http("", self.params)["project"]

    def http(self, endpoint, data=None, status=200, origin=None, history=False):
        port = self.server.server_port
        headers = {"Origin": origin or f"http://127.0.0.1:{port}", "Content-Type": "application/json"}
        if history:
            headers["X-AgentBridge-History"] = "1"
        path = "/api/history/continue" if history else "/api/projects" + endpoint
        with closing(HTTPConnection("127.0.0.1", port, timeout=60)) as c:
            c.request("GET" if data is None else "POST", path, None if data is None else json.dumps(data), headers)
            res = c.getresponse()
            value = json.load(res)
            self.assertEqual(res.status, status, value)
            self.assertEqual(res.getheader("Cache-Control"), "no-store")
            return value

    def test_registry_scoping_revision_default_and_atomic_binding(self):
        self.http("", origin="https://example.invalid", status=403)
        self.http("/Alpha/context", {}, 403, origin="https://example.invalid")
        self.assertEqual(self.profile["mode"], "read")
        self.assertEqual(self.http("")["projects"], [self.profile])
        self.http("", self.params, 409)
        self.http("", dict(self.params, id="Beta"), 409)
        self.http("", dict(self.params, id="Beta", workdir="relative"), 400)
        self.http("", dict(self.profile, workdir=str(self.root)), 409)
        self.http("", dict(self.profile, allowed_tools=["unknown"]), 400)
        self.http("", dict(self.profile, backups=["../outside"]), 400)
        self.http("", dict(self.profile, flow_id="absent"), 400)
        self.assertEqual(self.http("/Alpha")["project"], self.profile)
        changed = self.http("", dict(self.profile, flow_id="", next_step="updated"))["project"]
        self.assertEqual(changed["revision"], 2)
        self.assertIsNone(self.store.get_project_flow("Alpha"))
        self.http("", dict(self.profile, goal="stale"), 409)

    def test_preflight_and_run_share_resolution_and_threads(self):
        self.assertEqual(self.http("/Alpha")["sessions"], [])
        request = dict(project_id="Alpha", user_input="Request", model_overrides={"model1": {"effort":"high"}})
        preview = self.http("/preflight", dict(request, background=True))
        self.assertFalse(self.adapter.prompts)
        self.assertFalse(self.store.list_v3_sessions())
        self.assertEqual(preview["workdir"], str(self.folder))
        self.assertEqual(preview["models"][0]["effort"], "high")
        self.assertNotIn("api_key", json.dumps(preview))
        result = self.runtime.start_session(None, **request)
        self.assertEqual(result["status"], "completed")
        detail = self.http("/Alpha")
        self.assertEqual(detail["sessions"][0]["session_id"], result["session_id"])
        self.assertTrue(detail["results"])
        self.assertEqual(detail["sessions"][0]["active_bindings"]["model1"]["card_id"], preview["models"][0]["id"])
        another = self.http("/preflight", dict(session_id=result["session_id"], user_input="Next"))
        self.assertTrue(another["thread_context"])
        self.assertEqual(len(self.adapter.prompts), 1)
        self.http("/preflight", dict(request, workdir=str(self.root)), 409)
        self.http("/preflight", dict(flow_id="sample", workdir=str(self.folder)), 409)
        stranger = self.store.create_thread("stranger", project_id="Unrelated")["thread_id"]
        with self.assertRaises(ConflictError):
            self.runtime.start_session(None, **request, thread_id=stranger)
        self.assertEqual(len(self.adapter.prompts), 1)

    def test_project_tools_are_enforced_on_all_run_paths(self):
        self.http("", dict(self.profile, mode="write", allowed_tools=[]))
        request = dict(project_id="Alpha", user_input="u")
        with self.assertRaisesRegex(ValueError, "run_verifier"):
            self.runtime.start_session("research_project_flow", **request)
        failed = self.http("/preflight", dict(request, flow_id="research_project_flow"), 400)
        self.assertIn("run_verifier", failed["error"])
        self.assertFalse(self.adapter.prompts)

    def test_web_history_reference_packet_mcp_and_actual_prompt(self):
        self.history = self.root / "data" / "antigravity_history" / "history.sqlite3"
        archive.HistoryMCPTests.fixture(self)
        self.assertIn("Example", self.http("")["history_projects"])
        detail = self.http("/Alpha")
        row = detail["history"][0]
        anchor = {"cid": row["cid"], "line": row["line"], "snapshot": detail["snapshot"]}
        ref = self.http("", dict(anchor, action="preview"), history=True)["reference"]
        self.assertIn("Latest answer", str(ref["excerpts"]))
        self.http("", dict(anchor, action="create", snapshot="stale"), 400, history=True)
        thread = self.http("", dict(anchor, action="create"), history=True)
        self.assertIsNone(self.store.get_thread(thread["thread_id"])["project_id"])
        packet = dict(anchor, target="Codex", action="preview")
        path = "/Alpha/handoff"
        preview = self.http(path, packet)
        self.assertEqual(len(self.store.list_threads()), 1)
        self.assertIn("Latest answer", preview["summary"])
        self.assertNotIn("Latest answer", preview["instruction"])
        created = self.http(path, dict(packet, action="create", preview_id=preview["preview_id"]))
        self.assertFalse(self.adapter.prompts)
        tid = created["thread_id"]
        self.assertIn(tid, preview["instruction"])
        from mcp_server import GlobalMCPServer
        with closing(GlobalMCPServer(self.runtime, self.registry, redline_db_path=self.root / "workbench.sqlite3")) as client:
            client.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "clientInfo": {"name": "Codex"}, "protocolVersion": "2025-06-18"}})
            rpc = client.handle_request({"jsonrpc":"2.0", "id":2, "method":"tools/call",
                                         "params":{"name":"get_thread", "arguments":{"thread_id":tid}}})
            packet = rpc["result"]["structuredContent"]["thread"]["handoff"]
            self.assertEqual(packet["citations"][0]["cid"], row["cid"])
            self.assertIn("Latest answer", packet["summary"])
        self.runtime.start_session(None, "New user input", project_id="Alpha", thread_id=tid)
        self.assertIn("Latest answer", self.adapter.prompts[0][1])
        self.assertNotIn("HIDDEN_", self.adapter.prompts[0][1])
        self.store.clear_thread_entries(tid)
        self.assertFalse(self.http("/Alpha")["handoffs"])
        self.assertNotIn("handoff", self.store.get_thread(tid))

    def test_existing_gate_remains_pending_after_takeover(self):
        gated = flow(model("first"), {"kind":"human_gate", "id":"review", "prompt":"Check"}, model("last"))
        waiting = self.runtime.start_session(gated, "Check original", project_id="Alpha")
        path = "/Alpha/handoff"
        request = dict(action="preview", target="Workbench", session_id=waiting["session_id"])
        preview = self.http(path, request)
        self.assertEqual(preview["gate"], "review")
        self.assertEqual(self.http("/preflight", dict(session_id=waiting["session_id"]))["workdir"], str(self.folder))
        self.assertNotIn(waiting["checkpoint_id"], json.dumps(preview))
        self.http(path, dict(request, action="create", preview_id=preview["preview_id"]))
        self.assertEqual(self.runtime.get_session(waiting["session_id"])["checkpoint_id"], waiting["checkpoint_id"])
        self.assertEqual(len(self.adapter.prompts), 1)

    def test_files_rechecked_before_commit_and_no_implicit_launch(self):
        self.http("", dict(self.profile, backups=["result.txt"]))
        path = "/Alpha/handoff"
        request = dict(action="preview", target="Antigravity")
        with patch("workbench.project_handoff.clients", return_value={
                "agy_cli":{"command":"agy.exe","available":True},"codex_cli":{"command":"codex.exe","available":True}}), \
             patch("workbench.project_handoff.subprocess.Popen") as run:
            preview = self.http(path, request)
            self.assertFalse(preview["files"][0]["exists"])
            args = dict(request, action="launch", preview_id=preview["preview_id"])
            self.http(path, args, 400)
            (self.folder / "result.txt").write_text("changed")
            self.http(path, dict(args, confirm=True), 409)
            self.assertFalse(self.store.list_threads())
            run.assert_not_called()
            for target, flag in [("Antigravity", "--prompt-interactive"), ("Codex", "read-only")]:
                preview = self.http(path, dict(request, target=target))
                args = dict(args, confirm=True, target=target, preview_id=preview["preview_id"])
                launched = self.http(path, args)
                self.assertIn(flag, run.call_args.args[0])
                self.assertIn(launched["thread_id"], run.call_args.args[0][-1])
                self.assertFalse(run.call_args.kwargs["shell"])
                self.assertEqual(run.call_args.kwargs["cwd"], str(self.folder))
                self.http(path, args, 409)
            self.assertEqual(run.call_count, 2)

    def test_demo_receipt_and_independent_settings(self):
        calls = []
        from subprocess import CompletedProcess
        def runner(argv, **options):
            calls.append(argv)
            return CompletedProcess(argv, 0, "ok", "")
        tools = ToolPluginRegistry(self.store, self.registry, runner=runner)
        self.store.update_tool_settings({"zotero_mode":"live", "verification_mode":"demo"})
        receipt = tools.run("run_verifier", workdir=str(self.folder))
        self.assertTrue(receipt["offline_demo"])
        self.assertFalse(calls)
        self.store.update_tool_settings({"zotero_mode":"demo","verification_mode":"live"})
        real = tools.run("run_verifier", workdir=str(self.folder))
        self.assertTrue(real["executed"])
        self.assertTrue(calls)
        self.assertEqual(self.store.get_tool_settings()["zotero_mode"], "demo")
        with self.assertRaises(ValueError):
            self.store.update_tool_settings({"verification_mode":"bad"})
        for sample, expected in [(receipt, "demo_only"), (real, "passed")]:
            tests, _ = outcomes([dict(status="awaiting_human", session_id="s",
                                workflow_snapshot={"nodes":[{"id":"test","config":{"tool_name":"run_verifier"}}]},
                                checkpoint={"outputs":{"test":sample}})])
            self.assertEqual(tests[0]["status"], expected)

    def test_selected_context_is_identical_for_http_preflight_run_and_handoff(self):
        path = "/Alpha/context"
        chosen, other = "本轮只引用核对项", "本轮不发送的背景"
        note = self.http(path, dict(action="save", layer="knowledge", text=chosen, pinned=True))
        self.http(path, dict(action="save", layer="global", text=other))
        preview = self.http(path, dict(action="preview", user_input="Start"))
        selection = preview["selection"]
        self.assertEqual(selection["items"], [{"key": note["key"], "revision": note["revision"]}])
        request = dict(project_id="Alpha", user_input="Start", context_selection=selection)
        references = self.http("/preflight", request)["references"]
        self.assertEqual(len(references), 1)
        self.assertIn(chosen, references[0])
        self.assertNotIn(other, references[0])
        self.assertFalse(self.adapter.prompts)
        port = self.server.server_port
        headers = {"Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json"}
        with closing(HTTPConnection("127.0.0.1", port, timeout=60)) as client:
            client.request("POST", "/api/sessions", json.dumps(request), headers)
            response = client.getresponse()
            result = json.load(response)
            self.assertEqual(response.status, 201, result)
        self.assertEqual(result["memory_count"], 1)
        self.assertIn(references[0], self.adapter.prompts[0][1])
        self.assertNotIn(other, self.adapter.prompts[0][1])
        self.assertFalse(self.http("/preflight", dict(session_id=result["session_id"], user_input="Next"))["references"])
        handoff = dict(action="preview", target="Codex", context_selection=selection)
        packet = self.http("/Alpha/handoff", handoff)
        self.assertIn(references[0], packet["summary"])
        self.assertNotIn(other, packet["summary"])
        self.http(path, dict(action="retire", **selection["items"][0]))
        self.http("/preflight", request, 400)
        self.http("/Alpha/handoff", dict(handoff, action="create", preview_id=packet["preview_id"]), 400)
        self.assertEqual(len(self.adapter.prompts), 1)
