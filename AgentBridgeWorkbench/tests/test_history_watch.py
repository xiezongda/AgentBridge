"""Exercise the background poller against an isolated history and two temporary roots."""

from contextlib import closing
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import history_watch as watcher
from scripts.history_store import History, build


class HistoryWatcherTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.config = self.root / "sync.json"
        self.db = self.root / "history.sqlite3"
        gemini = self.root / "fixture-gemini"
        codex = self.root / "fixture-codex"
        (codex / "sessions").mkdir(parents=True)
        self.log = (gemini / "antigravity" / "brain" / "11000000-0123-4567-89ab-000000000001"
                    / ".system_generated" / "logs" / "transcript_full.jsonl")
        self.log.parent.mkdir(parents=True)
        self.append(1)
        build(gemini, self.db)
        self.options = {"enabled": True, "interval_s": 17, "gemini_root": str(gemini),
                        "codex_root": str(codex), "codex_since": "2026-12-12T00:00:00Z"}
        self.configure()

    def append(self, n):
        event = {"type": "USER_INPUT", "step_index": n, "status": "DONE", "source": "USER_EXPLICIT",
                 "created_at": f"2026-12-12T12:00:{n:02d}Z", "content": f"PRIVATE_MESSAGE_{n}"}
        with self.log.open("a", encoding="utf-8") as out:
            out.write(json.dumps(event) + "\n")

    def configure(self, **changes):
        self.config.write_text(json.dumps({**self.options, **changes}), encoding="utf-8")

    def cli(self, action, *, success=True):
        p = subprocess.run([sys.executable, "-I", "-B", str(ROOT / "scripts" / "history_watch.py"),
                            action, "--config", str(self.config)], cwd=self.root,
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        self.assertNotIn("PRIVATE_", p.stdout + p.stderr)
        self.assertEqual(p.returncode, 0 if success else 1, p.stderr)
        return json.loads(p.stdout) if success else p.stderr

    def test_pause_skips_updates_resume_catches_up_status_is_read_only(self):
        self.assertEqual(self.cli("once")["state"], "active")
        self.append(2)
        self.assertEqual(self.cli("pause")["state"], "stopped")
        self.assertEqual(watcher.settings(self.config), {**self.options, "enabled": False})
        self.assertFalse(self.cli("once")["enabled"])
        self.assertEqual(self.cli("status")["counts"]["messages"], 1)
        self.assertEqual(self.cli("resume")["added_messages"], 1)
        self.assertEqual(watcher.settings(self.config), self.options)
        self.append(3)
        status = self.cli("status")
        self.assertEqual(status["counts"]["messages"], 2)
        self.assertEqual(status["sync"]["interval_s"], 17)
        self.assertTrue(status["sync"]["enabled"])
        self.assertEqual(self.cli("once")["added_messages"], 1)

    def test_exclusive_watcher_lock_is_released_on_exit(self):
        lock = self.root / "sync.lock"
        with watcher.single_watcher(lock):
            with self.assertRaises(RuntimeError), watcher.single_watcher(lock):
                self.fail("second writer acquired an active lock")
        with watcher.single_watcher(lock):
            self.assertTrue(lock.is_file())

    def test_bad_configuration_recovers_and_polling_reloads_live_settings(self):
        self.configure(interval_s=0)
        self.append(2)
        reports = []

        def tick(seconds):
            status = (self.root / "sync_status.json").read_text(encoding="utf-8")
            self.assertNotIn("PRIVATE_", status)
            data = json.loads(status)
            self.assertEqual(data["watcher_pid"], os.getpid())
            self.assertTrue(data["reported_utc"])
            reports.append((seconds, data["state"]))
            if len(reports) == 1:
                self.assertEqual(data["diagnostics"], ["ValueError"])
                self.configure(enabled=False)
            elif len(reports) == 2:
                self.configure(interval_s=47)
            else:
                self.assertEqual(data["added_messages"], 1)
                raise KeyboardInterrupt

        with patch.object(watcher.time, "sleep", side_effect=tick), self.assertRaises(KeyboardInterrupt):
            watcher.watch(self.config)
        self.assertEqual(reports, [(watcher.DEFAULT_INTERVAL, "error"), (17, "stopped"), (47, "active")])
        with closing(History(self.db)) as index:
            self.assertEqual(index.search("PRIVATE_MESSAGE_2")[0], 1)
            self.assertEqual(index.summary()["sync"]["state"], "active")

    def test_exception_details_and_invalid_config_are_not_logged(self):
        self.configure(unexpected="PRIVATE_CONFIG")
        self.assertIn("ValueError", self.cli("once", success=False))
        self.configure()
        with patch.object(watcher, "poll", side_effect=OSError("PRIVATE_PATH")), \
                patch.object(watcher.time, "sleep", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            watcher.watch(self.config)
        report = (self.root / "sync_status.json").read_text(encoding="utf-8")
        self.assertNotIn("PRIVATE", report)
        self.assertEqual(json.loads(report)["diagnostics"], ["OSError"])
        self.assertEqual(self.cli("status")["sync"]["state"], "error")


if __name__ == "__main__":
    unittest.main()
