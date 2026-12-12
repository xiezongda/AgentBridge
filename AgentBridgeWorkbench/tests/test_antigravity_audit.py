"""Regression cases for phase-one Antigravity log checks using only synthetic inputs."""

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.audit_antigravity_transcripts import audit


CHAT = "11000000-0123-4567-89ab-000000000001"
APP = "antigravity"
CLI = "antigravity-cli"


def event(index, kind="PLANNER_RESPONSE", **fields):
    return {
        "type": kind,
        "source": "USER_EXPLICIT" if kind == "USER_INPUT" else "MODEL",
        "status": "DONE",
        "created_at": f"2026-12-01T00:00:{index:02d}Z",
        "step_index": index,
        **fields,
    }


class AntigravityAuditTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / ".gemini"

    def logs(self, short, full=None, *, host=APP, database=True):
        home = self.root / host
        if database:
            (home / "conversations").mkdir(parents=True)
            (home / "conversations" / f"{CHAT}.db").touch()
        folder = home / "brain" / CHAT / ".system_generated" / "logs"
        folder.mkdir(parents=True)
        for suffix, lines in [("", short), ("_full", full)]:
            if lines is not None:
                with (folder / f"transcript{suffix}.jsonl").open("wb") as stream:
                    for line in lines:
                        stream.write((line if isinstance(line, bytes) else json.dumps(line).encode()) + b"\n")

    def scan(self, **expected):
        report = audit(self.root)
        self.assertNotIn("PRIVATE_", json.dumps(report, ensure_ascii=False))
        [record] = report["files"]
        for name, value in expected.items():
            self.assertEqual(record["counts"].get(name, 0), value, name)
        return record

    def test_short_text_clips_are_not_full_log_clips(self):
        full = [event(0, "USER_INPUT", content="PRIVATE_question"), event(1, content="PRIVATE_answer")]
        short = [dict(item, content="PRIVATE_...", truncated_fields=["content"]) for item in full]
        self.logs(short, full)
        self.scan(rows=2, users=1, answered=1, unanswered=0, short_user_clips=1,
                  short_model_clips=1, full_clips=0, pair_mismatches=0)

    def test_byte_markers_require_exact_edges_and_multibyte_length(self):
        short = [event(0, "USER_INPUT", content="abc\n<truncated 4 bytes>\nxyz", truncated_fields=["content"]),
                 event(1, content="start\n<truncated 1 bytes>\nend", truncated_fields=["content"])]
        full = [event(0, "USER_INPUT", content="abc\n中xyz"), event(1, content="start中end")]
        self.logs(short, full)
        data = self.scan(confirmed_dialogue=1, confirmed_clips=1, short_content_clips=2)
        self.assertIn({"code": "unconfirmed_clip", "line": 2}, data["issues"])

    def test_short_only_is_audited_even_without_database(self):
        self.logs([event(0, "USER_INPUT", content="PRIVATE_q"), event(1, content="PRIVATE_a")],
                  database=False)
        self.assertTrue(self.scan(rows=2, users=1, answered=1)["issues"])

    def test_detects_missing_full_log_even_with_database(self):
        self.logs([event(0, "USER_INPUT", content="PRIVATE_q"), event(1, content="PRIVATE_a")])
        self.assertTrue(self.scan(rows=2, users=1, answered=1)["issues"])

    def test_pair_identity_mismatch(self):
        short = [event(0, "USER_INPUT", content="PRIVATE_q"), event(1, content="PRIVATE_a")]
        full = [short[0], event(2, content="PRIVATE_a")]
        self.logs(short, full)
        self.assertTrue(self.scan(rows=2, pair_mismatches=1)["issues"])

    def test_counts_missing_indices_after_reordering_and_does_not_drop_repeats(self):
        rows = [event(i, content="PRIVATE_message") for i in (0, 2, 1, 2, 4)]
        self.logs(rows, rows)
        self.assertTrue(self.scan(rows=5, missing_steps=1, backwards=1, duplicate_steps=1)["issues"])

    def test_malformed_full_log_does_not_hide_valid_lines_or_leak_values(self):
        rows = [
            event(0, "USER_INPUT", content="PRIVATE_prompt"),
            b'{"content": "PRIVATE_broken"',
            {"content": "PRIVATE_invalid_event"},
            event(1, content="PRIVATE_clipped", truncated_fields=["content"], thinking="PRIVATE_notes"),
            event(2, "ERROR_MESSAGE", source="SYSTEM", error="PRIVATE_failure"),
        ]
        self.logs([rows[0], rows[3], rows[4]], rows)
        self.assertTrue(self.scan(rows=5, invalid_lines=2, full_clips=1, users=1)["issues"])

    def test_tool_activity_is_not_an_answer_and_last_user_can_be_unanswered(self):
        rows = [
            event(0, "USER_INPUT", content="PRIVATE_q1"),
            event(1, tool_calls=[{"name": "sample", "arguments": "PRIVATE_args"}]),
            event(2, "GENERIC", content="PRIVATE_result"),
            event(3, "USER_INPUT", content="PRIVATE_q2"),
            event(4, content="PRIVATE_reply"),
            event(5, "USER_INPUT", content="PRIVATE_q3"),
        ]
        self.logs(rows, rows)
        self.assertTrue(self.scan(users=3, answered=1, unanswered=2)["issues"])

    def test_media_checks_stay_inside_the_conversation(self):
        directory = self.root / APP / "brain" / CHAT
        paths = [directory / "present.png", directory / "missing.png", self.root / "other.png"]
        media = [{"mime_type": "image/png", "uri": path.as_uri()} for path in paths]
        rows = [event(0, "USER_INPUT", content="PRIVATE_image", media=media), event(1, content="PRIVATE_a")]
        self.logs(rows, rows)
        paths[0].touch()
        self.assertTrue(self.scan(missing_media=1, skipped_media=1)["issues"])

    def test_same_id_in_distinct_hosts_stays_separate_and_sources_unchanged(self):
        rows = [event(0, "USER_INPUT", content="PRIVATE_q"), event(1, content="PRIVATE_a")]
        self.logs(rows, rows)
        self.logs(rows[:1], rows[:1], host=CLI)

        def snapshot():
            return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.root.rglob("*") if p.is_file()}

        before = snapshot()
        results = audit(self.root)["files"]
        self.assertEqual(snapshot(), before)
        self.assertCountEqual([(item["host"], item["id"], item["counts"]["rows"]) for item in results],
                              [(APP, CHAT, 2), (CLI, CHAT, 1)])


if __name__ == "__main__":
    unittest.main()
