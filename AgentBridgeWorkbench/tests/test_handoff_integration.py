"""Exercise the actual history poller, localhost API, MCP, and offline session handoff."""

from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp_server import GlobalMCPServer
from scripts.history_watch import poll
from test_shared_threads import CaptureAdapter, flow, model
from workbench.registry_sync import SharedRegistryBridge
from workbench.server import create_server
from workbench.session_runtime import SessionRuntime
from workbench.worker import worker_liveness
from workbench.workflow_v3 import compile_intent_to_v3


class HandoffIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.data = self.root / "data" / "antigravity_history"
        self.data.mkdir(parents=True)
        target = self.root / "gemini" / "antigravity" / "brain" / "fixture" / ".system_generated" / "logs"
        target.mkdir(parents=True)
        self.source = target / "transcript_full.jsonl"
        self.append(0, "以后所有报告必须使用中文。")
        self.append(1, "下一步核对流程。")
        (self.root / "codex" / "sessions").mkdir(parents=True)
        self.options = dict(enabled=True, gemini_root=str(self.root/"gemini"), codex_root=str(self.root/"codex"),
                            codex_since="2026-11-01T00:00:00Z")
        (self.data / "projects.json").write_text(
            json.dumps({"overrides": {"antigravity:fixture": ["Testing"]}}), encoding="utf-8")
        self.config = self.data / "sync.json"
        self.assertEqual(poll(self.config, self.options)["memory"]["added_memories"], 2)
        self.registry = SharedRegistryBridge(self.root / "registry.json")
        self.registry.load_or_seed()
        self.server = self.enterContext(create_server(self.root / "workbench.sqlite3", port=0, registry=self.registry))
        thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.mcp = self.client(self.server.runtime)

    def append(self, i, line):
        with self.source.open("a", encoding="utf-8") as s:
            s.write(json.dumps({
                "step_index": i, "type": "USER_INPUT", "status": "DONE", "source": "USER_EXPLICIT",
                "created_at": f"2026-12-12T05:16:{i:02d}Z", "content": line,
            }) + "\n")

    def client(self, runtime):
        server = self.enterContext(closing(GlobalMCPServer(runtime, self.registry)))
        server.handle_request({"jsonrpc":"2.0", "id":1, "method":"initialize",
                               "params":{"protocolVersion":"2025-06-18","clientInfo":{"name":"Codex"}}})
        return server

    def call(self, name, *, client=None, error=False, **kwargs):
        rpc = (client or self.mcp).handle_request(
            {"jsonrpc":"2.0", "id":2, "method":"tools/call","params":{"name":name, "arguments":kwargs}})
        self.assertIn("result", rpc, rpc)
        self.assertEqual(rpc["result"]["isError"], error, rpc)
        return rpc["result"]["structuredContent"]

    def http(self, endpoint, data, expected=200, origin=None):
        port = self.server.server_port
        headers = {"Origin": origin or f"http://127.0.0.1:{port}", "Content-Type":"application/json",
                   "X-AgentBridge-History":"1"}
        with closing(HTTPConnection("127.0.0.1", port, timeout=60)) as c:
            c.request("POST", "/api/" + endpoint, body=json.dumps(data).encode(), headers=headers)
            res = c.getresponse()
            body = json.load(res)
            self.assertEqual(res.status, expected, body)
            return body

    def review(self, row, **kwargs):
        data = {key: row[key] for key in ("memory_id", "revision", "snapshot")}
        return self.http("history/review", dict(data, action="confirm", **kwargs))

    def test_pending_memory_is_opt_in_and_traceable_from_other_client(self):
        self.assertEqual(self.call("search_memories")["total"], 0)
        row = self.http("history/memories", {"status":"pending","kind":"requirement"})["rows"][0]
        fields = {k: row[k] for k in ("memory_id", "revision", "snapshot")}
        approve = dict(fields, action="confirm")
        self.http("history/review", approve, 403, origin="http://elsewhere.invalid")
        self.http("history/review", dict(approve, project="incorrect"), 400)
        self.review(row, text="按约定使用中文生成报告。")
        self.http("history/review", approve, 400)
        result = self.call("search_memories", project="Testing")
        [confirmed] = result["rows"]
        self.assertIn("按约定", confirmed["text"])
        self.assertEqual(result["counts"]["pending"], 1)
        anchor = {k: confirmed[k] for k in ("cid","line","snapshot")}
        record = self.call("read_history", before=0, after=0, **anchor)
        self.assertEqual(record["messages"][0]["body"], row["text"])
        self.assertEqual(self.call("list_sessions")["total"], 0)

    def test_memory_scope_is_one_explicit_turn_with_priority_and_confirmation(self):
        adapter = CaptureAdapter()
        agent = self.client(SessionRuntime(self.server.store, self.registry, adapter_registry=adapter))
        spec = dict(flow_ref=flow(model("writer")), user_input="中文报告", client=agent)
        self.call("run_flow", memory_project="Testing", error=True, **spec)
        self.assertFalse(adapter.prompts)
        for i in range(2, 9):
            self.append(i, f"下一步测试不同配置{i}。")
        self.assertEqual(poll(self.config, self.options)["memory"]["added_memories"], 7)
        for item in self.call("search_memories", status="pending")["rows"]:
            if item["line"] != 2:
                self.review(item)
        self.call("run_flow", memory_project="Other", error=True, **spec)
        self.call("run_flow", **spec)
        self.assertNotIn("Project memory", adapter.prompts[-1][1])
        first = self.call("run_flow", memory_project="Testing", **spec)
        self.assertEqual((first["memory_count"],first["memory_total"]), (1,8))
        self.assertEqual(first["memory_sources"][0]["line"], 1)
        request = json.loads(adapter.prompts[-1][1].split("\n\n",1)[1])
        self.assertEqual(request["input"], "中文报告")
        self.assertIn("background only", request["reference_scope"])
        self.assertIn("以后所有报告", request["continuation_context"][0])
        self.assertNotIn("下一步核对流程", str(request))
        self.assertNotIn("下一步测试不同配置", str(request))
        second = self.call("continue_session", client=agent, session_id=first["session_id"], user_input="More")
        self.assertNotIn("memory_project", second)
        self.assertNotIn("Project memory", adapter.prompts[-1][1])

    def test_sync_and_extraction_recover_independently(self):
        self.append(2,"下一步对比两次结果。")
        with patch("scripts.history_watch.extract_memories", side_effect=ValueError("private detail")):
            failed = poll(self.config, self.options)
        self.assertEqual(failed["state"],"error")
        self.assertNotIn("private detail", str(failed))
        self.assertEqual(self.call("search_history",query="对比两次")["total"],1)
        self.assertNotIn("memory",poll(self.config,dict(self.options,memory_enabled=False)))
        result = poll(self.config,self.options)
        self.assertEqual((result["added_messages"],result["memory"]["added_memories"]),(0,1))

    def wait_worker(self, receipt):
        self.assertTrue(receipt["background"])
        end = time.monotonic()+60
        while worker_liveness(receipt) is not False:
            if time.monotonic()>end:
                self.fail("temporary worker has not exited")
            time.sleep(.05)
        return self.call("get_session",session_id=receipt["session_id"])

    def test_mcp_to_browser_handoff_uses_same_gate_and_revision(self):
        gate = compile_intent_to_v3({"name":"Offline", "goal":"test", "steps":[
            {"kind":"human_gate","prompt":"Confirm fixture?"}]})
        first = self.call("run_flow",flow_ref=gate,user_input="test secret message",
                          harness="Antigravity",background=True)
        ready = self.wait_worker(first)
        sessions = self.call("list_sessions",harness="antigravity",background=True,status="awaiting_human")
        self.assertNotIn("test secret message", str(sessions))
        [row] = sessions["sessions"]
        self.assertEqual(row["revision"],ready["revision"])
        sid = row["session_id"]
        params = dict(checkpoint_id=ready["checkpoint_id"],decision="approve",
                      expected_revision=row["revision"],background=True,harness="Workbench")
        self.http(f"sessions/{sid}/resume",dict(params,checkpoint_id="not-current"),409)
        receipt = self.http(f"sessions/{sid}/resume",params)
        done = self.wait_worker(receipt)
        self.assertEqual((done["session_id"],done["harness"],done["status"]),(sid,"Workbench","completed"))
        self.call("resume_flow", session_id=sid,error=True,**params)
        self.assertEqual(self.call("list_sessions")["total"],1)
