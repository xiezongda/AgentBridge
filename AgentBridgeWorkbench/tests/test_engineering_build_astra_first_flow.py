"""Exercise the checked-in Astra-first workflow through the saved-flow runtime."""

from contextlib import closing
from importlib.util import find_spec
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from workbench.registry_sync import SharedRegistryBridge
from workbench.session_runtime import ConflictError, SessionRuntime
from workbench.storage import WorkbenchStore
from workbench.tool_plugins import ToolPluginRegistry
from workbench.workflow_v3 import WorkflowNodeExecutionError, WorkflowV3Executor, validate_workflow_v3


FLOW_ID = "engineering_build_astra_first_flow"
SEED_MARKER = "engineering_astra_first_catalog_seeded"
LEGACY_FLOW_ID = "engineering_build_flow"
PLAN_NODES = ["astra_assess_plan", "plan_engineering"]
MODEL_NODES = [*PLAN_NODES, "implement_code", "review_code"]
MODEL_OUTPUTS = {
    "astra_assess_plan": "Inspect the project tests and command contracts.",
    "plan_engineering": "Edit only the requested component and verify both suites.",
    "implement_code": "Implementation complete.",
    "review_code": "Ready for delivery.",
}


class AstraFirstEngineeringTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.project = self.directory / "engineering project"
        self.project.mkdir()
        self.template = json.loads((ROOT / "templates" / f"{FLOW_ID}.json").read_text(encoding="utf-8"))
        self.workflow = validate_workflow_v3(self.template["workflow"])
        self.store = self.open_store(self.directory / "workbench.sqlite3")
        self.registry = SharedRegistryBridge(self.directory / "registry.json")
        self.store.update_tool_settings({"verification_mode": "demo"})
        self.model_outputs = dict(MODEL_OUTPUTS)
        self.model_launches = []
        self.verifier_launches = []
        plugins = ToolPluginRegistry(self.store, self.registry, runner=self.run_verifier_process)
        self.runtime = SessionRuntime(self.store, self.registry, adapter_registry=self, tool_plugins=plugins)

    def open_store(self, path):
        store = WorkbenchStore(path)
        self.addCleanup(store.close)
        return store

    def invoke(self, card, prompt, **options):
        self.model_launches.append({"card": card, "prompt": prompt, **options})
        return {"output_text": self.model_outputs[options["node_id"]]}

    def run_verifier_process(self, argv, **options):
        self.verifier_launches.append((argv, options))
        return subprocess.run(argv, **options)

    def assert_model_launches(self, node_ids):
        self.assertEqual([call["node_id"] for call in self.model_launches], node_ids)

    def start_at_gate(self, request="Implement the approved engineering change.", *, workdir):
        self.model_launches.clear()
        self.verifier_launches.clear()
        pending = self.runtime.start_session(FLOW_ID, request, workdir=workdir)
        self.assertEqual(pending["status"], "awaiting_human")
        self.assertEqual(pending["gate_id"], "gate_confirm_scope")
        self.assertEqual(pending["preview"], {"workdir": str(workdir), "plan": MODEL_OUTPUTS["plan_engineering"]})
        self.assert_model_launches(PLAN_NODES)
        self.assertEqual(self.verifier_launches, [])
        return pending

    def decide(self, pending, decision="approve"):
        return self.runtime.resume_session(
            pending["session_id"], checkpoint_id=pending["checkpoint_id"], decision=decision,
        )

    def test_approval_preserves_long_request_and_assessment_and_demo_cannot_pass(self):
        request = ('检查输入 "Astra" 和 Windows 路径 C:\\workspace。' * 520) + "REQUEST-END"
        assessment = ('检查输出 "Astra" 和 Windows 路径 C:\\workspace。' * 520) + "ASSESSMENT-END"
        self.assertGreater(len(request), 18000)
        self.assertGreater(len(assessment), 18000)
        self.model_outputs["astra_assess_plan"] = assessment
        pending = self.start_at_gate(request, workdir=self.project)
        done = self.decide(pending)
        self.assertEqual(done["status"], "completed")
        self.assert_model_launches(MODEL_NODES)
        self.assertEqual([call["card"]["id"] for call in self.model_launches], ["astra", "neon", "sol", "astra"])
        self.assertEqual([call["effort"] for call in self.model_launches], ["ultra", "high", "ultra", "ultra"])
        self.assertEqual([call["sandbox_mode"] for call in self.model_launches], [
            "read-only", "read-only", "workspace-write", "read-only",
        ])
        self.assertEqual([call["workdir"] for call in self.model_launches], [str(self.project)] * 4)
        astra, neon, _, review = self.model_launches
        self.assertEqual(neon["card"]["provider"], "agy_cli")
        self.assertIs(neon["truncate_prompt"], False)
        for call in (astra, neon, review):
            model_input = json.loads(call["prompt"].split("\n\n", 1)[1])["input"]
            self.assertEqual(model_input if call is astra else model_input["request"], request)
        self.assertEqual(json.loads(neon["prompt"].split("\n\n", 1)[1])["input"]["astra_assessment"], assessment)
        for event in done["trace"]:
            if event["type"] == "model" and event["event"] == "completed":
                self.assertIs(event["prompt_compacted"], False)
        verification = done["output"]["verification"]
        self.assertEqual(done["output"], {
            "status": "demo_only", "demo_only": True, "verification_passed": False,
            "review": MODEL_OUTPUTS["review_code"], "verification": verification,
        })
        self.assertEqual(self.verifier_launches, [])
        self.assertIs(verification["executed"], False)
        self.assertIs(verification["passed"], False)
        self.assertEqual([(entry["name"], entry["executed"], entry["returncode"]) for entry in verification["commands"]], [
            ("unittest", False, None), ("pytest", False, None),
        ])

    def test_reject_stops_before_sol_and_verification(self):
        result = self.decide(self.start_at_gate(workdir=self.project), "reject")
        self.assertEqual(result["status"], "rejected")
        self.assert_model_launches(PLAN_NODES)
        self.assertEqual(self.verifier_launches, [])

    def test_invalid_explicit_directory_in_demo_tool_mode_never_starts_sol(self):
        file_path = self.project / "file.txt"
        file_path.touch()
        for workdir in (None, Path("."), self.project / "missing", file_path):
            with self.subTest(workdir=workdir):
                with self.assertRaisesRegex(ValueError, "workdir"):
                    self.runtime.start_session(FLOW_ID, "Build the tool", workdir=workdir)
                self.assert_model_launches([])
                self.assertEqual(self.verifier_launches, [])

    def test_removed_directory_keeps_approval_pending_and_never_starts_sol(self):
        pending = self.start_at_gate(workdir=self.project)
        self.project.rmdir()
        before = self.store.get_v3_session(pending["session_id"])
        with self.assertRaisesRegex(ValueError, "workdir"):
            self.decide(pending)
        self.assertEqual(self.store.get_v3_session(pending["session_id"]), before)
        self.assert_model_launches(PLAN_NODES)
        self.assertEqual(self.verifier_launches, [])

    def test_strict_prompt_budget_rejects_oversize_before_any_model_attempt(self):
        executor = WorkflowV3Executor(self.registry, adapter_registry=self)
        schedule = self.workflow["schedule"]
        self.assertIs(schedule["fail_on_compaction"], True)
        request = "X" * (schedule["max_context_chars"] + 1)
        with self.assertRaisesRegex(WorkflowNodeExecutionError, "prompt budget") as raised:
            executor.run(self.workflow, request, flow_id=FLOW_ID, workdir=self.project)
        error = raised.exception
        self.assertEqual(error.node_id, "astra_assess_plan")
        self.assertEqual(error.checkpoint.get("calls_used", 0), 0)
        self.assertIs(error.trace[-1]["model_launched"], False)
        self.assertIs(error.trace[-1]["prompt_compacted"], True)
        self.assert_model_launches([])

    def test_strict_prompt_budget_stops_oversized_assessment_before_neon_starts(self):
        executor = WorkflowV3Executor(self.registry, adapter_registry=self)
        self.model_outputs["astra_assess_plan"] = "X" * (self.workflow["schedule"]["max_context_chars"] + 1)
        with self.assertRaisesRegex(WorkflowNodeExecutionError, "prompt budget") as raised:
            executor.run(self.workflow, "Build the tool", flow_id=FLOW_ID, workdir=self.project)
        error = raised.exception
        self.assertEqual(error.node_id, "plan_engineering")
        self.assertEqual(error.checkpoint["calls_used"], 1)
        self.assertIs(error.trace[-1]["model_launched"], False)
        self.assertIs(error.trace[-1]["prompt_compacted"], True)
        self.assert_model_launches(["astra_assess_plan"])

    @unittest.skipUnless(find_spec("pytest") is not None, "Real verifier subprocess tests require pytest")
    def test_real_verifier_requires_success_from_both_suites(self):
        self.store.update_tool_settings({"verification_mode": "live"})
        tests_dir = self.project / "tests"
        tests_dir.mkdir()
        (tests_dir / "test_project.py").write_text(
            "from pathlib import Path\n"
            "import sys\n"
            "import unittest\n\n"
            "class ProjectTest(unittest.TestCase):\n"
            "    def test_expected_execution_environment(self):\n"
            "        self.assertEqual(Path.cwd(), Path(__file__).resolve().parents[1])\n"
            "        self.assertTrue(sys.dont_write_bytecode)\n"
            "    def test_unittest_outcome(self):\n"
            "        if 'pytest' not in sys.modules:\n"
            "            self.assertTrue(Path('unittest-pass').is_file())\n\n"
            "def test_pytest_outcome():\n"
            "    assert Path('pytest-pass').is_file()\n",
            encoding="utf-8",
        )
        for unittest_passes, pytest_passes in ((True, True), (False, True), (True, False)):
            with self.subTest(unittest=unittest_passes, pytest=pytest_passes):
                for name, passes in (("unittest", unittest_passes), ("pytest", pytest_passes)):
                    marker = self.project / f"{name}-pass"
                    if passes:
                        marker.touch()
                    else:
                        marker.unlink(missing_ok=True)
                output = self.decide(self.start_at_gate(workdir=self.project))["output"]
                accepted = unittest_passes and pytest_passes
                self.assertIs(output["verification_passed"], accepted)
                self.assertIs(output["demo_only"], False)
                self.assertEqual(output["status"], "passed" if accepted else "failed")
                self.assertEqual(output["review"], MODEL_OUTPUTS["review_code"])
                self.assert_model_launches(MODEL_NODES)
                receipt = output["verification"]
                self.assertIs(receipt["executed"], True)
                self.assertIs(receipt["offline_demo"], False)
                self.assertEqual(len(self.verifier_launches), 2)
                self.assertEqual(len(receipt["commands"]), 2)
                for (argv, options), command, name, passes in zip(
                    self.verifier_launches, receipt["commands"], ("unittest", "pytest"),
                    (unittest_passes, pytest_passes), strict=True,
                ):
                    self.assertEqual(argv[0], sys.executable)
                    self.assertEqual(argv[argv.index("-m") + 1], name)
                    if name == "pytest":
                        self.assertIn("no:cacheprovider", argv)
                    self.assertEqual(options["cwd"], str(self.project))
                    self.assertIs(options["shell"], False)
                    self.assertEqual((command["name"], command["argv"]), (name, argv))
                    self.assertIs(command["executed"], True)
                    self.assertEqual(command["returncode"], 0 if passes else 1, command)
                    self.assertIs(command["passed"], passes)

    def assert_seeded_template(self, store):
        self.assertEqual(store.get_template(FLOW_ID), {**self.template, "workflow": self.workflow})
        self.assertEqual(store.flow_group_map()[FLOW_ID], ["engineering"])
        self.assertNotIn(FLOW_ID, [flow["id"] for flow in store.list_templates()])

    def test_seed_fresh_database_and_reopen_without_replacing_catalog_changes(self):
        self.assert_seeded_template(self.store)
        self.store.update_template(FLOW_ID, {"name": "Renamed Astra-first workflow"}, group_ids=[])
        self.store.close()
        reopened = self.open_store(self.directory / "workbench.sqlite3")
        self.assertEqual(reopened.get_template(FLOW_ID)["name"], "Renamed Astra-first workflow")
        self.assertNotIn(FLOW_ID, reopened.flow_group_map())
        self.assertEqual(sum(flow["id"] == FLOW_ID for flow in reopened.list_templates(include_v3=True)), 1)

    def test_seed_existing_catalog_without_touching_legacy_engineering_flow(self):
        path = self.directory / "workbench.sqlite3"
        legacy = self.store.get_template(LEGACY_FLOW_ID)
        original_groups = self.store.flow_group_map()[LEGACY_FLOW_ID]
        self.store.delete_template(FLOW_ID)
        self.store.close()
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("DELETE FROM settings WHERE key = ?", (SEED_MARKER,))
        migrated = self.open_store(path)
        self.assert_seeded_template(migrated)
        self.assertEqual(migrated.get_template(LEGACY_FLOW_ID), legacy)
        self.assertEqual(migrated.flow_group_map()[LEGACY_FLOW_ID], original_groups)

    def test_seed_keeps_custom_same_id_and_memberships(self):
        path = self.directory / "workbench.sqlite3"
        legacy = self.store.get_template(LEGACY_FLOW_ID)
        self.store.delete_template(FLOW_ID)
        custom = self.store.create_template({**legacy, "id": FLOW_ID, "name": "My engineering flow"}, group_ids=["custom"])
        self.store.close()
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("DELETE FROM settings WHERE key = ?", (SEED_MARKER,))
        migrated = self.open_store(path)
        self.assertEqual(migrated.get_template(FLOW_ID), custom)
        self.assertEqual(migrated.flow_group_map()[FLOW_ID], ["custom"])

    def test_legacy_engineering_flow_with_real_adapter_requires_workdir_even_in_demo_mode(self):
        self.model_outputs["plan_engineering"] = "Legacy plan."
        pending = self.runtime.start_session(LEGACY_FLOW_ID, "Implement feature", workdir=None)
        self.assertEqual(pending["gate_id"], "gate_confirm_scope")
        self.assert_model_launches(["plan_engineering"])
        with self.assertRaisesRegex(ValueError, "workdir"):
            self.decide(pending, "approve")
        self.assert_model_launches(["plan_engineering"])

    def test_continue_session_refuses_when_bound_workdir_changes_or_disappears(self):
        from unittest.mock import patch

        pending = self.start_at_gate(workdir=self.project)
        completed = self.decide(pending, "approve")
        self.assertEqual(completed["status"], "completed")
        other = self.directory / "repointed project"
        other.mkdir()
        self.model_launches.clear()
        with patch("workbench.session_runtime.bind_engineering_workdir", return_value=str(other)):
            with self.assertRaisesRegex(ConflictError, "bound directory"):
                self.runtime.continue_session(completed["session_id"], user_input="Second turn")
        self.assertEqual(self.model_launches, [])
        self.assertEqual(self.runtime.get_session(completed["session_id"])["turn"], 1)

        self.project.rmdir()
        with self.assertRaisesRegex(ValueError, "requires an explicit absolute workdir"):
            self.runtime.continue_session(completed["session_id"], user_input="Second turn")
        self.assertEqual(self.model_launches, [])
        self.assertEqual(self.runtime.get_session(completed["session_id"])["turn"], 1)

    def test_huge_verifier_failure_log_is_bounded_and_still_reaches_review_code(self):
        self.store.update_tool_settings({"verification_mode": "live"})
        huge_failure = ("HEADER-FAILURE\n" + ("x" * 130_000) + "\nTAIL-ASSERTION-ERROR")

        def run_huge_failure(argv, **_options):
            suite = argv[argv.index("-m") + 1]
            if suite == "unittest":
                return subprocess.CompletedProcess(argv, 1, "", huge_failure)
            return subprocess.CompletedProcess(argv, 0, "1 passed", "")

        plugins = ToolPluginRegistry(self.store, self.registry, runner=run_huge_failure)
        self.runtime = SessionRuntime(self.store, self.registry, adapter_registry=self, tool_plugins=plugins)
        pending = self.start_at_gate(workdir=self.project)
        completed = self.decide(pending, "approve")
        self.assertEqual(completed["status"], "completed")
        self.assert_model_launches(MODEL_NODES)
        self.assertEqual(completed["output"]["status"], "failed")
        self.assertFalse(completed["output"]["verification_passed"])
        unittest_receipt = completed["output"]["verification"]["commands"][0]
        self.assertTrue(unittest_receipt["output_truncated"])
        self.assertEqual(unittest_receipt["returncode"], 1)
        self.assertIn("HEADER-FAILURE", unittest_receipt["stderr"])
        self.assertIn("TAIL-ASSERTION-ERROR", unittest_receipt["stderr"])


if __name__ == "__main__":
    unittest.main()
