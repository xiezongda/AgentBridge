"""Offline checks for cross-client lookups and explicit history handoffs."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp_server import GlobalMCPServer
from scripts.history_store import build
from workbench.registry_sync import SharedRegistryBridge
from workbench.session_runtime import SessionRuntime
from workbench.storage import WorkbenchStore


TOOLS = {"search_history", "read_history", "continue_history"}
CHAT = "11000000-0123-4567-89ab-000000000001"
CID = f"antigravity:{CHAT}"
LONG_TEXT = "示例段落\n" * 310 + "Needle 原文结尾"


class HistoryMCPTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.workbench = self.root / "workbench.sqlite3"
        self.history = self.root / "data" / "antigravity_history" / "history.sqlite3"
        self.runner = Mock(side_effect=AssertionError("History access must never execute a model"))
        self.addCleanup(self.runner.assert_not_called)
        self.codex = self.client("Codex Desktop")

    def client(self, name):
        registry = SharedRegistryBridge(self.root / "registry.json")
        store = self.enterContext(closing(WorkbenchStore(self.workbench, registry=registry)))
        runtime = SessionRuntime(store, registry, model_runner=self.runner)
        server = self.enterContext(closing(GlobalMCPServer(runtime, registry, redline_db_path=self.workbench)))
        params = {"protocolVersion": "2024-11-05"}
        if name:
            params["clientInfo"] = {"name": name}
        self.rpc(server, "initialize", **params)
        return server

    def fixture(self, last="Latest answer"):
        root = self.root / ".gemini"
        folder = root / "antigravity" / "brain" / CHAT / ".system_generated" / "logs"
        folder.mkdir(exist_ok=True, parents=True)
        events = [
            ("USER_INPUT", "<USER_REQUEST>Needle question</USER_REQUEST>\n"
                           "<ADDITIONAL_METADATA>HIDDEN_META</ADDITIONAL_METADATA>"),
            ("GENERIC", "HIDDEN_TOOL"),
            ("PLANNER_RESPONSE", LONG_TEXT),
            ("USER_INPUT", "Needle follow-up"),
            ("PLANNER_RESPONSE", last),
        ]
        with (folder / "transcript_full.jsonl").open("w", encoding="utf-8") as stream:
            for i, (kind, content) in enumerate(events):
                row = {"type": kind, "status": "DONE", "step_index": i, "content": content,
                       "created_at": f"2026-12-01T00:00:{i:02d}Z",
                       "source": "USER_EXPLICIT" if kind == "USER_INPUT" else "MODEL"}
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
        config = self.root / "projects.json"
        config.write_text(json.dumps({"overrides": {CID: ["Example"]}}), encoding="utf-8")
        build(root, self.history, config=config)

    def rpc(self, server, method, **params):
        reply = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        self.assertNotIn("HIDDEN_", json.dumps(reply))
        return reply

    def call(self, server, name, **args):
        reply = self.rpc(server, "tools/call", name=name, arguments=args)
        self.assertIn("result", reply, reply)
        self.assertFalse(reply["result"]["isError"], reply)
        return reply["result"]["structuredContent"]

    def rejected(self, name, **args):
        reply = self.rpc(self.codex, "tools/call", name=name, arguments=args)
        if "error" in reply:
            self.assertEqual(reply["error"]["code"], -32602, reply)
        else:
            self.assertTrue(reply["result"]["isError"], reply)

    def test_legacy_and_modern_tool_lists(self):
        def names(server):
            return {tool["name"] for tool in self.rpc(server, "tools/list")["result"]["tools"]}

        legacy = names(self.client(None))
        self.assertEqual(len(legacy), 19)
        self.assertFalse(legacy & TOOLS)
        for server in (self.codex, self.client("Antigravity")):
            self.assertTrue(TOOLS <= names(server))

    def test_missing_history_does_not_create_or_fall_back_to_another_index(self):
        self.rejected("search_history")
        self.rejected("read_history", cid=CID)
        self.rejected("continue_history", cid=CID, action="create")
        self.assertFalse(self.history.exists())
        self.assertEqual(self.call(self.codex, "list_threads")["threads"], [])

    def test_literal_search_page_locates_the_original_line_across_clients(self):
        self.fixture()
        before = self.history.stat().st_mtime_ns
        params = dict(query="needle", project="Example", host="antigravity", role="user", limit=1)
        first = self.call(self.codex, "search_history", **params)
        second = self.call(self.codex, "search_history", **params, offset=1)
        self.assertEqual(first["total"], 2)
        self.assertEqual([p["rows"][0]["line"] for p in (first, second)], [4, 1])
        self.assertIn("Example", first["projects"])
        self.assertIsInstance(first["snapshot"], str)
        self.assertTrue(first["snapshot"])
        self.assertEqual(first["snapshot"], second["snapshot"])
        result = self.call(self.codex, "search_history", query="Needle", role="assistant")
        [row] = result["rows"]
        self.assertFalse({"mid", "source", "paths", "body"} & row.keys())
        self.assertEqual((row["cid"], row["line"]), (CID, 3))
        self.assertIn("Needle", row["snippet"])
        self.assertEqual(row["match_offset"], LONG_TEXT.index("Needle"))
        agy = self.client("Antigravity")
        hit = self.call(agy, "read_history", cid=row["cid"], line=row["line"], before=0, after=0,
                        char_offset=row["match_offset"], snapshot=result["snapshot"])
        self.assertEqual((hit["previous_line"], hit["next_line"]), (1, 4))
        self.assertEqual(hit["messages"][0]["body"], "Needle 原文结尾")
        self.assertEqual(hit["snapshot"], result["snapshot"])
        self.assertEqual(self.history.stat().st_mtime_ns, before)
        self.assertEqual(self.call(agy, "list_threads")["threads"], [])

    def test_original_text_slices_reconstruct_the_message_without_overlap(self):
        self.fixture()
        last = self.call(self.codex, "read_history", cid=CID)
        self.assertEqual((last["cid"], last["line"]), (CID, 5))
        self.assertEqual([m["line"] for m in last["messages"]], [3, 4, 5])
        offset = 0
        pieces = []
        while offset is not None:
            page = self.call(self.codex, "read_history", cid=CID, line=3, before=0, after=0,
                             char_offset=offset, max_chars=512)
            [msg] = page["messages"]
            self.assertEqual(msg["body_chars"], len(LONG_TEXT))
            self.assertEqual(msg["char_offset"], offset)
            self.assertGreater(len(msg["body"]), 0)
            self.assertLessEqual(len(msg["body"]), 512)
            pieces.append(msg["body"])
            if msg["next_char_offset"] is not None:
                self.assertEqual(msg["next_char_offset"], offset + len(msg["body"]))
            offset = msg["next_char_offset"]
        self.assertEqual("".join(pieces), LONG_TEXT)

    def test_invalid_bounds_hidden_lines_and_write_fields_are_rejected(self):
        self.fixture()
        for args in ({"limit": 0}, {"limit": 51}, {"offset": -1}, {"db": "another.sqlite3"}):
            with self.subTest(args=args):
                self.rejected("search_history", **args)
        for args in ({"before": 21}, {"after": -1}, {"line": 2}, {"char_offset": -1}):
            with self.subTest(args=args):
                self.rejected("read_history", cid=CID, **args)
        self.rejected("continue_history", cid=CID, action="approve")
        self.rejected("continue_history", cid=CID, action="create", workdir=str(self.root))
        self.assertEqual(self.call(self.codex, "list_threads")["threads"], [])

    def test_changed_snapshot_rejects_stale_read_and_create(self):
        self.fixture()
        # Give the first synthetic snapshot an older date even on a fast rebuild.
        with closing(sqlite3.connect(self.history)) as db, db:
            db.execute("UPDATE snapshot SET built_utc='2022-01-01T00:00:00+00:00'")
        old = self.call(self.codex, "search_history")["snapshot"]
        self.fixture("Replacement answer from a later build")
        current = self.call(self.codex, "search_history")["snapshot"]
        self.assertNotEqual(old, current)
        self.rejected("read_history", cid=CID, snapshot=old)
        self.rejected("continue_history", cid=CID, action="create", snapshot=old)
        self.assertEqual(self.call(self.codex, "list_threads")["threads"], [])
        fresh = self.call(self.codex, "read_history", cid=CID, snapshot=current)
        self.assertEqual(fresh["messages"][-1]["body"], "Replacement answer from a later build")

    def test_preview_and_explicit_handoff_are_distinct_and_reusable_across_clients(self):
        self.fixture()
        agy = self.client("Antigravity")
        preview = self.call(self.codex, "continue_history", cid=CID)
        ref = preview["reference"]
        self.assertEqual((ref["cid"], ref["line"]), (CID, 5))
        self.assertTrue(ref["excerpts"])
        self.assertEqual(self.call(agy, "list_threads")["threads"], [])
        args = dict(cid=CID, action="create", line=5, snapshot=ref["snapshot"])
        created = self.call(agy, "continue_history", **args)
        self.assertFalse(created["reused"])
        thread_id = created["thread_id"]
        thread = self.call(self.codex, "get_thread", thread_id=thread_id)["thread"]
        self.assertEqual(thread["history_reference"], ref)
        self.assertEqual(thread["entries"], [])
        self.assertFalse(thread.get("workdir"))
        self.assertFalse(thread.get("project_id"))
        reused = self.call(self.codex, "continue_history", **args)
        self.assertTrue(reused["reused"])
        self.assertEqual(reused["thread_id"], thread_id)
        another = self.call(self.codex, "continue_history", cid=CID, line=1, action="create")
        self.assertNotEqual(another["thread_id"], thread_id)
        self.assertEqual(len(self.call(agy, "list_threads")["threads"]), 2)
        self.assertEqual(agy.runtime.store.list_v3_sessions(), [])

    def test_clear_and_delete_release_the_reference_without_touching_the_source(self):
        self.fixture()
        args = dict(cid=CID, action="create")
        one = self.call(self.codex, "continue_history", **args)["thread_id"]
        self.call(self.codex, "manage_thread", action="clear", thread_id=one)
        cleared = self.call(self.codex, "get_thread", thread_id=one)["thread"]
        self.assertFalse(cleared.get("history_reference"))
        two = self.call(self.codex, "continue_history", **args)
        self.assertFalse(two["reused"])
        self.assertNotEqual(two["thread_id"], one)
        self.call(self.codex, "manage_thread", action="delete", thread_id=two["thread_id"])
        self.rejected("get_thread", thread_id=two["thread_id"])
        three = self.call(self.codex, "continue_history", **args)
        self.assertFalse(three["reused"])
        self.assertNotEqual(three["thread_id"], two["thread_id"])
        self.assertEqual(self.call(self.codex, "search_history", query="needle")["total"], 3)

    def test_selected_line_is_only_background_across_harnesses_and_future_turns(self):
        from test_shared_threads import CaptureAdapter, flow, model

        self.fixture()
        anchor = self.call(self.codex, "continue_history", cid=CID, line=3, action="create")
        self.assertEqual(anchor["reference"]["lines"], [3, 1])
        self.assertTrue(anchor["reference"]["abridged"])
        thread_id = anchor["thread_id"]
        self.assertNotIn("Needle", str(self.call(self.codex, "list_threads")))
        adapter = CaptureAdapter("current result")
        workflow = flow(model("node"))
        agy = self.client("Antigravity")
        runtime = SessionRuntime(agy.runtime.store, agy.registry, adapter_registry=adapter)

        def run(selected, label):
            runtime.start_session(workflow, label, thread_id=selected, harness="Antigravity")
            return json.loads(adapter.prompts[-1][1].split("\n\n", 1)[1])

        request = run(thread_id, "Current request")
        self.assertEqual(request["input"], "Current request")
        self.assertIn("background only", request["reference_scope"])
        history = str(request["thread_context"])
        self.assertIn("Needle question", history)
        self.assertIn("原文结尾", history)
        self.assertNotIn("follow-up", history)
        self.assertNotIn("Latest answer", history)
        self.assertNotIn("thread_context", run(None, "unbound"))
        for label in ("second", "third", "fourth"):
            later = run(thread_id, label)
        self.assertNotIn("Needle", str(later))
        self.assertIn("current result", str(later["thread_context"]))
        self.assertEqual(len(later["thread_context"]), 3)
        saved = self.call(self.codex, "get_thread", thread_id=thread_id)["thread"]
        self.assertEqual(len(saved["entries"]), 4)
        self.assertEqual(saved["history_reference"], anchor["reference"])

    def test_two_clients_creating_the_same_anchor_get_one_thread(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        self.fixture()
        clients = [self.codex, self.client("Antigravity")]
        gate = Barrier(2, timeout=30)

        def create(client):
            gate.wait()
            return self.call(client, "continue_history", cid=CID, line=3, action="create")

        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = list(pool.map(create, clients))
        self.assertEqual(a["thread_id"], b["thread_id"])
        self.assertNotEqual(a["reused"], b["reused"])
        self.assertEqual(len(self.call(self.codex, "list_threads")["threads"]), 1)

    def test_credentials_are_redacted_before_slicing_and_storing_an_excerpt(self):
        secret = "private-fixture-value-778899"
        self.codex.registry.upsert_card({
            "id": "test_fixture_history", "name": "Fixture", "provider": "openai_compat",
            "model_id": "test-model", "api_key": secret, "base_url": "http://127.0.0.1:9/v1",
            "default_effort": "high",
        })
        self.fixture("First " + secret + " token")
        answer = self.call(self.codex, "read_history", cid=CID, before=0, max_chars=21)
        self.assertNotIn("private-fixture", answer["messages"][0]["body"])
        result = self.call(self.codex, "continue_history", cid=CID, action="create")
        raw = self.codex.runtime.store.get_thread(result["thread_id"])
        self.assertNotIn(secret, str(raw))
        self.assertNotIn(secret, str(self.call(self.codex, "search_history", query="First")))


if __name__ == "__main__":
    unittest.main()
