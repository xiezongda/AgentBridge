"""Exercise the Astra-Neon dual-audit research workflow through the V3 runtime."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from workbench.registry_sync import SharedRegistryBridge
from workbench.session_runtime import SessionRuntime
from workbench.storage import WorkbenchStore
from workbench.tool_plugins import ToolPluginRegistry
from workbench.workflow_v3 import WorkflowNodeExecutionError, WorkflowV3Executor, validate_workflow_v3


FLOW_ID = "research_project_dual_audit_flow"
LEGACY_FLOW_ID = "research_project_flow"
PLAN_NODES = ["astra_hypothesis_design", "neon_counter_audit_and_plan", "astra_reconcile_plan"]
ALL_MODEL_NODES = [*PLAN_NODES, "implement_simulation", "astra_claim_audit", "neon_cross_check_audit"]


def _default_outputs():
    return {
        "astra_hypothesis_design": "Hypothesis H1: Y segregates to the 3YSZ surface; falsification criterion DeltaE > 0.",
        "neon_counter_audit_and_plan": "Counter-audit: verified indices; challenge 1: fix dipole/stoichiometry; plan ready.",
        "astra_reconcile_plan": "Accepted challenge 1; reconciled protocol locked with matched parent slabs.",
        "implement_simulation": "Executed minimal reproducible calculation and saved receipts.",
        "astra_claim_audit": json.dumps({
            "ok": True,
            "verdict": "SUPPORTED",
            "feedback": "Verified against locked acceptance thresholds.",
        }, ensure_ascii=False),
        "neon_cross_check_audit": json.dumps({
            "ok": True,
            "astra_ok": True,
            "neon_ok": True,
            "agrees_with_astra": True,
            "feedback": "Independent receipt cross-check agrees with Astra.",
        }, ensure_ascii=False),
    }


class DualAuditResearchFlowTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.project = self.directory / "research_project"
        self.project.mkdir()
        self.template = json.loads((ROOT / "templates" / f"{FLOW_ID}.json").read_text(encoding="utf-8"))
        self.workflow = validate_workflow_v3(self.template["workflow"])
        self.store = WorkbenchStore(self.directory / "workbench.sqlite3")
        self.addCleanup(self.store.close)
        self.registry = SharedRegistryBridge(self.directory / "registry.json")
        self.store.update_tool_settings({"verification_mode": "demo"})
        self.model_outputs = _default_outputs()
        self.model_launches = []
        self.verifier_launches = []
        plugins = ToolPluginRegistry(self.store, self.registry, runner=self.run_verifier_process)
        self.runtime = SessionRuntime(self.store, self.registry, adapter_registry=self, tool_plugins=plugins)

    def invoke(self, card, prompt, **options):
        self.model_launches.append({"card": card, "prompt": prompt, **options})
        return {"output_text": self.model_outputs[options["node_id"]]}

    def run_verifier_process(self, argv, **options):
        self.verifier_launches.append((argv, options))
        return subprocess.run(argv, **options)

    def _create_verifier_test(self, *, passing: bool = True):
        tests_dir = self.project / "tests"
        tests_dir.mkdir(exist_ok=True)
        assertion = "self.assertTrue(True)" if passing else "self.assertTrue(False)"
        (tests_dir / "test_smoke.py").write_text(
            f"import unittest\n\nclass Smoke(unittest.TestCase):\n    def test_ok(self):\n        {assertion}\n",
            encoding="utf-8",
        )

    def test_seeded_in_research_group_and_preserves_legacy_research_flow(self):
        flows = {item["id"]: item for item in self.runtime.list_flows()}
        self.assertIn(FLOW_ID, flows)
        self.assertIn(LEGACY_FLOW_ID, flows)
        groups = {row["id"]: row["name"] for row in self.store.list_flow_groups()}
        self.assertEqual([groups[gid] for gid in flows[FLOW_ID]["group_ids"]], ["科研课题"])
        self.assertEqual(flows[FLOW_ID]["workflow"]["schedule"]["turn_timeout_s"], 14400)
        self.assertEqual(flows[FLOW_ID]["workflow"]["schedule"]["max_context_chars"], 120000)
        self.assertIs(flows[FLOW_ID]["workflow"]["schedule"]["fail_on_compaction"], True)

    def test_full_dual_audit_happy_path_with_live_verifier(self):
        self.store.update_tool_settings({"verification_mode": "live"})
        self._create_verifier_test(passing=True)

        request = "Design and verify Y surface segregation benchmark in 3YSZ."
        pending_lock = self.runtime.start_session(FLOW_ID, request, workdir=self.project)
        self.assertEqual(pending_lock["status"], "awaiting_human")
        self.assertEqual(pending_lock["gate_id"], "gate_lock_hypothesis")
        self.assertEqual([c["node_id"] for c in self.model_launches], PLAN_NODES)
        self.assertEqual([c["card"]["id"] for c in self.model_launches], ["astra", "neon", "astra"])
        self.assertEqual([c["effort"] for c in self.model_launches], ["ultra", "high", "ultra"])
        self.assertEqual([c["sandbox_mode"] for c in self.model_launches], ["read-only"] * 3)
        self.assertEqual(pending_lock["preview"]["workdir"], str(self.project))
        plan_preview = pending_lock["preview"]["plan"]
        self.assertEqual(plan_preview["astra_initial"], self.model_outputs["astra_hypothesis_design"])
        self.assertEqual(plan_preview["neon_counter_audit"], self.model_outputs["neon_counter_audit_and_plan"])
        self.assertEqual(plan_preview["reconciled_plan"], self.model_outputs["astra_reconcile_plan"])
        self.assertEqual(self.verifier_launches, [])

        pending_release = self.runtime.resume_session(
            pending_lock["session_id"], checkpoint_id=pending_lock["checkpoint_id"], decision="approve",
        )
        self.assertEqual(pending_release["status"], "awaiting_human")
        self.assertEqual(pending_release["gate_id"], "gate_confirm_release")
        self.assertEqual([c["node_id"] for c in self.model_launches], ALL_MODEL_NODES)
        self.assertEqual(
            [c["card"]["id"] for c in self.model_launches],
            ["astra", "neon", "astra", "sol", "astra", "neon"],
        )
        self.assertEqual(
            [c["effort"] for c in self.model_launches],
            ["ultra", "high", "ultra", "ultra", "ultra", "high"],
        )
        self.assertEqual(
            [c["sandbox_mode"] for c in self.model_launches],
            ["read-only", "read-only", "read-only", "workspace-write", "read-only", "read-only"],
        )
        self.assertEqual(len(self.verifier_launches), 1)
        release_preview = pending_release["preview"]["plan"]
        self.assertIn("astra_audit", release_preview)
        self.assertIn("neon_cross_check", release_preview)
        self.assertTrue(release_preview["verification"]["passed"])

        done = self.runtime.resume_session(
            pending_release["session_id"], checkpoint_id=pending_release["checkpoint_id"], decision="approve",
        )
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["output"]["status"], "passed")
        self.assertIs(done["output"]["verification_passed"], True)
        self.assertIs(done["output"]["demo_only"], False)

    def test_neon_cross_check_dissent_blocks_release_even_if_astra_ok(self):
        self.store.update_tool_settings({"verification_mode": "live"})
        self._create_verifier_test(passing=True)
        self.model_outputs["neon_cross_check_audit"] = json.dumps({
            "ok": False,
            "astra_ok": True,
            "neon_ok": False,
            "agrees_with_astra": False,
            "feedback": "Detected dipole mismatch in slab receipt; do not release yet.",
        }, ensure_ascii=False)

        pending_lock = self.runtime.start_session(FLOW_ID, "Audit dissent test.", workdir=self.project)
        result = self.runtime.resume_session(
            pending_lock["session_id"], checkpoint_id=pending_lock["checkpoint_id"], decision="approve",
        )
        self.assertEqual(result["status"], "completed")
        self.assertNotEqual(result.get("gate_id"), "gate_confirm_release")
        self.assertIn("dipole mismatch", json.dumps(result["output"], ensure_ascii=False))

    def test_failed_live_verifier_blocks_release_even_if_both_models_ok(self):
        self.store.update_tool_settings({"verification_mode": "live"})
        self._create_verifier_test(passing=False)

        pending_lock = self.runtime.start_session(FLOW_ID, "Failed verifier test.", workdir=self.project)
        result = self.runtime.resume_session(
            pending_lock["session_id"], checkpoint_id=pending_lock["checkpoint_id"], decision="approve",
        )
        self.assertEqual(result["status"], "completed")
        self.assertNotEqual(result.get("gate_id"), "gate_confirm_release")
        self.assertIs(result["output"]["ok"], False)
        self.assertIs(result["output"]["verification"]["passed"], False)

    def test_demo_verifier_cannot_produce_passed_final_output(self):
        pending_lock = self.runtime.start_session(FLOW_ID, "Demo mode guard test.", workdir=self.project)
        pending_release = self.runtime.resume_session(
            pending_lock["session_id"], checkpoint_id=pending_lock["checkpoint_id"], decision="approve",
        )
        self.assertEqual(self.verifier_launches, [])
        if pending_release["status"] == "awaiting_human":
            done = self.runtime.resume_session(
                pending_release["session_id"], checkpoint_id=pending_release["checkpoint_id"], decision="approve",
            )
            self.assertEqual(done["status"], "completed")
            self.assertEqual(done["output"]["status"], "demo_only")
            self.assertIs(done["output"]["verification_passed"], False)
            self.assertIs(done["output"]["demo_only"], True)
        else:
            self.assertEqual(pending_release["status"], "completed")
            self.assertIs(pending_release["output"]["ok"], False)

    def test_reject_lock_gate_stops_before_sol(self):
        pending_lock = self.runtime.start_session(FLOW_ID, "Reject before Sol.", workdir=self.project)
        result = self.runtime.resume_session(
            pending_lock["session_id"], checkpoint_id=pending_lock["checkpoint_id"], decision="reject",
        )
        self.assertEqual(result["status"], "rejected")
        self.assertEqual([c["node_id"] for c in self.model_launches], PLAN_NODES)
        self.assertEqual(self.verifier_launches, [])

    def test_requires_explicit_workdir_and_enforces_no_compaction(self):
        with self.assertRaisesRegex(ValueError, "workdir"):
            self.runtime.start_session(FLOW_ID, "No workdir provided.", workdir=None)
        executor = WorkflowV3Executor(self.registry, adapter_registry=self)
        oversize = "X" * (self.workflow["schedule"]["max_context_chars"] + 1)
        with self.assertRaisesRegex(WorkflowNodeExecutionError, "prompt budget"):
            executor.run(self.workflow, oversize, flow_id=FLOW_ID, workdir=self.project)


if __name__ == "__main__":
    unittest.main()
