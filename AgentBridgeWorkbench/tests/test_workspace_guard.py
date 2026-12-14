"""Use an isolated fake home and throwaway local Git repositories only."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from workbench import workspace_guard as guard
from workbench.projects import save_project
from workbench.registry_sync import SharedRegistryBridge
from workbench.session_runtime import SessionExecutionError, SessionRuntime
from workbench.storage import ConflictError, WorkbenchStore
from workbench.workflow_v3 import compile_intent_to_v3


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                                     GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull))
        for key in list(os.environ):
            if key.upper().startswith("GIT_") and key not in ("GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL"):
                del os.environ[key]
        self.assertEqual(Path.home().resolve(), self.home)
        self.root = self.home / "repo"
        self.root.mkdir()
        self.child = self.root / "data"
        self.child.mkdir()
        self.project = {"id": "demo", "workdir": str(self.root), "mode": "read", "name": "Demo"}

    def action(self, action, **kw):
        return guard.workspace_action(self.project, {"action": action, **kw}, store=getattr(self, "store", None))

    def git(self, *args, cwd=None):
        proc = subprocess.run(["git", "-c", "user.name=Tester", "-c", "user.email=local@example.invalid", *args],
                              cwd=cwd or self.root, capture_output=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.decode().strip()

    def commit(self, where, text):
        (where / "a.txt").write_text(text, encoding="utf-8")
        self.git("add", "a.txt", cwd=where)
        self.git("commit", "-m", text, cwd=where)

    def init_git(self):
        if not shutil.which("git"):
            self.skipTest("Git unavailable")
        self.git("init", "-b", "main")
        self.commit(self.root, "initial")

    def runtime(self, *, writes=False):
        registry = SharedRegistryBridge(self.home / "registry.json")
        self.store = WorkbenchStore(":memory:", registry=registry)
        self.addCleanup(self.store.close)
        self.calls = []
        self.fail = False

        def run(_card, _prompt, **kwargs):
            self.calls.append(kwargs)
            if self.fail:
                raise ValueError("test failure")
            return {"output_text": "ok"}

        self.invoke = run
        adapter = type("FakeAdapter", (), {"invoke": staticmethod(run)})()
        self.rt = SessionRuntime(self.store, registry, adapter_registry=adapter)
        self.project = save_project(self.rt, self.project)
        steps = [{"id": "plan", "kind": "model", "card_id": "sol"}]
        if writes:
            steps.extend([{"id": "gate", "kind": "human_gate", "prompt": "Continue?"},
                          {"id": "build", "kind": "model", "card_id": "sol", "requires_gates": ["gate"],
                           "capability_preset": "workspace_edit"}])
        self.flow = compile_intent_to_v3({"name": "Guard", "goal": "test", "steps": steps})
        self.flow_id = self.store.create_template({"name": "Guard", "workflow": self.flow})["id"]

    def test_implicit_cwd_is_leased_and_tilde_matches_execution(self):
        self.runtime(writes=True)
        with guard.lease([Path.cwd()], "write", "first"):
            with self.assertRaises(ConflictError):
                self.rt.start_session(self.flow, "test")
            with self.assertRaises(ConflictError), guard.legacy_scope({"a": {}}, "legacy"):
                self.fail("Implicit legacy cwd was not locked")
        first = next(n for n in self.flow["nodes"] if n["type"] == "model")
        first["config"]["workdir"] = "~/repo/data"
        with self.assertRaisesRegex(ConflictError, "登记项目"):
            self.rt.start_session(self.flow, "test")
        self.assertFalse(self.calls)

    def test_worktree_embedded_in_flow_or_node_requires_project(self):
        self.init_git()
        self.project["mode"] = "worktree"
        self.runtime()
        path = self.action("create", name="embedded")["worktree"]["path"]
        node = next(n for n in self.flow["nodes"] if n["type"] == "model")
        for config in (self.flow, node["config"]):
            config["workdir"] = path
            for preview in (True, False):
                with self.assertRaisesRegex(ConflictError, "登记项目"):
                    self.rt.start_session(self.flow, "test", _preview=preview)
            del config["workdir"]
        self.assertEqual(self.calls, [])
        folder = self.home / "unregistered"
        folder.mkdir()
        node["config"]["workdir"] = "~/unregistered"
        self.assertEqual(self.rt.start_session(self.flow, "test", _preview=True)["workdir"], str(folder))
        self.rt.start_session(self.flow, "test")
        self.assertEqual(self.calls[0]["workdir"], str(folder))

    def test_reader_writer_exclusion_parent_child_siblings_and_alias(self):
        other = self.root / "sibling"
        other.mkdir()
        with guard.lease([self.child], "read", "one"), guard.lease([self.root], "read", "two"):
            self.assertEqual(len(self.action("status")["active"]), 2)
            with self.assertRaises(ConflictError), guard.lease([self.child / ".."], "write", "three"):
                self.fail("overlap")
        with guard.lease([self.child], "write", "one"), guard.lease([other], "write", "two"):
            with self.assertRaises(ConflictError), guard.lease([self.root], "read", "three"):
                self.fail("overlap")
        self.assertEqual(self.action("status")["active"], [])

    def test_alias_resolves_to_same_directory_and_backup_refuses_links(self):
        alias = self.home / "alias"
        try:
            alias.symlink_to(self.root, target_is_directory=True)
        except OSError:
            self.skipTest("Symlink creation unavailable")
        with guard.lease([alias], "read", "one"):
            with self.assertRaises(ConflictError), guard.lease([self.root], "write", "two"):
                self.fail("alias bypass")
        external = self.home / "external.txt"
        external.write_text("outside")
        (self.child / "pointer").symlink_to(external)
        self.project["backups"] = ["data/pointer"]
        with self.assertRaises(ValueError):
            self.action("backup", confirm=True)

    def test_shared_across_processes_and_reclaims_crashed_worker(self):
        code = """import os,sys
from workbench.workspace_guard import lease
with lease([sys.argv[1]],'write','child'):
    os._exit(0)
"""
        def worker():
            return subprocess.run([sys.executable, "-B", "-c", code, str(self.child)],
                                  cwd=Path(__file__).resolve().parents[1], capture_output=True)
        with guard.lease([self.root], "read", "reader"):
            proc = worker()
            self.assertIn(b"ConflictError", proc.stderr)
        self.assertEqual(worker().returncode, 0)
        self.assertEqual(self.action("status")["active"], [])

    def test_legacy_card_effective_paths_and_mode(self):
        settings = {"node": {"workdir": str(self.root), "extra_dirs": [str(self.home / "other")],
                             "sandbox_mode": "read-only", "agy_mode": "plan"}}
        with guard.legacy_scope(settings, "reader"):
            with guard.lease([self.child], "read", "second"):
                with self.assertRaises(ConflictError), guard.lease([self.home / "other"], "write", "writer"):
                    self.fail("extra directory unlocked")

    def test_backup_is_confirmed_scoped_and_never_overwrites(self):
        source = self.child / "a.txt"
        source.write_text("before")
        self.project["backups"] = ["data/a.txt"]
        with self.assertRaises(ValueError):
            self.action("backup")
        where = Path(self.action("backup", confirm=True)["backup_dir"])
        source.write_text("after")
        self.assertEqual((where / "data" / "a.txt").read_text(), "before")
        self.assertFalse(where.is_relative_to(self.root))
        for name in ("../file", str(source), "data", "missing", "data/a.txt:stream"):
            self.project["backups"] = [name]
            with self.assertRaises(ValueError):
                self.action("backup", confirm=True)

    def test_read_only_blocks_write_before_claim_and_releases_on_pause(self):
        self.runtime(writes=True)
        with self.assertRaisesRegex(ConflictError, "只读"):
            self.rt.start_session(self.flow_id, "go", project_id="demo")
        self.assertEqual(self.store.list_v3_sessions(), [])
        self.assertEqual(self.calls, [])
        self.project = save_project(self.rt, dict(self.project, mode="write"))
        with self.assertRaisesRegex(ConflictError, "登记项目"):
            self.rt.start_session(self.flow_id, "go", project_id="demo", workdir=str(self.child))
        session = self.rt.start_session(self.flow_id, "go", project_id="demo")
        self.assertEqual(session["status"], "awaiting_human")
        self.assertEqual(self.calls[-1]["workdir"], str(self.root))
        self.assertEqual(self.action("status")["active"], [])
        with guard.lease([self.child], "read", "other"), self.assertRaises(ConflictError):
            self.rt.resume_session(session["session_id"], checkpoint_id=session["checkpoint_id"])
        self.assertEqual(self.rt.get_session(session["session_id"])["checkpoint_id"], session["checkpoint_id"])
        result = self.rt.resume_session(session["session_id"], checkpoint_id=session["checkpoint_id"])
        self.assertEqual(result["status"], "completed")

    def test_failure_retry_and_continue_require_review_of_external_edits(self):
        self.init_git()
        self.runtime()
        self.fail = True
        with self.assertRaises(SessionExecutionError) as caught:
            self.rt.start_session(self.flow_id, "go", project_id="demo")
        sid = caught.exception.session_id
        self.fail = False
        (self.root / "a.txt").write_text("external")
        session = self.store.get_v3_session(sid)
        preview = guard.preflight(self.project, self.flow, session=session)
        self.assertTrue(preview["changed"])
        with self.assertRaisesRegex(ConflictError, "基线"):
            self.rt.retry_session(sid)
        self.assertEqual(self.store.get_v3_session(sid), session)
        with self.assertRaises(ConflictError):
            self.action("acknowledge", session_id=sid, confirm=True)
        (self.root / "a.txt").write_text("changed after preview")
        with self.assertRaises(ConflictError):
            self.action("acknowledge", session_id=sid, confirm=True, review_id=preview["review_id"])
        self.assertEqual(self.store.get_v3_session(sid), session)
        token = guard.preflight(self.project, self.flow, session=session)["review_id"]
        self.action("acknowledge", session_id=sid, confirm=True, review_id=token)
        with self.assertRaises(ConflictError):
            self.action("acknowledge", session_id=sid, confirm=True, review_id=token)
        self.assertEqual(self.rt.retry_session(sid)["status"], "completed")
        (self.root / "a.txt").write_text("second external change")
        with self.assertRaisesRegex(ConflictError, "基线"):
            self.rt.continue_session(sid, user_input="more", harness="Codex")
        preview = guard.preflight(self.project, self.flow, session=self.store.get_v3_session(sid))
        self.action("acknowledge", session_id=sid, confirm=True, review_id=preview["review_id"])
        self.assertEqual(self.rt.continue_session(sid, user_input="more")["status"], "completed")

    def test_worktree_review_stale_token_and_explicit_fast_forward(self):
        self.init_git()
        self.project["mode"] = "worktree"
        with self.assertRaises(ValueError):
            guard.bind_project(self.project, self.root)
        with self.assertRaises(ValueError):
            self.action("create", name="../other")
        path = Path(self.action("create", name="feature")["worktree"]["path"])
        self.assertEqual(path, self.home / ".codex" / "worktrees" / "feature" / "repo")
        self.assertEqual(guard.bind_project(self.project, path), str(path))
        self.assertEqual(self.action("status")["worktrees"][0]["branch"], "codex/feature")
        (path / "a.txt").write_text("dirty")
        self.assertFalse(self.action("review", worktree=str(path))["can_merge"])
        self.commit(path, "first")
        first = self.action("review", worktree=str(path))
        self.assertIn("+first", first["diff"])
        self.assertTrue(first["can_merge"])
        self.commit(path, "second")
        with self.assertRaisesRegex(ConflictError, "审阅"):
            self.action("merge", worktree=str(path), review_id=first["review_id"], confirm=True)
        self.assertEqual((self.root / "a.txt").read_text(), "initial")
        second = self.action("review", worktree=str(path))
        with self.assertRaises(ValueError):
            self.action("merge", worktree=str(path), review_id=second["review_id"])
        result = self.action("merge", worktree=str(path), review_id=second["review_id"], confirm=True)
        self.assertTrue(result["merged"])
        self.assertEqual((self.root / "a.txt").read_text(), "second")
        self.assertFalse(self.action("review", worktree=str(path))["can_merge"])

    def test_user_profile_link_is_valid_but_nested_redirect_is_not(self):
        self.init_git()
        self.project["mode"] = "worktree"
        data = self.home / "shared"
        data.mkdir()
        try:
            (self.home / ".codex").symlink_to(data, target_is_directory=True)
        except OSError:
            self.skipTest("Symlink creation unavailable")
        path = Path(self.action("create", name="feature")["worktree"]["path"])
        self.assertEqual(path, data / "worktrees" / "feature" / "repo")
        (data / "worktrees" / "redirect").symlink_to(self.home, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.action("create", name="redirect")

    def test_reject_cannot_be_blocked_by_new_permissions_or_other_writers(self):
        self.runtime(writes=True)
        self.project = save_project(self.rt, dict(self.project, mode="write"))
        waiting = self.rt.start_session(self.flow_id, "go", project_id="demo")
        self.project = save_project(self.rt, dict(self.project, mode="read"))
        with guard.lease([self.child], "write", "other"):
            result = self.rt.resume_session(waiting["session_id"], checkpoint_id=waiting["checkpoint_id"],
                                            decision="reject")
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(len(self.calls), 1)

    def test_dirty_main_and_divergence_never_overwrite(self):
        self.init_git()
        self.project["mode"] = "worktree"
        (self.root / "a.txt").write_text("local")
        with self.assertRaises(ConflictError):
            self.action("create", name="feature")
        self.commit(self.root, "local")
        path = Path(self.action("create", name="feature")["worktree"]["path"])
        self.commit(path, "feature")
        self.commit(self.root, "main")
        review = self.action("review", worktree=str(path))
        self.assertFalse(review["can_merge"])
        self.assertIn("分叉", review["reason"])
        self.assertEqual((self.root / "a.txt").read_text(), "main")
