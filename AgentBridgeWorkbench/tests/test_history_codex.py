"""Synthetic Codex rollouts. No account, native profile or model required."""

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.history_codex import extract, session_header


def event(kind, **payload):
    return {"type": "event_msg", "timestamp": "2026-12-12T14:15:16.321+08:00",
            "payload": {"type": kind, **payload}}


def item(kind, text, **fields):
    return event("item_completed", item={"type": kind, "content": [{"type": "Text", "text": text}], **fields})


class CodexFormatTests(unittest.TestCase):
    def test_headers_are_read_only_and_do_not_return_account_or_instruction_data(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "rollout-test.jsonl"

            def read(meta, include_exec=False):
                payload = {"id": "c1", "cwd": "D:/demo", "creator_user_id": "PRIVATE",
                           "base_instructions": "PRIVATE", **meta}
                header = json.dumps({"type": "session_meta", "payload": payload}) + "\n"
                path.write_bytes(header.encode())
                result = session_header(path, include_exec=include_exec)
                self.assertEqual(path.read_bytes(), header.encode())
                return result

            for source in ("cli", "vscode", "appServer"):
                self.assertEqual(read({"source": source}), {"id": "c1", "cwd": "D:/demo", "source": source})
            for meta in ({"source": {"subagent": {"thread_spawn": {}}}},
                         {"source": "vscode", "thread_source": "guardian_review"},
                         {"source": "cli", "thread_source": "automation"},
                         {"source": "exec", "thread_source": "subagent"},
                         {"source": "exec"}, {"source": "unknown"}):
                self.assertIsNone(read(meta, include_exec=True))
            direct = {"source": "exec", "thread_source": "user"}
            self.assertIsNone(read(direct))
            self.assertEqual(read(direct, include_exec=True)["source"], "exec")
            for header in (b'', b'{"type":', b'not json\n', b'{}\n',
                           b'{"type":"session_meta","payload":{"id":"x","source":"cli"}}'):
                path.write_bytes(header)
                with self.assertRaises(ValueError):
                    session_header(path)

    def test_current_format_only_indexes_visible_items_and_keeps_original_line_numbers(self):
        state = {}
        rows = [
            event("task_started", turn_attribution={"turn_trigger": "composer"}),
            {"type": "turn_context", "payload": {"model": "example-model", "instructions": "PRIVATE"}},
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "PRIVATE"}},
            event("item_completed", item={"type": "UserMessage", "id": "u1", "content": [
                {"type": "text", "text": "# Files mentioned by the user:\nPRIVATE\n## My request:\n用户问题"},
                {"type": "local_image", "path": "PRIVATE"}, {"type": "image", "url": "PRIVATE"},
            ]}),
            item("AgentMessage", "PRIVATE", phase="commentary"),
            item("Reasoning", "PRIVATE"), item("CommandExecution", "PRIVATE"),
            item("McpToolCall", "PRIVATE"),
            item("AgentMessage", "答复\n保留原文", phase="final_answer"),
            event("task_complete", last_agent_message="答复\n保留原文"),
        ]
        visible = [msg for line, row in enumerate(rows, 1) if (msg := extract(row, line, state))]
        self.assertEqual([(m["role"], m["line"], m["body"], m["media_count"]) for m in visible],
                         [("user", 4, "用户问题", 2), ("assistant", 9, "答复\n保留原文", 0)])
        self.assertEqual(visible[1]["model"], "example-model")
        self.assertEqual(visible[1]["created_at"], "2026-12-12T06:15:16.321000Z")
        self.assertNotIn("PRIVATE", str((state, visible)))
        self.assertNotIn("答复", str(state))
        self.assertNotIn("用户问题", str(state))

    def test_legacy_and_new_event_overlap_with_reloaded_state(self):
        state = {}
        text = "原文" * 30000
        self.assertEqual(extract(event("user_message", message="问题"), 2, state)["body"], "问题")
        self.assertIsNone(extract(item("UserMessage", "问题", id="u"), 3, state))
        self.assertIsNone(extract(event("agent_message", message="进度", phase="commentary"), 4, state))
        self.assertEqual(extract(event("agent_message", message=text), 5, state)["body"], text)
        state = json.loads(json.dumps(state))
        self.assertNotIn("原文", str(state))
        self.assertIsNone(extract(item("AgentMessage", text, phase="final_answer"), 6, state))
        self.assertIsNone(extract(event("task_complete", last_agent_message=text), 7, state))
        self.assertEqual(extract(event("user_message", message="问题"), 8, state)["body"], "问题")
        self.assertEqual(extract(event("task_complete", last_agent_message=text), 9, state)["body"], text)

    def test_injected_and_background_turns_are_excluded(self):
        state = {}
        for text in ("# AGENTS.md instructions for D:/demo\nPRIVATE", "<environment_context>PRIVATE",
                     "<skills_instructions>PRIVATE", "<subagent_notification>PRIVATE"):
            self.assertIsNone(extract(event("user_message", message=text), 1, state))
        extract(event("task_started", turn_attribution={"turn_trigger": "automation"}), 2, state)
        self.assertIsNone(extract(item("UserMessage", "PRIVATE"), 3, state))
        self.assertIsNone(extract(event("task_complete", last_agent_message="PRIVATE"), 4, state))
        extract(event("task_started", turn_attribution={"turn_trigger": "composer"}), 5, state)
        self.assertEqual(extract(item("UserMessage", "正常问题"), 6, state)["role"], "user")
        self.assertIsNone(extract(item("AgentMessage", "PRIVATE", phase="analysis"), 7, state))
        self.assertNotIn("PRIVATE", str(state))

    def test_invalid_body_and_timestamp_do_not_advance_answer_state(self):
        state = {}
        for record in (event("agent_message", message="invalid\0PRIVATE"),
                       {**event("agent_message", message="PRIVATE"), "timestamp": "invalid"}):
            with self.assertRaises(ValueError):
                extract(record, 3, state)
            self.assertFalse(state.get("answered"))
        self.assertEqual(extract(event("agent_message", message="ok"), 3, state)["body"], "ok")


if __name__ == "__main__":
    unittest.main()
