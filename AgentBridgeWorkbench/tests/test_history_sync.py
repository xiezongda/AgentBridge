"""Exercise incremental sync with disposable logs. Never scan the user's home."""

from contextlib import closing
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.history_store import History, build
from scripts.history_sync import sync_once


CHAT = "11000000-0123-4567-89ab-000000000001"
SECOND = "11000000-0123-4567-89ab-000000000002"
CID = f"antigravity:{CHAT}"
SINCE = "2026-12-12T05:16:37+00:00"


def encode(record):
    return (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")


def agy(step, content, kind="PLANNER_RESPONSE"):
    return encode({
        "created_at": f"2026-12-12T05:16:{step:02d}Z", "step_index": step,
        "type": kind, "status": "DONE", "content": content,
        "source": "USER_EXPLICIT" if kind == "USER_INPUT" else "MODEL",
    })


def codex(second, text, *, assistant=False):
    item = {
        "id": f"message-{second}", "type": "AgentMessage" if assistant else "UserMessage",
        "content": [{"type": "Text" if assistant else "text", "text": text}],
    }
    if assistant:
        item["phase"] = "final_answer"
    return encode({"type": "event_msg", "timestamp": f"2026-12-12T05:16:{second:02d}.100Z",
                   "payload": {"type": "item_completed", "item": item}})


def append(path, data):
    with path.open("ab") as stream:
        stream.write(data)


class HistorySyncTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.gemini = root / ".gemini"
        self.codex = root / ".codex"
        (self.codex / "sessions").mkdir(parents=True)
        self.db = root / "data" / "antigravity_history" / "history.sqlite3"
        self.app = self.transcript("antigravity")
        self.cli = self.transcript("antigravity-cli")
        self.seed = agy(0, "初始提问", "USER_INPUT")
        self.app.write_bytes(self.seed)
        build(self.gemini, self.db)
        with closing(History(self.db)) as index:
            self.snapshot = index.summary()["built_utc"]
            self.original = index.messages(CID)[0]

    def transcript(self, host):
        folder = self.gemini / host / "brain" / CHAT / ".system_generated" / "logs"
        folder.mkdir(parents=True, exist_ok=True)
        return folder / "transcript_full.jsonl"

    def rollout(self, chat=CHAT, source="vscode", start=1):
        folder = self.codex / "sessions" / "2026" / "12" / "12"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"rollout-2026-12-12T13-16-{start:02d}-{chat}.jsonl"
        timestamp = f"2026-12-12T05:16:{start:02d}.000Z"
        path.write_bytes(encode({
            "type": "session_meta", "timestamp": timestamp,
            "payload": {"timestamp": timestamp, "id": chat, "source": source,
                        "thread_source": "user", "cwd": "D:\\Work\\Sample"},
        }))
        return path

    def sync(self, **options):
        return sync_once(self.db, gemini_root=self.gemini, codex_root=self.codex,
                         codex_since=SINCE, interval_s=30, **options)

    def test_first_sync_preserves_anchor_indexes_app_and_cli_and_is_idempotent(self):
        # The snapshot predates discovery of these records, not necessarily their timestamps.
        append(self.app, agy(1, "HIDDEN_TOOL", "GENERIC") + agy(2, "同步后的原文"))
        self.cli.write_bytes(agy(0, "同步后的提问", "USER_INPUT"))
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (self.app, self.cli)}
        run = self.sync()
        self.assertEqual((run["added_sessions"], run["added_messages"], run["issues"]), (1, 2, 0))
        with closing(History(self.db)) as index:
            summary = index.summary()
            self.assertEqual(summary["built_utc"], self.snapshot)
            self.assertEqual((summary["counts"]["sessions"], summary["counts"]["messages"]), (2, 3))
            status = summary["sync"]
            self.assertTrue(status["enabled"])
            self.assertTrue(status["updated_utc"])
            self.assertTrue(status["checked_utc"])
            self.assertEqual((status["state"], status["issues"], status["interval_s"]), ("active", 0, 30))
            self.assertEqual(index.messages(CID)[0], self.original)
            self.assertEqual(index.search("HIDDEN_TOOL")[0], 0)
            self.assertEqual(index.search("同步后")[0], 2)
            self.assertEqual(index.search("同步后", host="antigravity-cli")[1][0]["cid"],
                             f"antigravity-cli:{CHAT}")
            self.assertEqual(index.search("同步后", host="antigravity")[1][0]["line"], 3)
        repeat = self.sync()
        self.assertEqual((repeat["added_sessions"], repeat["added_messages"]), (0, 0))
        self.assertEqual(before, {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in before})
        with closing(History(self.db)) as index:
            self.assertEqual(index.summary()["sync"]["updated_utc"], status["updated_utc"])
            self.assertEqual(index.search("同步后")[0], 2)

    def test_partial_utf8_line_is_retried_without_skipping_or_duplicating_messages(self):
        self.sync()
        record = agy(1, "半行补齐验证")
        split = record.index("半".encode("utf-8")) + 1
        append(self.app, record[:split])
        self.sync()
        with closing(History(self.db)) as index:
            self.assertEqual(index.messages(CID), [self.original])
        append(self.app, record[split:] + agy(2, "补齐后续"))
        self.assertEqual(self.sync()["added_messages"], 2)
        self.assertEqual(self.sync()["added_messages"], 0)
        with closing(History(self.db)) as index:
            self.assertEqual([m["line"] for m in index.messages(CID)], [1, 2, 3])
            self.assertEqual(index.search("半行补齐验证")[0], 1)
            self.assertEqual(index.search("补齐后续")[0], 1)

    def test_corrupt_source_does_not_block_a_healthy_conversation_or_advance_past_bad_line(self):
        self.sync()
        append(self.app, b'{"type":"USER_INPUT","content":"PRIVATE_BROKEN"\n' + agy(2, "暂缓消息"))
        self.cli.write_bytes(agy(0, "另一会话继续同步", "USER_INPUT"))
        result = self.sync()
        self.assertGreater(result["issues"], 0)
        self.assertNotIn("PRIVATE_BROKEN", str(result))
        with closing(History(self.db)) as index:
            self.assertEqual(index.search("暂缓消息")[0], 0)
            self.assertEqual(index.search("继续同步")[0], 1)
            self.assertNotIn("PRIVATE_BROKEN", str(index.summary()))
        self.app.write_bytes(self.seed + agy(1, "修正完成") + agy(2, "暂缓消息"))
        self.sync()
        with closing(History(self.db)) as index:
            self.assertEqual(index.search("修正完成")[0], 1)
            self.assertEqual(index.search("暂缓消息")[0], 1)
            self.assertEqual(index.search("继续同步")[0], 1)

    def test_rewritten_or_missing_source_does_not_replace_archive_or_invalidate_its_position(self):
        self.sync()
        self.app.write_bytes(agy(0, "替换内容", "USER_INPUT"))
        self.sync()
        with closing(History(self.db)) as index:
            self.assertEqual(index.messages(CID), [self.original])
            self.assertEqual(index.search("替换内容")[0], 0)
        self.app.rename(self.app.with_name("moved.jsonl"))
        self.cli.write_bytes(agy(0, "可用来源", "USER_INPUT"))
        self.sync()
        with closing(History(self.db)) as index:
            self.assertEqual(index.summary()["built_utc"], self.snapshot)
            self.assertEqual(index.messages(CID), [self.original])
            self.assertEqual(index.search("初始提问")[0], 1)
            self.assertEqual(index.search("可用来源")[0], 1)

    def test_codex_uses_message_cutoff_in_existing_and_new_conversations_with_project_mapping(self):
        mapping = {"folders": {"D:/Work/Sample": "示例项目"}, "overrides": {
            f"codex:{SECOND}": ["指定归类", "另一个分类"]}}
        self.db.with_name("projects.json").write_bytes(encode(mapping))
        old = self.rollout()
        append(old, codex(5, "PREVIOUS_PRIVATE") + codex(10, "PREVIOUS_ANSWER", assistant=True))
        self.sync()
        with closing(History(self.db)) as index:
            self.assertEqual(index.search("PREVIOUS")[0], 0)
        append(old, codex(38, "已有对话继续") + codex(39, "答复甲", assistant=True))
        new = self.rollout(SECOND, source="cli", start=41)
        append(new, codex(42, "新建对话继续"))
        self.assertEqual(self.sync()["added_messages"], 3)
        self.assertEqual(self.sync()["added_messages"], 0)
        with closing(History(self.db)) as index:
            self.assertEqual(index.search("PREVIOUS")[0], 0)
            self.assertEqual(index.search("对话继续", host="codex")[0], 2)
            self.assertEqual(index.search("答复甲", project="示例项目", role="assistant")[0], 1)
            for project in ("指定归类", "另一个分类"):
                self.assertEqual(index.search("新建对话", project=project)[0], 1)
            rows = index.messages(f"codex:{CHAT}")
            self.assertEqual([(m["line"], m["role"]) for m in rows], [(4, "user"), (5, "assistant")])
            self.assertEqual(index.messages(CID), [self.original])

    def test_changing_codex_since_preserves_anchors_and_adds_only_eligible_lines(self):
        path = self.rollout()
        append(path, codex(5, "early") + codex(38, "original"))
        self.assertEqual(self.sync()["added_messages"], 1)

        def change(second):
            return sync_once(self.db, gemini_root=self.gemini, codex_root=self.codex,
                             codex_since=f"2026-12-12T05:16:{second:02d}Z")

        self.assertEqual(change(1)["added_messages"], 1)
        self.assertEqual(change(1)["added_messages"], 0)
        append(path, codex(40, "outside") + codex(55, "new"))
        result = change(50)
        self.assertEqual((result["issues"], result["added_messages"]), (0, 1))
        with closing(History(self.db)) as index:
            self.assertEqual([(m["line"], m["body"]) for m in index.messages("codex:" + CHAT)],
                             [(2, "early"), (3, "original"), (5, "new")])
        self.assertEqual(change(1)["added_messages"], 1)

    def test_codex_rewrite_and_growth_does_not_mix_different_versions(self):
        path = self.rollout()
        header = path.read_bytes()
        original = header + codex(38, "原始提问")
        rewritten = header + codex(38, "改写提问")
        # Keep the newline at the exact old cursor offset, on the same file.
        self.assertEqual(len(original), len(rewritten))
        path.write_bytes(original)
        self.assertEqual(self.sync()["added_messages"], 1)
        tail = codex(39, "等待核对的答复", assistant=True)
        path.write_bytes(rewritten + tail)
        result = self.sync()
        self.assertGreater(result["issues"], 0)
        self.assertEqual(result["added_messages"], 0)
        with closing(History(self.db)) as index:
            self.assertEqual(index.search("原始提问")[0], 1)
            self.assertEqual(index.search("改写提问")[0], 0)
            self.assertEqual(index.search("等待核对")[0], 0)
        path.write_bytes(original + tail)
        self.assertEqual(self.sync()["added_messages"], 1)
        with closing(History(self.db)) as index:
            self.assertEqual(index.search("等待核对")[0], 1)

    def test_non_string_model_is_isolated_and_retried_after_repair(self):
        broken = json.loads(agy(1, "修复后再收录"))
        broken["model"] = {"name": "UNKNOWN_MODEL_OBJECT"}
        append(self.app, encode(broken))
        self.cli.write_bytes(agy(0, "正常会话继续入库", "USER_INPUT"))
        result = self.sync()
        self.assertGreater(result["issues"], 0)
        self.assertNotIn("UNKNOWN_MODEL_OBJECT", str(result))
        with closing(History(self.db)) as index:
            self.assertEqual(index.messages(CID), [self.original])
            self.assertEqual(index.search("正常会话")[0], 1)
        self.app.write_bytes(self.seed + agy(1, "修复后再收录"))
        self.assertEqual(self.sync()["added_messages"], 1)
        with closing(History(self.db)) as index:
            self.assertEqual(index.search("修复后再收录")[0], 1)
            self.assertEqual(index.search("正常会话")[0], 1)

    def test_missing_project_map_preserves_manual_and_folder_assignments(self):
        mapping = self.db.with_name("projects.json")
        mapping.write_bytes(encode({"folders": {"D:/Work/Sample": "指定目录项目"},
                                    "overrides": {CID: ["手动项目甲", "手动项目乙"]}}))
        append(self.rollout(), codex(38, "目录映射消息"))
        self.sync()
        backup = mapping.rename(mapping.with_suffix(".bak"))
        self.sync()
        with closing(History(self.db)) as index:
            for project in ("手动项目甲", "手动项目乙"):
                self.assertEqual(index.search("初始提问", project=project)[0], 1)
            self.assertEqual(index.search("目录映射消息", project="指定目录项目")[0], 1)
        backup.rename(mapping)
        self.assertEqual(self.sync()["added_messages"], 0)

    def test_missing_codex_source_reports_issue_but_preserves_search_and_recovers(self):
        path = self.rollout()
        append(path, codex(38, "留存的历史记录"))
        self.assertEqual(self.sync()["issues"], 0)
        moved = path.rename(path.with_suffix(".bak"))
        append(self.app, agy(1, "另一会话新增消息"))
        result = self.sync()
        self.assertGreater(result["issues"], 0)
        with closing(History(self.db)) as index:
            self.assertEqual(index.search("留存的历史记录", host="codex")[0], 1)
            self.assertEqual(index.search("另一会话新增消息")[0], 1)
        moved.rename(path)
        append(path, codex(39, "找回日志后的答复", assistant=True))
        recovered = self.sync()
        self.assertEqual((recovered["issues"], recovered["added_messages"]), (0, 1))
        with closing(History(self.db)) as index:
            self.assertEqual(index.search("留存的历史记录", host="codex")[0], 1)
            self.assertEqual(index.search("找回日志后的答复")[0], 1)

    def test_codex_startup_catches_post_cutoff_messages_and_excludes_exec_by_default(self):
        desktop = self.rollout()
        append(desktop, codex(20, "IGNORED_HISTORY") + codex(48, "启用期间收到的消息"))
        worker = self.rollout(SECOND, source="exec", start=40)
        append(worker, codex(50, "IGNORED_BACKGROUND"))
        self.sync(include_exec=False)
        with closing(History(self.db)) as index:
            self.assertEqual(index.search("IGNORED")[0], 0)
            self.assertEqual(index.search("收到的消息", host="codex")[0], 1)
        append(desktop, codex(51, "新回复已生成", assistant=True))
        self.assertEqual(self.sync()["added_messages"], 1)
        with closing(History(self.db)) as index:
            self.assertEqual(index.search("新回复已生成", host="codex")[0], 1)
            self.assertEqual(index.search("IGNORED")[0], 0)


if __name__ == "__main__":
    unittest.main()
