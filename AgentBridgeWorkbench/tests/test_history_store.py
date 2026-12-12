"""Exercise the history index with disposable synthetic Antigravity data only."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.history_store import History, build


APP = "antigravity"
CLI = "antigravity-cli"
CHAT = "11000000-0123-4567-89ab-000000000001"
OTHER = "11000000-0123-4567-89ab-000000000002"


def event(index, body, kind="PLANNER_RESPONSE", **fields):
    return {
        "created_at": f"2026-12-01T00:00:{index:02d}Z",
        "source": "USER_EXPLICIT" if kind == "USER_INPUT" else "MODEL",
        "status": "DONE",
        "step_index": index,
        "type": kind,
        "content": body,
        **fields,
    }


class HistoryStoreTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / ".gemini"
        self.db = Path(temp.name) / "history.sqlite3"

    def logs(self, events, *, host=APP, chat=CHAT, full=True):
        home = self.root / host
        folder = home / "brain" / chat / ".system_generated" / "logs"
        folder.mkdir(parents=True, exist_ok=True)
        name = "transcript_full.jsonl" if full else "transcript.jsonl"
        with (folder / name).open("w", encoding="utf-8") as stream:
            for record in events:
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")

    def summary(self, host, chat, workspace, title):
        path = self.root / host / "conversation_summaries.db"
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS conversation_summaries (conversation_id TEXT, "
                "title TEXT, workspace_uris TEXT, project_id TEXT, parent_conversation_id TEXT)"
            )
            uris = json.dumps([f"file:///D:/work/{workspace}"])
            connection.execute("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?)",
                               (chat, title, uris, "", ""))

    def test_index_rebuild_is_idempotent_and_preserves_sources(self):
        self.logs([event(0, "Where is the report?", "USER_INPUT"), event(1, "Report delivered")])
        self.summary(APP, CHAT, "Example", "Status")

        def snapshot():
            return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.root.rglob("*") if p.is_file()}

        before = snapshot()
        for _ in range(2):
            build(self.root, self.db)
            with closing(History(self.db)) as index:
                self.assertEqual(index.search()[0], 1)
                total, rows = index.search("report")
                self.assertEqual(total, 2)
                self.assertEqual(len(index.messages(rows[0]["cid"])), 2)
            self.assertEqual(snapshot(), before)

    def test_only_visible_dialogue_is_retained(self):
        self.logs([
            event(0, "<USER_REQUEST>Check this</USER_REQUEST>\n"
                     "<ADDITIONAL_METADATA>MASKEDMETA</ADDITIONAL_METADATA>", "USER_INPUT"),
            event(1, "MASKEDSYSTEM", "SYSTEM_MESSAGE", source="SYSTEM"),
            event(2, "MASKEDRESULT", "GENERIC"),
            event(3, "", thinking="MASKEDTHOUGHT",
                  tool_calls=[{"name": "sample", "arguments": "MASKEDARGS"}]),
            event(4, " \t\n"),
            event(5, "Visible reply", model="sample-model", thinking="MASKEDREASON",
                  tool_calls=[{"name": "sample", "arguments": "MASKEDARGUMENT"}]),
            event(6, "MASKEDFAIL", "ERROR_MESSAGE", source="SYSTEM", error="MASKEDERROR"),
        ])
        build(self.root, self.db)
        with closing(History(self.db)) as index:
            self.assertEqual(index.search("MASKED")[0], 0)
            count, rows = index.search()
            self.assertEqual(count, 1)
            messages = index.messages(rows[0]["cid"])
            self.assertEqual([(m["role"], m["body"], m["line"]) for m in messages],
                             [("user", "Check this", 1), ("assistant", "Visible reply", 6)])
            self.assertEqual(messages[1]["model"], "sample-model")
            self.assertNotIn("MASKED", json.dumps([messages, rows]))
        self.assertFalse(b"MASKED" in self.db.read_bytes(), "Hidden source text persisted in SQLite")

    def test_full_transcript_preferred_without_retrieval_truncation(self):
        long_answer = "Long answer " + "中间段" * 12000 + " finalmarker"
        self.logs([event(0, "Question", "USER_INPUT"),
                   event(1, "Shortonly", truncated_fields=["content"])], full=False)
        self.logs([event(0, "Question", "USER_INPUT"), event(1, long_answer)])
        build(self.root, self.db)
        with closing(History(self.db)) as index:
            self.assertEqual(index.search("Shortonly")[0], 0)
            total, rows = index.search("finalmarker")
            self.assertEqual(total, 1)
            messages = index.messages(rows[0]["cid"])
            self.assertEqual(len(messages), 2)
            self.assertEqual(messages[1]["body"], long_answer)
            self.assertFalse(messages[1]["clipped"])

    def test_short_only_marks_truncated_text(self):
        self.logs([event(0, "Text remains", "USER_INPUT", truncated_fields=["content"])], full=False)
        build(self.root, self.db)
        with closing(History(self.db)) as index:
            total, rows = index.search("remains")
            self.assertEqual(total, 1)
            [message] = index.messages(rows[0]["cid"])
            self.assertTrue(message["clipped"])

    def test_literal_search_handles_single_characters_and_operators(self):
        self.logs([event(0, '钇稳定氧化锆 100% A_B "phrase" Alpha', "USER_INPUT"),
                   event(1, "100X A1B beta")])
        build(self.root, self.db)
        with closing(History(self.db)) as index:
            for query in ("钇", "稳定氧", "ALpHa", "%", "_", '"', "100%", "A_B", '"phrase"'):
                with self.subTest(query=query):
                    total, matches = index.search(query)
                    self.assertEqual(total, 1)
                    self.assertEqual(matches[0]["role"], "user")
            for query in ("钇氧", "Alpha OR beta", "' OR 1=1 --"):
                with self.subTest(query=query):
                    self.assertEqual(index.search(query)[0], 0)

    def test_host_identity_and_workspace_project_filters(self):
        self.logs([event(0, "Shared term", "USER_INPUT"), event(1, "Shared reply")])
        self.logs([event(0, "Shared CLI", "USER_INPUT")], host=CLI)
        self.logs([event(0, "Unrelated", "USER_INPUT")], chat=OTHER)
        self.summary(APP, CHAT, "Example", "App discussion")
        self.summary(CLI, CHAT, "OtherProject", "CLI discussion")
        self.summary(APP, OTHER, "Example", "Another discussion")
        build(self.root, self.db)
        with closing(History(self.db)) as index:
            self.assertTrue({"Example", "OtherProject"}.issubset(index.projects()))
            total, rows = index.search()
            self.assertEqual(total, 3)
            self.assertEqual(len({row["cid"] for row in rows}), 3)
            self.assertEqual(index.search(project="Example")[0], 2)
            self.assertEqual(index.search("Shared", project="Example", host=CLI)[0], 0)
            self.assertEqual(index.search("Shared", host=APP, role="assistant")[0], 1)
            total, rows = index.search("Shared", role="user")
            self.assertEqual(total, 2)
            self.assertCountEqual([(r["host"], r["project"], r["title"]) for r in rows],
                                  [(APP, "Example", "App discussion"), (CLI, "OtherProject", "CLI discussion")])

    def test_manual_categories_override_workspace_mapping_and_both_are_searchable(self):
        self.logs([event(0, "Manual source", "USER_INPUT")])
        self.logs([event(0, "Folder source", "USER_INPUT")], chat=OTHER)
        self.summary(APP, CHAT, "Example", "Manual")
        self.summary(APP, OTHER, "Example", "Folder")
        config = self.db.with_name("projects.json")
        config.write_text(json.dumps({
            "folders": {"D:/work/Example": "合并项目"},
            "overrides": {f"{APP}:{CHAT}": ["手动分类", "第二分类"]},
        }, ensure_ascii=False), encoding="utf-8")
        build(self.root, self.db, config=config)
        with closing(History(self.db)) as index:
            self.assertTrue({"手动分类", "第二分类", "合并项目"}.issubset(index.projects()))
            self.assertEqual(index.search("source", project="合并项目")[0], 1)
            self.assertEqual(index.search("Manual", project="合并项目")[0], 0)
            for name in ("手动分类", "第二分类"):
                with self.subTest(name=name):
                    total, rows = index.search("source", project=name)
                    self.assertEqual(total, 1)
                    self.assertEqual(rows[0]["cid"], f"{APP}:{CHAT}")

    def test_malformed_input_aborts_rebuild_without_replacing_searchable_index(self):
        self.logs([event(0, "Previous version", "USER_INPUT")])
        build(self.root, self.db)
        self.logs([event(0, "New version", "USER_INPUT")])
        self.logs([event(0, "Another conversation", "USER_INPUT")], chat=OTHER)
        folder = self.root / APP / "brain" / OTHER / ".system_generated" / "logs"
        with (folder / "transcript_full.jsonl").open("ab") as stream:
            stream.write(b'{"type": "USER_INPUT", "content": "incomplete"\n')
        with self.assertRaises(ValueError):
            build(self.root, self.db)
        with closing(History(self.db)) as index:
            self.assertEqual(index.search("Previous version")[0], 1)
            self.assertEqual(index.search("New version")[0], 0)
            self.assertEqual(index.search()[0], 1)

    def test_message_order_and_stable_paging_with_duplicate_step_numbers(self):
        self.logs([event(0, "Probe 1", "USER_INPUT"), event(2, "Probe 2"),
                   event(1, "Probe 3", "USER_INPUT"), event(2, "Probe 4"), event(3, "Probe 5")])
        build(self.root, self.db)
        with closing(History(self.db)) as index:
            total, rows = index.search("probe")
            self.assertEqual(total, 5)
            messages = index.messages(rows[0]["cid"])
            self.assertEqual([r["body"] for r in messages], [f"Probe {i}" for i in range(1, 6)])
            self.assertEqual([r["line"] for r in messages], list(range(1, 6)))
            all_ids = [r["mid"] for r in rows]
            self.assertEqual(len(set(all_ids)), 5)
            self.assertCountEqual(all_ids, [m["mid"] for m in messages])
            paged = []
            for offset in (0, 2, 4, 6):
                total, page = index.search("probe", offset=offset, limit=2)
                self.assertEqual(total, 5)
                self.assertEqual(len(page), min(2, max(5 - offset, 0)))
                paged.extend(r["mid"] for r in page)
            self.assertEqual(all_ids, paged)


if __name__ == "__main__":
    unittest.main()
