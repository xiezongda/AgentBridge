"""First-run options through a loopback server with isolated client homes."""

from contextlib import closing, contextmanager
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
import tomllib
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from workbench.history_reader import History
from workbench.registry_sync import SharedRegistryBridge
from workbench.proxy_route import RouteUnavailable
from workbench.server import create_server
from workbench.storage import WorkbenchStore


CHAT = "11000000-0123-4567-89ab-000000000001"
SINCE = "2025-01-01T00:00:00Z"
MESSAGE_TIME = "2025-01-01T01:00:00Z"


class SetupAPITests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.db = self.root / "workbench.sqlite3"
        self.registry = self.root / "registry.json"
        self.history = self.root / "data" / "antigravity_history" / "history.sqlite3"
        self.config = self.history.with_name("sync.json")
        self.gemini, self.codex = self.root / ".gemini", self.root / ".codex"
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.root), "USERPROFILE": str(self.root), "APPDATA": str(self.root),
            "LOCALAPPDATA": str(self.root), "CODEX_HOME": str(self.codex),
            "AGY_CLI_PATH": sys.executable, "CODEX_CLI_PATH": sys.executable,
        }))
        self.enterContext(patch("workbench.proxy_route.snapshot",
                                side_effect=RouteUnavailable("Offline test")))
        self.log = (self.gemini / "antigravity" / "brain" / CHAT / ".system_generated" /
                    "logs" / "transcript_full.jsonl")
        self.rollout = self.codex / "sessions" / f"rollout-2025-01-01T01-00-00-{CHAT}.jsonl"
        self.log.parent.mkdir(parents=True)
        self.rollout.parent.mkdir(parents=True)
        self.write(self.rollout, {
            "type": "session_meta", "timestamp": MESSAGE_TIME, "payload": {
                "id": CHAT, "source": "vscode", "thread_source": "user",
                "cwd": str(self.root), "timestamp": MESSAGE_TIME,
            },
        })
        self.message_pair(1)

    @staticmethod
    def write(path, event):
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(event) + "\n")

    def message_pair(self, step):
        self.write(self.log, {
            "type": "USER_INPUT", "step_index": step, "status": "DONE", "source": "USER_EXPLICIT",
            "created_at": MESSAGE_TIME, "content": f"PRIVATE_AGY_{step}",
        })
        self.write(self.rollout, {
            "type": "event_msg", "timestamp": MESSAGE_TIME, "payload": {
                "type": "item_completed", "item": {
                    "id": f"msg-{step}", "type": "UserMessage",
                    "content": [{"type": "text", "text": f"PRIVATE_CODEX_{step}"}],
                },
            },
        })

    @contextmanager
    def listening(self):
        with create_server(self.db, port=0, registry_path=self.registry) as server:
            self.port = server.server_port
            thread = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
            thread.start()
            try:
                yield server
            finally:
                server.shutdown()
                thread.join()

    def setup_api(self, data=None, *, status=200, **headers):
        headers = {"Origin": f"http://127.0.0.1:{self.port}", "Content-Type": "application/json", **headers}
        body = json.dumps(data).encode() if data is not None else None
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=15)) as client:
            client.request("GET" if body is None else "POST", "/api/setup", body, headers)
            response = client.getresponse()
            raw = response.read().decode()
            self.assertNotIn("PRIVATE_", raw)
            self.assertEqual(response.status, status, raw[:300])
            return json.loads(raw)

    def options(self, **changes):
        return {
            "enabled": True, "memory_enabled": False, "gemini_root": str(self.gemini),
            "codex_root": str(self.codex), "codex_since": SINCE, "interval_s": 30,
            "import_codex": True, "import_antigravity": False, **changes,
        }

    @contextmanager
    def reads(self):
        opened = []
        original = Path.open

        def observe(path, mode="r", *args, **kwargs):
            if "r" in mode and (path.is_relative_to(self.codex) or path.is_relative_to(self.gemini)):
                opened.append(path)
            return original(path, mode, *args, **kwargs)

        with patch.object(Path, "open", observe):
            yield opened

    def wait_status(self, state, *, after=None):
        status = self.history.with_name("sync_status.json")
        end = time.monotonic() + 10
        result = {}
        while time.monotonic() < end:
            if status.exists():
                result = json.loads(status.read_text(encoding="utf-8"))
                if result["state"] == state and result["reported_utc"] != after:
                    return result["reported_utc"]
            time.sleep(0.05)
        self.fail(f"Local history worker did not enter {state}: {result}")

    def test_first_run_completion_survives_restart_without_importing_chats(self):
        with self.reads() as opened:
            with self.listening():
                info = self.setup_api()
                self.assertTrue(info["first_run"])
                self.assertFalse(info["history"]["enabled"])
                self.assertFalse(info["history"]["memory_enabled"])
                self.assertFalse(info["history"]["import_codex"])
                self.assertFalse(info["history"]["import_antigravity"])
                self.assertTrue(info["python"] and info["sqlite"])
                self.assertEqual(set(info["cli"]), {"codex_cli", "agy_cli"})
                codex = tomllib.loads(info["mcp"]["codex"])["mcp_servers"]["agentbridge_workbench"]
                agy = json.loads(info["mcp"]["antigravity"])["mcpServers"]["agentbridge-workbench"]
                self.assertEqual(codex, agy)
                self.assertTrue(Path(codex["command"]).is_file())
                args = codex["args"]
                self.assertIn(str(ROOT / "mcp_server.py"), args)
                self.assertEqual(Path(args[args.index("--db") + 1]), self.db)
                self.assertEqual(Path(args[args.index("--registry") + 1]), self.registry)
                self.assertFalse(self.setup_api({})["first_run"])
            with self.listening():
                self.assertFalse(self.setup_api()["first_run"])
        self.assertEqual(opened, [])
        self.assertFalse(self.history.exists())
        self.assertFalse(self.config.exists())

    def test_existing_catalog_does_not_trigger_wizard_or_change_cards(self):
        # Simulate a database seeded before the setup_pending flag was introduced.
        with closing(WorkbenchStore(self.db)) as store:
            with store._conn:
                store._conn.execute("DELETE FROM settings WHERE key='setup_pending'")
            store.update_model_card("astra", {"model_id": "existing-model"})
        with self.listening() as server:
            self.assertFalse(self.setup_api()["first_run"])
            self.setup_api({})
            self.assertEqual(server.store.get_model_card("astra")["model_id"], "existing-model")

    def test_invalid_requests_do_not_finish_setup_or_apply_partial_changes(self):
        update = {"id": "astra", "model_id": "fixture-model"}
        with self.listening() as server:
            before = server.store.get_model_card("astra")
            for headers in ({"Origin": "https://foreign.invalid"}, {"Sec-Fetch-Site": "cross-site"},
                            {"Host": "foreign.invalid", "Origin": "http://foreign.invalid"}):
                self.setup_api(status=403, **headers)
                self.setup_api({}, status=403, **headers)
            self.setup_api({}, status=415, **{"Content-Type": "text/plain"})
            for request in (
                {"unknown": True}, {"proxy": {"enabled": False, "wait_s": -1}},
                {"models": [update, update]}, {"models": [update, {"id": "unknown", "model_id": "other"}]},
                {"models": [{"id": "astra", "model_id": "--help"}]},
                {"models": [update], "history": self.options(interval_s=0)},
                {"history": {"enabled": True}},
                {"history": self.options(import_codex=False)},
                {"history": self.options(codex_since="2025-01-01")},
                {"history": self.options(codex_root="relative")},
                {"history": self.options(codex_root=str(self.root))},
                {"history": self.options(memory_enabled=1)},
            ):
                with self.subTest(request=request):
                    self.setup_api(request, status=400)
            self.assertTrue(self.setup_api()["first_run"])
            self.assertEqual(server.store.get_model_card("astra"), before)
        self.assertFalse(self.history.exists())

    def test_model_edit_is_saved_in_both_catalogs_without_changing_role_bindings(self):
        registry = SharedRegistryBridge(self.registry)
        bindings = registry.snapshot()["bindings"]
        with self.listening() as server:
            before = server.store.get_model_card("astra")
            saved = self.setup_api({"models": [{"id": "astra", "model_id": "fixture-model"}]})
            self.assertEqual(next(m["model_id"] for m in saved["models"] if m["id"] == "astra"), "fixture-model")
        with self.listening() as server:
            self.assertEqual(server.store.get_model_card("astra"), {**before, "model_id": "fixture-model"})
            shared = registry.snapshot()
            self.assertEqual(shared["bindings"], bindings)
            self.assertEqual(next(m["model_id"] for m in shared["cards"] if m["id"] == "astra"), "fixture-model")

    def test_standalone_sync_config_is_read_only_and_never_runs_in_server(self):
        self.config.parent.mkdir(parents=True)
        old = self.options()
        del old["import_codex"], old["import_antigravity"]
        self.config.write_text(json.dumps(old, indent=2), encoding="utf-8")
        before = (self.config.read_bytes(), self.config.stat().st_mtime_ns)
        with self.reads() as opened, self.listening():
            state = self.setup_api()
            self.assertFalse(state["first_run"])
            self.assertTrue(state["history"]["configured"])
            self.assertFalse(state["history"]["managed"])
            self.setup_api({"history": {"enabled": False}}, status=400)
            self.setup_api({})
        self.assertEqual((self.config.read_bytes(), self.config.stat().st_mtime_ns), before)
        self.assertEqual(opened, [])
        self.assertFalse(self.history.exists())

    def test_codex_only_pause_and_restart_do_not_read_other_sources_or_new_chats(self):
        with self.reads() as opened, self.listening():
            state = self.setup_api({"history": self.options()})["history"]
            self.assertTrue(state["managed"] and state["enabled"])
            self.wait_status("active")
            self.assertIn(self.rollout, opened)
            self.assertFalse(any(p.is_relative_to(self.gemini) for p in opened))
            self.setup_api({"history": {"enabled": False}})
            self.wait_status("stopped")
        self.message_pair(2)
        with self.reads() as paused, self.listening():
            self.assertFalse(self.setup_api()["history"]["enabled"])
        self.assertEqual(paused, [])
        with closing(History(self.history)) as index:
            self.assertEqual(index.search("PRIVATE_CODEX_1")[0], 1)
            self.assertEqual(index.search("PRIVATE_CODEX_2")[0], 0)
            self.assertEqual(index.search("PRIVATE_AGY")[0], 0)

    def test_restart_catches_up_authorized_sources_until_sync_is_disabled(self):
        with self.listening():
            self.setup_api({"history": self.options(import_antigravity=True)})
            published = self.wait_status("active")
        self.message_pair(2)
        with self.listening():
            # Restart alone must discover new messages, without a second setup POST.
            self.wait_status("active", after=published)
            self.setup_api({"history": {"enabled": False}})
            self.wait_status("stopped")
        self.message_pair(3)
        with self.reads() as opened, self.listening():
            self.assertFalse(self.setup_api()["history"]["enabled"])
        self.assertEqual(opened, [])
        with closing(History(self.history)) as index:
            self.assertEqual(index.summary()["counts"]["messages"], 4)
            for source in ("AGY", "CODEX"):
                self.assertEqual(index.search(f"PRIVATE_{source}_2")[0], 1)
                self.assertEqual(index.search(f"PRIVATE_{source}_3")[0], 0)

    def test_antigravity_only_import_does_not_open_codex_rollouts(self):
        history = self.options(import_codex=False, import_antigravity=True)
        del history["codex_root"], history["codex_since"], history["import_codex"]
        with self.reads() as opened, self.listening():
            self.setup_api({"history": history})
            self.wait_status("active")
        self.assertIn(self.log, opened)
        self.assertFalse(any(p.is_relative_to(self.codex) for p in opened))
        with closing(History(self.history)) as index:
            self.assertEqual(index.search("PRIVATE_AGY_1")[0], 1)
            self.assertEqual(index.search("PRIVATE_CODEX")[0], 0)


if __name__ == "__main__":
    unittest.main()
