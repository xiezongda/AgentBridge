"""Exercise Codex's loopback panel against temporary Workbench and review stores."""

from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp_server import GlobalMCPServer
from test_manuscript_preview import _create_paper_project
from workbench.registry_sync import SharedRegistryBridge
from workbench.session_runtime import SessionRuntime
from workbench.storage import WorkbenchStore


class CodexPanelTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.store = self.enterContext(closing(WorkbenchStore(self.root / "workbench.sqlite3")))
        registry = SharedRegistryBridge(self.root / "registry.json")
        self.server = GlobalMCPServer(SessionRuntime(self.store, registry), registry,
                                      redline_db_path=self.root / "workbench.sqlite3")
        self.addCleanup(self.server.close)

    def call(self, name, **arguments):
        reply = self.server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                            "params": {"name": name, "arguments": arguments}})
        self.assertIn("result", reply, reply)
        self.assertFalse(reply["result"]["isError"], reply)
        return reply["result"]["structuredContent"]

    def panel(self, name, **arguments):
        url = urlsplit(self.call(name, codex_panel=True, **arguments)["panel_url"])
        self.assertEqual((url.scheme, url.hostname, url.path, url.query), ("http", "127.0.0.1", "/", ""))
        self.assertTrue(url.port and url.fragment)
        return url

    def request(self, url, path, payload=None, *, status=200, **headers):
        body = None
        if payload is not None:
            body = json.dumps(payload).encode()
            headers = {"Origin": f"http://{url.netloc}", "Content-Type": "application/json",
                       "X-AgentBridge-Panel": url.fragment, **headers}
        with closing(HTTPConnection(url.hostname, url.port, timeout=10)) as client:
            client.request("GET" if body is None else "POST", path, body,
                           {k: v for k, v in headers.items() if v is not None})
            response = client.getresponse()
            data = response.read().decode()
            self.assertEqual(response.status, status, path)
            return json.loads(data) if body is not None and status == 200 else data

    def tool(self, url, tab, name, **arguments):
        result = self.request(url, f"/api/{tab}", {"name": name, "arguments": arguments})
        self.assertFalse(result["isError"], result)
        return result["structuredContent"]

    def test_codex_catalog_exposes_the_desktop_option(self):
        def rpc(method, **params):
            return self.server.handle_request({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})["result"]

        init = rpc("initialize", protocolVersion="2024-11-05", clientInfo={"name": "Codex Desktop"})
        self.assertIn("open_in_codex", init["instructions"])
        tools = {tool["name"]: tool for tool in rpc("tools/list")["tools"]}
        for name, title, key in (
            ("open_redline_review", "修订审阅", "session"),
            ("open_manuscript_preview", "定稿合并", "preview"),
        ):
            with self.subTest(name=name):
                tool = tools[name]
                self.assertEqual(tool["title"], title)
                self.assertEqual(tool["_meta"]["openai/ui"]["entrypoints"], [{"type": "thread"}])
                uri = tool["_meta"]["ui"]["resourceUri"]
                app, = rpc("resources/read", uri=uri)["contents"]
                self.assertIn(f"<title>{title}</title>", app["text"])
                self.assertEqual(tool["inputSchema"]["required"], [])
                # Opening from the native tab menu sends {} and needs no browser server.
                payload = self.call(name)
                self.assertIn(key, payload)
                self.assertNotIn("panel_url", payload)
                self.assertEqual(tool["inputSchema"]["properties"]["codex_panel"]["type"], "boolean")
                self.assertNotIn("panel_url", self.call(name, codex_panel=False))
        self.assertIsNone(self.server._panels)

    def test_opt_in_serves_both_apps_without_embedding_token(self):
        for name in ("open_redline_review", "open_manuscript_preview"):
            self.assertNotIn("panel_url", self.call(name))
        url = self.panel("open_redline_review")
        for path, marker in (("/", "<html"), ("/review", "app_read_redline_review"),
                             ("/manuscript", "app_read_manuscript_preview")):
            page = self.request(url, path)
            self.assertIn(marker, page)
            self.assertNotIn(url.fragment, page)
            if path == "/":
                self.assertIn("referrerPolicy: 'same-origin'", page)

    def test_review_drafts_stay_bound_to_their_own_launch(self):
        first = self.panel("open_redline_review", before="原文", after="修订甲")
        second = self.panel("open_redline_review", before="原文", after="修订乙")
        self.assertNotEqual(first.fragment, second.fragment)
        launcher = self.panel("open_redline_review")
        empty = self.tool(launcher, "review", "app_read_redline_review")
        self.assertIsNone(empty["session"])
        self.assertEqual(len(empty["sessions"]), 2)
        for url, expected in ((first, "修订甲"), (second, "修订乙")):
            init = self.request(url, "/api/init", {})
            self.assertEqual(init["tab"], "review")
            sid = init["review"]["session_id"]
            draft = self.tool(url, "review", "app_read_redline_review", session_id=sid)["session"]
            self.assertEqual(draft["final_text"], expected)
            saved = self.tool(url, "review", "app_save_redline_state", session_id=sid,
                              state={"feedback_draft": expected}, revision=draft["revision"])
            self.assertEqual(saved["revision"], draft["revision"] + 1)
            self.assertEqual(self.call("export_redline_feedback", session_id=sid)["feedback"], expected)

    def test_explicit_project_and_full_mode_do_not_leak_between_panels(self):
        project = _create_paper_project(self.root / "论文", self.root / "approvals", self.addCleanup)
        args = {"workdir": str(project), "mode": "full"}
        url = self.panel("open_manuscript_preview", **args)
        other = self.panel("open_redline_review")
        init = self.request(url, "/api/init", {})
        self.assertEqual(init["tab"], "manuscript")
        self.assertEqual(init["manuscript"], args)
        preview = self.tool(url, "manuscript", "app_read_manuscript_preview", **args)["preview"]
        self.assertIn("背景与动机", preview["full_markdown"])
        self.assertNotIn("背景与动机", preview["committed_markdown"])
        for name in ("app_read_manuscript_preview", "app_export_manuscript_preview"):
            self.request(other, "/api/manuscript", {"name": name, "arguments": args}, status=403)
        self.assertFalse((project / "exports").exists())
        self.store.create_thread(title="论文", workdir=str(project))
        found = self.tool(other, "manuscript", "app_read_manuscript_preview", mode="full")
        self.assertEqual(found["preview"]["workdir"], str(project))
        exported = self.tool(other, "manuscript", "app_export_manuscript_preview", **args)
        self.assertEqual(exported["relative_path"], "exports/full_merged.md")

    def test_rejects_foreign_requests_and_out_of_scope_tools(self):
        url = self.panel("open_redline_review")
        for headers in ({"X-AgentBridge-Panel": None}, {"X-AgentBridge-Panel": "wrong"},
                        {"Host": "foreign.invalid"}, {"Origin": "null"}, {"Origin": "https://foreign.invalid"}):
            with self.subTest(headers=headers):
                self.request(url, "/api/init", {}, status=403, **headers)
        self.request(url, "/api/init", {}, status=415, **{"Content-Type": "text/plain"})
        for tab, name in (("review", "list_models"), ("review", "app_read_manuscript_preview"),
                          ("manuscript", "app_read_redline_review"), ("manuscript", "resume_flow")):
            with self.subTest(tab=tab, name=name):
                self.request(url, f"/api/{tab}", {"name": name, "arguments": {}}, status=403)
