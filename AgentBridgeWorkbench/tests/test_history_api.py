"""Exercise the Workbench history endpoints with a local server and synthetic data."""

from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.history_store import build
from workbench.server import create_server


CHAT = "11000000-0123-4567-89ab-000000000001"
CID = f"antigravity:{CHAT}"


class HistoryAPITests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.history = self.root / "data" / "antigravity_history" / "history.sqlite3"
        server = self.enterContext(create_server(
            self.root / "workbench.sqlite3", port=0, registry_path=self.root / "registry.json",
        ))
        self.port = server.server_port
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

    def build_fixture(self):
        source = self.root / ".gemini"
        folder = source / "antigravity" / "brain" / CHAT / ".system_generated" / "logs"
        folder.mkdir(parents=True)
        events = [
            ("USER_INPUT", "<USER_REQUEST>Probe 中文</USER_REQUEST>\n"
                           "<ADDITIONAL_METADATA>HIDDEN_METADATA</ADDITIONAL_METADATA>"),
            ("GENERIC", "HIDDEN_TOOL"),
            ("PLANNER_RESPONSE", "Probe first answer"),
            ("PLANNER_RESPONSE", "Probe second answer"),
        ]
        with (folder / "transcript_full.jsonl").open("w", encoding="utf-8") as stream:
            for i, (kind, content) in enumerate(events):
                row = {"type": kind, "status": "DONE", "step_index": i, "content": content,
                       "created_at": f"2026-12-01T00:00:{i:02d}Z",
                       "source": "USER_EXPLICIT" if kind == "USER_INPUT" else "MODEL"}
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
        config = self.root / "classification.json"
        config.write_text(json.dumps({"overrides": {CID: ["Example"]}}), encoding="utf-8")
        build(source, self.history, config=config)

    def request(self, endpoint, data=None, *, method="POST", status=200, **headers):
        headers = {"Origin": f"http://127.0.0.1:{self.port}", "Content-Type": "application/json",
                   "X-AgentBridge-History": "1", **headers}
        body = json.dumps(data if data is not None else {}).encode() if method == "POST" else None
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=10)) as client:
            client.request(method, f"/api/history/{endpoint}", body,
                           {name: value for name, value in headers.items() if value is not None})
            response = client.getresponse()
            text = response.read().decode()
            self.assertEqual(response.status, status, endpoint)
            self.assertIn("no-store", response.getheader("Cache-Control", "").lower())
            self.assertNotIn("HIDDEN_", text)
            if status != 200:
                self.assertNotIn("Probe", text)
                return
            self.assertEqual(response.headers.get_content_type(), "application/json")
            return json.loads(text)

    def test_summary_search_and_full_messages_share_the_local_snapshot(self):
        self.build_fixture()
        before = self.history.stat().st_mtime_ns
        summary = self.request("summary")
        self.assertTrue(summary["built_utc"])
        self.assertEqual(summary["counts"]["sessions"], 1)
        self.assertEqual(summary["counts"]["messages"], 3)
        self.assertEqual(summary["primary_projects"], {"Example": 1})
        self.assertEqual(summary["projects"], ["Example"])
        self.assertEqual(self.request("search")["total"], 1)
        hits = self.request("search", {"query": "probe", "role": "assistant", "host": "antigravity",
                                       "project": "Example", "offset": 1, "limit": 1})
        self.assertEqual(hits["total"], 2)
        [hit] = hits["rows"]
        self.assertEqual(hit["cid"], CID)
        self.assertEqual(hit["role"], "assistant")
        self.assertIn("Probe first answer", hit["snippet"])
        self.assertNotIn("body", hit)
        self.assertEqual(self.request("search", {"query": "中", "host": "antigravity-cli"})["total"], 0)
        self.assertEqual(self.request("search", {"query": "中", "role": "user"})["total"], 1)
        messages = self.request("messages", {"cid": hit["cid"]})["messages"]
        self.assertEqual([m["body"] for m in messages], ["Probe 中文", "Probe first answer", "Probe second answer"])
        self.assertEqual(messages[1]["mid"], hit["mid"])
        self.assertEqual(self.history.stat().st_mtime_ns, before)

    def test_missing_index_returns_not_found_without_creating_a_database(self):
        for path, data in [("summary", {}), ("search", {"query": "probe"}), ("messages", {"cid": CID})]:
            with self.subTest(path=path):
                self.request(path, data, status=404)
        self.assertFalse(self.history.exists())

    def test_history_requires_local_same_origin_requests_with_explicit_header(self):
        self.build_fixture()
        for path, data in [("summary", {}), ("search", {}), ("messages", {"cid": CID}),
                           ("center", {"action": "trash", "cid": CID}), ("memory-list", {})]:
            for headers in ({"Origin": "https://foreign.invalid"}, {"Sec-Fetch-Site": "cross-site"},
                            {"Host": "foreign.invalid", "Origin": "http://foreign.invalid"},
                            {"X-AgentBridge-History": None}, {"X-AgentBridge-History": "0"}):
                with self.subTest(path=path, headers=headers):
                    self.request(path, data, status=403, **headers)
        self.request("search", status=415, **{"Content-Type": "text/plain"})

    def test_only_json_post_routes_accept_queries(self):
        self.build_fixture()
        for method in ("GET", "HEAD"):
            self.request("summary", method=method, status=405)
        self.request("search?query=anything", status=400)
        self.request("unknown", status=404)
        self.request("messages", {"cid": CID[:-1] + "2"}, status=404)
        self.request("messages", {"cid": CID, "db": "unexpected.sqlite3"}, status=400)

    def test_management_scopes_are_distinct_from_normal_queries(self):
        self.build_fixture()
        page = self.request("center", {"action": "list", "query": "中文"})
        self.assertEqual(page["total"], 1)
        self.assertEqual(page["rows"][0]["line"], 1)
        self.assertEqual(self.request("center", {"action": "list", "query": "first answer",
                         "project": "Example", "host": "antigravity"})["rows"][0]["line"], 3)
        key = dict(cid=CID, revision=page["rows"][0]["revision"], snapshot=page["snapshot"])
        self.request("center", dict(key, action="archive", db="elsewhere"), status=400)
        self.request("center", dict(key, action="archive"))
        self.request("center", dict(key, action="trash"), status=400)
        self.request("messages", {"cid": CID}, status=404)
        self.assertEqual(self.request("search")["total"], 0)
        self.assertEqual(self.request("summary")["visibility"]["archived"], 1)
        self.assertEqual(self.request("center", {"action": "list", "state": "archived"})["total"], 1)
        self.request("memories", {"include_inactive": True}, status=400)
        self.request("memory-list", {"include_inactive": "true"}, status=400)
        self.request("center", {"action": "purge", "cid": CID}, status=400)

    def test_invalid_filters_and_page_bounds_return_bad_request(self):
        self.build_fixture()
        for invalid in ({"limit": 0}, {"limit": 201}, {"offset": -1}, {"offset": 2 ** 63},
                        {"host": "other"}, {"role": "system"}, {"query": []}, {"query": "x\0y"},
                        {"project": {}}, {"db": "unexpected.sqlite3"}):
            with self.subTest(invalid=invalid):
                self.request("search", invalid, status=400)

    def test_bad_index_is_not_replaced(self):
        self.history.parent.mkdir(parents=True, exist_ok=True)
        data = b"not an index"
        self.history.write_bytes(data)
        self.request("summary", status=503)
        self.assertEqual(self.history.read_bytes(), data)


if __name__ == "__main__":
    unittest.main()
