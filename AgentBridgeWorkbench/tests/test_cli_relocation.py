"""Versioned Desktop paths, shared/local catalogs, and pre-launch failure boundaries."""
from contextlib import closing
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from test_workbench_v3 import fake_codex, http_json, listening
from test_workflow_settings import flow
from workbench import adapters
from workbench.adapters import AdapterRegistry
from workbench.models import cli_path_info, detect_cli_executable, resolve_cli_executable
from workbench.registry_sync import SharedRegistryBridge
from workbench.server import create_server
from workbench.session_runtime import SessionRuntime
from workbench.storage import WorkbenchStore
from workbench.workflow_v3 import compile_intent_to_v3


class CliRelocationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.bin = self.root / "OpenAI" / "Codex" / "bin"
        self.enterContext(patch.dict(os.environ, {
            "LOCALAPPDATA": str(self.root), "CODEX_CLI_PATH": "", "AGY_CLI_PATH": "",
        }))
        self.enterContext(patch("workbench.workspace_guard._home", return_value=self.root / "guard"))
        self.old = self.bin / ("1" * 16) / "codex.exe"
        self.new = self.bin / ("2" * 16) / "codex.exe"
        self.other = self.root / "custom" / "codex.cmd"
        self.file(self.other)
        self.which = self.enterContext(patch("workbench.models.shutil.which", return_value=str(self.other)))
        self.card = {"id": "fixture", "name": "Fixture", "model_id": "gpt-6.3-astra",
                     "executable": str(self.old), "provider": "codex_cli", "timeout_s": 7200,
                     "default_effort": "ultra"}
        self.registry = SharedRegistryBridge(self.root / "registry.json")
        self.calls = []

    @staticmethod
    def file(path, modified=None):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fixture for an intercepted process")
        if modified:
            os.utime(path, (modified, modified))
        return path

    def process(self, argv, **kwargs):
        self.calls.append(argv)
        return fake_codex(argv, **kwargs)

    def store(self):
        return self.enterContext(closing(WorkbenchStore(self.root / "temporary.sqlite3")))

    def test_known_card_tracks_successive_updates_without_touching_registry_or_model(self):
        self.file(self.old)
        self.registry.upsert_card(self.card)
        self.registry.bind_role("reviewer", self.card["id"], effort="ultra")
        before = self.registry.path.read_bytes()
        current = self.old
        for name in ("2" * 16, "3" * 16):
            self.assertEqual(Path(self.registry.resolve_role("reviewer")["executable"]), current)
            newer = self.file(self.bin / name / "codex.exe")
            if current == self.old:
                # A newer parallel install cannot replace a valid, explicitly saved path.
                self.assertEqual(Path(self.registry.resolve_role("reviewer")["executable"]), self.old)
            current.unlink()
            current = newer
            result = self.registry.resolve_role("reviewer")
            self.assertEqual(Path(result["executable"]), current)
            self.assertEqual(result["card"]["model_id"], "gpt-6.3-astra")
            self.assertEqual((result["card_id"], result["timeout_s"], result["effort"]), ("fixture", 7200, "ultra"))
            self.assertEqual(self.registry.path.read_bytes(), before)

    def test_desktop_candidates_prefer_same_install_path_then_most_recent(self):
        a = self.file(self.new, 1234567010)
        b = self.file(self.bin / ("3" * 16) / "codex.exe", 1234567090)
        self.file(self.bin / "custom" / "codex.exe", 1234567990)
        self.file(self.bin / ("4" * 16) / "rg.exe", 1234567990)
        zero = self.bin / ("5" * 16) / "codex.exe"
        zero.parent.mkdir()
        zero.touch()
        self.assertEqual(cli_path_info(self.card)["path"], str(b))
        self.which.return_value = str(a)
        self.assertEqual(cli_path_info(self.card)["path"], str(a))
        with patch.dict(os.environ, CODEX_CLI_PATH=str(b)):
            self.assertEqual(cli_path_info(self.card)["path"], str(b))

    def test_stale_environment_desktop_path_does_not_fall_through_to_npm(self):
        self.file(self.new)
        with patch.dict(os.environ, CODEX_CLI_PATH=str(self.old)):
            self.assertEqual(Path(detect_cli_executable("codex_cli")), self.new)
        self.assertEqual(Path(detect_cli_executable("codex_cli")), self.other)

    def test_unavailable_desktop_override_cannot_run_an_npm_command(self):
        card = {**self.card, "executable": "codex"}
        with patch.dict(os.environ, CODEX_CLI_PATH=str(self.old)):
            self.assertFalse(cli_path_info(card)["available"])
            result = AdapterRegistry(process_runner=self.process).test_connection(card)
            self.assertFalse(result["ok"])
            self.assertIn("Codex 桌面", result["error"])
            self.assertFalse(self.calls)
            self.file(self.new)
            self.assertTrue(AdapterRegistry(process_runner=self.process).test_connection(card)["ok"])
            self.assertEqual(Path(self.calls[0][0]), self.new)

    def test_incomplete_desktop_binary_on_path_is_not_selected(self):
        self.file(self.old).write_bytes(b"")
        self.which.return_value = str(self.old)
        self.assertFalse(cli_path_info(self.card)["available"])
        self.assertIsNone(detect_cli_executable("codex_cli"))
        self.file(self.new)
        self.assertEqual(detect_cli_executable("codex_cli"), str(self.new))

    def test_custom_paths_other_users_and_other_providers_are_not_retargeted(self):
        self.file(self.new)
        paths = [("codex_cli", self.other), ("codex_cli", self.root / "custom" / "codex.exe"),
                 ("codex_cli", self.root / "another" / "OpenAI" / "Codex" / "bin" / ("1" * 16) / "codex.exe"),
                 ("codex_cli", self.bin / "test" / "codex.exe"), ("agy_cli", self.old)]
        for provider, path in paths:
            with self.subTest(provider=provider, path=path):
                self.assertEqual(resolve_cli_executable(provider, str(path)), str(path))
        self.assertIsNone(cli_path_info({"provider": "ollama", "model_id": "local"}))

    def test_missing_desktop_does_not_invoke_an_unrelated_install(self):
        info = cli_path_info(self.card)
        self.assertEqual(info["mode"], "desktop")
        self.assertFalse(info["available"])
        result = AdapterRegistry(process_runner=self.process).test_connection(self.card)
        self.assertFalse(result["ok"])
        self.assertIn("Codex 桌面", result["error"])
        self.assertFalse(self.calls)

    def test_recheck_during_launch_only_when_popen_could_not_start(self):
        self.file(self.old)
        self.file(self.new)
        proc = Mock()
        args = [str(self.old), "exec", "-m", "gpt-6.3-astra", "--json", "-"]

        def spawn(argv, **_kwargs):
            self.calls.append(argv)
            if len(self.calls) == 1:
                self.old.unlink()
                raise FileNotFoundError("fixture before creation")
            return proc

        with patch("workbench.adapters.subprocess.Popen", side_effect=spawn), \
                patch.object(adapters._WindowsJob, "attach", return_value=object()):
            self.assertIs(AdapterRegistry()._start_cli_process(args, cwd=str(self.root)), proc)
        self.assertEqual(self.calls, [args, [str(self.new), *args[1:]]])
        self.assertEqual(args[0], str(self.old))

    def test_missing_workdir_is_not_a_cli_relocation(self):
        self.file(self.new)
        with patch("workbench.adapters.subprocess.Popen", side_effect=FileNotFoundError("cwd")) as launch:
            with self.assertRaisesRegex(FileNotFoundError, "工作目录"):
                AdapterRegistry()._start_cli_process([str(self.old), "exec"], cwd=str(self.root / "gone"))
        self.assertEqual(launch.call_count, 1)

    def test_race_only_retries_once_and_only_for_model_launches(self):
        self.file(self.new)
        args = [str(self.old), "exec", "-"]
        with patch("workbench.adapters.subprocess.Popen", side_effect=FileNotFoundError("fixture")) as launch:
            with self.assertRaisesRegex(FileNotFoundError, "fixture"):
                adapters._start_process(args)
            self.assertEqual(launch.call_count, 1)
            launch.reset_mock()
            with self.assertRaisesRegex(FileNotFoundError, "再次失效"):
                AdapterRegistry()._start_cli_process(args)
            self.assertEqual(launch.call_count, 2)

    def test_process_exit_is_not_replayed_even_if_binary_disappears(self):
        self.file(self.old)
        self.file(self.new)

        def runner(argv, **_kwargs):
            self.calls.append(argv)
            self.old.unlink()
            return 1, "", "FileNotFoundError: user file not found"

        result = AdapterRegistry(process_runner=runner).test_connection(self.card)
        self.assertFalse(result["ok"])
        self.assertEqual(len(self.calls), 1)
        self.assertIn("user file not found", result["error"])

    def test_automatic_cards_remain_dynamic_after_save_and_registry_sync(self):
        store = self.store()
        for provider, var in (("agy_cli", "AGY_CLI_PATH"), ("codex_cli", "CODEX_CLI_PATH")):
            card_id = "auto-" + provider
            with patch.dict(os.environ, {var: str(self.other)}):
                store.create_model_card({**self.card, "provider": provider, "id": card_id, "executable": None},
                                        publish=self.registry.publish_workbench_card)
                self.registry.sync_with_workbench_store(store)
                self.assertEqual(self.registry.resolve_role(None, card_override=card_id)["executable"], str(self.other))
            newer = self.file(self.root / "new" / (provider + ".exe"))
            with patch.dict(os.environ, {var: str(newer)}):
                self.assertEqual(cli_path_info(store.get_model_card(card_id))["path"], str(newer))
                self.assertEqual(self.registry.resolve_role(None, card_override=card_id)["executable"], str(newer))

    def test_v3_execution_and_direct_adapter_use_current_path_and_preserve_arguments(self):
        store = self.store()
        self.registry.upsert_card(self.card)
        self.registry.bind_role("reviewer", "fixture")
        self.file(self.new)
        adapter = AdapterRegistry(process_runner=self.process)
        result = SessionRuntime(store, self.registry, adapter_registry=adapter).start_session(
            flow({"role": "reviewer"}), "check only", workdir=str(self.root))
        self.assertEqual(result["status"], "completed")
        self.assertTrue(adapter.test_connection(self.card)["ok"])
        self.assertEqual(len(self.calls), 2)
        for args in self.calls:
            self.assertEqual(Path(args[0]), self.new)
            self.assertEqual(args[args.index("-m") + 1], self.card["model_id"])
            self.assertIn("model_reasoning_effort=ultra", args)
            self.assertEqual(args[args.index("-s") + 1], "read-only")
        self.assertEqual(self.card["executable"], str(self.old))

    def test_update_during_a_human_checkpoint_continues_the_same_session(self):
        store = self.store()
        self.file(self.old)
        store.create_model_card(self.card, publish=self.registry.publish_workbench_card)
        self.registry.bind_role("reviewer", "fixture", effort="ultra")
        runtime = SessionRuntime(store, self.registry, adapter_registry=AdapterRegistry(process_runner=self.process))
        workflow = compile_intent_to_v3({
            "name": "Review fixture", "goal": "Keep the same task and model through an update.",
            "steps": [
                {"id": "draft", "kind": "model", "role": "reviewer"},
                {"id": "check", "kind": "human_gate", "prompt": "Continue?"},
                {"id": "finish", "kind": "model", "role": "reviewer"},
            ],
        })
        pending = runtime.start_session(workflow, "offline check", workdir=str(self.root))
        self.assertEqual(pending["status"], "awaiting_human")
        self.assertEqual([a[0] for a in self.calls], [str(self.old)])
        self.old.unlink()
        self.file(self.new)
        done = runtime.resume_session(pending["session_id"], checkpoint_id=pending["checkpoint_id"])
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["session_id"], pending["session_id"])
        self.assertEqual([a[0] for a in self.calls], [str(self.old), str(self.new)])
        self.assertEqual([a[a.index("-m") + 1] for a in self.calls], [self.card["model_id"]] * 2)
        self.assertEqual(store.get_model_card("fixture")["executable"], str(self.old))

    def test_unreadable_version_does_not_hide_another_valid_program(self):
        self.file(self.new, 1234567001)
        invalid = self.file(self.bin / ("3" * 16) / "codex.exe", 1234567099)
        original = Path.lstat

        def inaccessible(path):
            if path == invalid.parent:
                raise PermissionError
            return original(path)

        with patch.object(Path, "lstat", inaccessible):
            self.assertEqual(resolve_cli_executable("codex_cli", str(self.old), launching=True), str(self.new))

    def test_local_card_status_refresh_never_runs_or_writes_and_test_uses_resolved_path(self):
        store = self.store()
        self.file(self.old)
        store.create_model_card(self.card, publish=self.registry.publish_workbench_card)
        adapter = AdapterRegistry(process_runner=self.process)
        with listening(create_server(store=store, registry=self.registry, port=0, adapter_registry=adapter)) as base:
            path = "/api/models/fixture"
            status, entry = http_json(base, path)
            self.assertEqual(status, 200)
            self.assertFalse(entry["cli_path"]["relocated"])
            saved = self.registry.path.read_bytes()
            self.file(self.new)
            self.old.unlink()
            status, entry = http_json(base, path)
            self.assertEqual(status, 200)
            self.assertEqual(entry["cli_path"], dict(mode="desktop", available=True, path=str(self.new), relocated=True))
            self.assertEqual(self.registry.path.read_bytes(), saved)
            self.assertNotIn("cli_path", store.get_model_card("fixture"))
            self.assertFalse(self.calls)
            status, result = http_json(base, path + "/test", method="POST", payload={})
            self.assertEqual(status, 200)
            self.assertTrue(result["ok"])
            self.assertEqual(len(self.calls), 1)
            self.assertEqual(Path(self.calls[0][0]), self.new)


if __name__ == "__main__":
    unittest.main()
