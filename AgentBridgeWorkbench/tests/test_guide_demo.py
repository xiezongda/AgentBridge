"""Verify the offline tutorial against the saved workflow, including stale previews."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from workbench.registry_sync import SharedRegistryBridge
from workbench.session_runtime import SessionRuntime
from workbench.storage import WorkbenchStore
from workbench.workflow_requests import submit
from workbench.workflow_v3 import ZOTERO_V3_TEMPLATE


class GuideDemoTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        home = patch("workbench.workspace_guard._home", return_value=Path(folder.name))
        home.start()
        self.addCleanup(home.stop)
        self.store = WorkbenchStore(Path(folder.name) / "workbench.sqlite3")
        self.addCleanup(self.store.close)
        registry = SharedRegistryBridge(Path(folder.name) / "registry.json")
        registry.load_or_seed()
        self.runtime = SessionRuntime(self.store, registry)
        self.flow = ZOTERO_V3_TEMPLATE["id"]
        self.request = {"flow_ref": self.flow, "require_offline_demo": True, "user_input": "示例主题"}

    def demo(self):
        return next(row for row in self.runtime.list_flows() if row["id"] == self.flow)

    def test_offline_tutorial_uses_existing_two_gates(self):
        self.assertIs(self.demo()["offline_demo"], True)
        self.assertFalse(self.store.list_v3_sessions())
        session = submit(self.runtime, "start", self.request)
        for gate in ("gate_confirm_extract", "gate_confirm_write"):
            self.assertEqual(session["status"], "awaiting_human")
            self.assertEqual(session["gate_id"], gate)
            session = submit(self.runtime, "resume", {
                "session_id": session["session_id"], "checkpoint_id": session["checkpoint_id"],
                "decision": "approve",
            })
        self.assertEqual(session["status"], "completed")
        self.assertIs(session["output"]["offline_demo"], True)
        self.assertIs(session["output"]["applied"], False)
        self.assertEqual(len(self.store.list_v3_sessions()), 1)

    def test_bundled_exercise_preserves_edited_and_missing_templates(self):
        workflow = self.store.get_template(self.flow)["workflow"]
        review = next(n for n in workflow["nodes"] if n["id"] == "evidence_review")
        review["config"]["card_id"] = "sol"
        self.store.update_template(self.flow, {"workflow": workflow})
        self.assertFalse(self.demo()["offline_demo"])
        with self.assertRaisesRegex(ValueError, "无法保证离线"):
            submit(self.runtime, "start", self.request)
        request = {"require_offline_demo": True, "user_input": "练习", "harness": "Workbench"}
        for deleted in (False, True):
            with self.subTest(deleted=deleted):
                if deleted:
                    self.store.delete_template(self.flow)
                before = self.store.list_templates(include_v3=True)
                session = submit(self.runtime, "start", request)
                self.assertEqual(session["workflow_snapshot"], ZOTERO_V3_TEMPLATE["workflow"])
                self.assertIs(session["preview"]["offline_demo"], True)
                for gate in ("gate_confirm_extract", "gate_confirm_write"):
                    self.assertEqual(session["gate_id"], gate)
                    session = submit(self.runtime, "resume", {
                        "session_id": session["session_id"], "checkpoint_id": session["checkpoint_id"],
                        "decision": "approve",
                    })
                self.assertIs(session["output"]["offline_demo"], True)
                self.assertIs(session["output"]["applied"], False)
                self.assertEqual(self.store.list_templates(include_v3=True), before)

    def test_only_built_in_runners_may_start_exercise(self):
        for name in ("model_runner", "tool_runner"):
            with patch.object(self.runtime.executor, name, side_effect=AssertionError("called")):
                with self.assertRaisesRegex(ValueError, "无法保证离线"):
                    submit(self.runtime, "start", {"require_offline_demo": True, "user_input": "练习"})
        self.assertFalse(self.store.list_v3_sessions())

    def test_changed_between_open_and_submit_cannot_be_run_as_a_demo(self):
        self.assertTrue(self.demo()["offline_demo"])
        workflow = self.store.get_template(self.flow)["workflow"]
        workflow["nodes"][0]["label"] = "Edited input"
        self.store.update_template(self.flow, {"workflow": workflow})
        self.assertFalse(self.demo()["offline_demo"])
        with patch.object(self.runtime, "_run_claimed", side_effect=AssertionError("started")):
            for preview in (True, False):
                with self.assertRaisesRegex(ValueError, "无法保证离线"):
                    submit(self.runtime, "start", self.request, preview=preview)
        self.assertFalse(self.store.list_v3_sessions())

    def test_different_or_missing_flow_never_selected_as_fallback(self):
        with self.assertRaisesRegex(ValueError, "无法保证离线"):
            submit(self.runtime, "start", {**self.request, "flow_ref": "zotero_obsidian_live"})
        with self.assertRaisesRegex(ValueError, "boolean"):
            submit(self.runtime, "start", {**self.request, "require_offline_demo": "false"})
        self.store.delete_template(self.flow)
        with self.assertRaises(KeyError):
            submit(self.runtime, "start", self.request)
        self.assertFalse(self.store.list_v3_sessions())
