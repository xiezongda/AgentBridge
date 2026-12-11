"""Check optional paper flow registration against disposable databases."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import register_paper_flow
from workbench.storage import WorkbenchStore


class RegisterPaperFlowTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / "workbench database.sqlite3"
        self.flow_id = register_paper_flow.FLOW_ID

    def test_cli_inserts_one_optional_template_and_reuses_identical_record(self):
        with closing(WorkbenchStore(self.database)) as store:
            original = store.list_templates(include_v3=True)
            self.assertIsNone(store.get_template(self.flow_id))

        for status in ("registered", "unchanged"):
            with self.subTest(status=status), redirect_stdout(StringIO()) as output:
                self.assertEqual(register_paper_flow.main(["--db", str(self.database)]), 0)
                self.assertEqual(json.loads(output.getvalue()), {"template_id": self.flow_id, "status": status})

        with closing(WorkbenchStore(self.database)) as store:
            expected = register_paper_flow.load_template()
            current = store.get_template(self.flow_id)
            self.assertEqual(current, expected)
            self.assertEqual(store.list_templates(include_v3=True), [*original, expected])
            self.assertEqual(store.flow_group_map()[self.flow_id], ["research"])
            writer = next(node["config"] for node in current["workflow"]["nodes"] if node["id"] == "sol_apply_write")
            self.assertIn(f'"{register_paper_flow.TRANSACTION_PATH}"', writer["system_prompt"])
            self.assertNotIn(register_paper_flow.TRANSACTION_PLACEHOLDER, writer["system_prompt"])

    def test_registration_preserves_edited_workflow_and_group_membership(self):
        register_paper_flow.register(self.database)
        with closing(WorkbenchStore(self.database)) as store:
            existing = store.get_template(self.flow_id)
            existing["workflow"]["nodes"][0]["label"] = "Local entry label"
            existing["workflow"]["schedule"]["max_calls_per_turn"] = 9
            local = store.update_template(self.flow_id, {
                "name": "My edited paper workflow", "workflow": existing["workflow"],
            }, group_ids=["custom"])

        with (
            patch.object(WorkbenchStore, "create_template", side_effect=AssertionError("must read first")),
            patch.object(WorkbenchStore, "update_template", side_effect=AssertionError("update requires opt-in")),
        ):
            result = register_paper_flow.register(self.database)
        self.assertEqual(result, {
            "template_id": self.flow_id, "status": "preserved_modified",
            "changed_fields": ["name", "workflow.nodes[input].label", "workflow.schedule.max_calls_per_turn"],
        })
        with closing(WorkbenchStore(self.database)) as store:
            self.assertEqual(store.get_template(self.flow_id), local)
            self.assertEqual(store.flow_group_map()[self.flow_id], ["custom"])

    def test_cli_update_applies_packaged_fields_and_preserves_group_membership(self):
        register_paper_flow.register(self.database)
        with closing(WorkbenchStore(self.database)) as store:
            existing = store.get_template(self.flow_id)
            existing["workflow"]["schedule"]["max_calls_per_turn"] = 9
            group = store.create_flow_group("Paper reviews")
            group_ids = ["custom", group["id"]]
            store.update_template(self.flow_id, {
                "name": "My edited paper workflow",
                "workflow": existing["workflow"],
                "local_note": "Review group metadata",
            }, group_ids=group_ids)

        command = [
            sys.executable, "-B", "-X", "utf8", str(ROOT / "scripts" / "register_paper_flow.py"),
            "--db", str(self.database), "--update",
        ]
        for expected_result in (
            {
                "template_id": self.flow_id, "status": "updated",
                "changed_fields": ["name", "workflow.schedule.max_calls_per_turn"],
            },
            {"template_id": self.flow_id, "status": "unchanged"},
        ):
            with self.subTest(status=expected_result["status"]):
                completed = subprocess.run(command, capture_output=True, encoding="utf-8", timeout=10)
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertEqual(json.loads(completed.stdout), expected_result)

        with closing(WorkbenchStore(self.database)) as store:
            expected = {**register_paper_flow.load_template(), "local_note": "Review group metadata"}
            self.assertEqual(store.get_template(self.flow_id), expected)
            self.assertEqual(store.flow_group_map()[self.flow_id], group_ids)

    def test_update_on_ungrouped_v2_template_preserves_empty_groups(self):
        with closing(WorkbenchStore(self.database)) as store:
            blank = store.get_template("blank")
            store.create_template({
                "id": self.flow_id,
                "name": "Legacy blank flow",
                "workflow": blank["workflow"],
            })
            self.assertEqual(store.flow_group_map().get(self.flow_id, []), [])

        preserved = register_paper_flow.register(self.database)
        self.assertEqual(preserved["status"], "preserved_modified")
        updated = register_paper_flow.register(self.database, update=True)
        self.assertEqual(updated["status"], "updated")
        repeated = register_paper_flow.register(self.database, update=True)
        self.assertEqual(repeated["status"], "unchanged")
        with closing(WorkbenchStore(self.database)) as store:
            self.assertEqual(store.flow_group_map().get(self.flow_id, []), [])

    def test_concurrent_registration_creates_one_record(self):
        WorkbenchStore(self.database).close()
        ready = Barrier(2, timeout=5)

        def register(_index):
            ready.wait()
            return register_paper_flow.register(self.database)["status"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(register, range(2)), ["registered", "unchanged"])
        with closing(WorkbenchStore(self.database)) as store:
            matching = [record for record in store.list_templates(include_v3=True) if record["id"] == self.flow_id]
            self.assertEqual(len(matching), 1)
            self.assertEqual(store.flow_group_map()[self.flow_id], ["research"])

    def test_incompatible_engine_preflight_leaves_database_absent(self):
        with patch.object(register_paper_flow, "validate_workflow_v3", side_effect=lambda workflow: workflow):
            with self.assertRaisesRegex(ValueError, "does not validate omit_skipped_inputs"):
                register_paper_flow.register(self.database)
        self.assertFalse(self.database.exists())

    def test_legacy_engine_ignoring_cross_section_context_preserves_old_template(self):
        current_validator = register_paper_flow.validate_workflow_v3

        def legacy_validator(workflow):
            legacy = {key: value for key, value in workflow.items() if key != "prior_sections_context"}
            return current_validator(legacy)

        with closing(WorkbenchStore(self.database)) as store:
            workflow = register_paper_flow.load_template()["workflow"]
            workflow.pop("prior_sections_context")
            stored = store.create_template({
                "id": self.flow_id,
                "name": "Locally edited paper workflow",
                "workflow": workflow,
            }, group_ids=["custom"])

        with (
            patch.object(register_paper_flow, "validate_workflow_v3", side_effect=legacy_validator),
            patch.object(register_paper_flow, "WorkbenchStore", side_effect=AssertionError("preflight must run first")),
        ):
            with self.assertRaisesRegex(ValueError, "does not validate prior_sections_context"):
                register_paper_flow.register(self.database, update=True)

        with closing(WorkbenchStore(self.database)) as store:
            self.assertEqual(store.get_template(self.flow_id), stored)
            self.assertEqual(store.flow_group_map()[self.flow_id], ["custom"])

    def test_legacy_engine_ignoring_journal_style_context_leaves_database_absent(self):
        current_validator = register_paper_flow.validate_workflow_v3

        def legacy_validator(workflow):
            legacy = {key: value for key, value in workflow.items() if key != "journal_style_context"}
            return current_validator(legacy)

        with patch.object(register_paper_flow, "validate_workflow_v3", side_effect=legacy_validator):
            with self.assertRaisesRegex(ValueError, "does not validate journal_style_context"):
                register_paper_flow.register(self.database, update=True)
        self.assertFalse(self.database.exists())

    def test_missing_engine_api_preflight_leaves_database_absent(self):
        def old_resume(self, workflow, checkpoint):
            raise AssertionError("the obsolete API must not be invoked")

        with patch.object(register_paper_flow.WorkflowV3Executor, "resume", old_resume):
            with self.assertRaisesRegex(ValueError, "missing .*resume support for approval_dir"):
                register_paper_flow.register(self.database)
        self.assertFalse(self.database.exists())


if __name__ == "__main__":
    unittest.main()
