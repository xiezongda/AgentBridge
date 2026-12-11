from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mcp_server import GlobalMCPServer
from run_flow import run_cli
from workbench.registry_sync import SharedRegistryBridge
from workbench.session_runtime import SessionRuntime
from workbench.storage import WorkbenchStore
from workbench.workflow_v3 import compile_intent_to_v3


class WorkflowAdapter:
    def __init__(self):
        self.failed_node = "build"
        self.calls = []

    def invoke(self, _card, _prompt, *, node_id, workdir, **_options):
        self.calls.append((node_id, workdir))
        if node_id == self.failed_node:
            raise RuntimeError("Fixture model failed.")
        return {"output_text": f"{node_id} succeeded"}


class SessionFailureReceiptsTests(unittest.TestCase):
    def setUp(self):
        repo = Path(__file__).resolve().parents[1]
        self.root = Path(self.enterContext(TemporaryDirectory(dir=repo)))
        self.registry = SharedRegistryBridge(self.root / "registry.json")
        self.store = WorkbenchStore(":memory:", registry=self.registry)
        self.addCleanup(self.store.close)
        self.adapter = WorkflowAdapter()
        runtime = SessionRuntime(self.store, self.registry, adapter_registry=self.adapter)
        self.mcp = GlobalMCPServer(runtime, self.registry)

    def save_flow(self, *, max_calls=3, bound=False, **schedule):
        steps = [
            {"id": "plan", "kind": "model", "card_id": "sol"},
            {"id": "build", "kind": "model", "card_id": "sol"},
        ]
        if bound:
            steps.insert(1, {"id": "gate", "kind": "human_gate", "prompt": "Build this plan?"})
            steps[-1].update(capability_preset="workspace_edit", requires_gates=["gate"])
        workflow = compile_intent_to_v3({
            "name": "Failure receipt fixture", "goal": "Persist executable failure details.",
            "steps": steps, "schedule": {"max_calls_per_turn": max_calls, **schedule},
        })
        if bound:
            workflow.update(require_explicit_workdir=True, workspace={"workdir": str(self.root)})
        return self.store.create_template({"name": workflow["name"], "workflow": workflow})["id"]

    def cli(self, *args):
        output, errors = StringIO(), StringIO()
        with (
            redirect_stdout(output), redirect_stderr(errors),
            patch("run_flow.WorkbenchStore", return_value=self.store),
            patch.object(self.store, "close"),
        ):
            code = run_cli([
                "--db", ":memory:", "--registry", str(self.registry.path), *args,
            ], adapter_registry=self.adapter)
        return code, output.getvalue(), errors.getvalue()

    def call(self, name, **arguments):
        response = self.mcp.handle_request({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        })
        result = response["result"]
        self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])
        return result["isError"], result["structuredContent"]

    def assert_first_failure(self, receipt, *, can_retry):
        session_id = receipt["session_id"]
        self.assertEqual(receipt, {
            "error": "Fixture model failed.",
            "session_id": session_id,
            "failed_node_id": "build",
            "can_retry": can_retry,
        })
        error, saved = self.call("get_session", session_id=session_id)
        self.assertFalse(error)
        self.assertEqual(saved["status"], "failed")
        self.assertEqual(saved["failed_node"]["node_id"], "build")
        self.assertEqual(saved["can_retry"], can_retry)
        return session_id

    def test_cli_receipt_can_retry_first_failed_node_without_replanning(self):
        code, output, errors = self.cli("--v3-start", self.save_flow(), "--prompt", "Build")
        self.assertEqual((code, errors), (1, ""))
        session_id = self.assert_first_failure(json.loads(output), can_retry=True)

        self.adapter.failed_node = None
        code, output, errors = self.cli("--v3-retry", session_id)
        self.assertEqual((code, errors), (0, ""))
        retried = json.loads(output)
        self.assertEqual(retried["session_id"], session_id)
        self.assertEqual(retried["status"], "completed")
        self.assertEqual([node_id for node_id, _ in self.adapter.calls], ["plan", "build", "build"])

    def test_mcp_receipt_marks_exhausted_call_budget_and_preserves_failure(self):
        error, receipt = self.call("run_flow", flow_id=self.save_flow(max_calls=2), user_input="Build")
        self.assertTrue(error)
        session_id = self.assert_first_failure(receipt, can_retry=False)
        failed = self.store.get_v3_session(session_id)

        error, rejected = self.call("retry_flow", session_id=session_id)
        self.assertTrue(error)
        self.assertEqual(rejected, {"error": "Model call budget exhausted (max_calls_per_turn)."})
        self.assertEqual(self.store.get_v3_session(session_id), failed)
        self.assertEqual([node_id for node_id, _ in self.adapter.calls], ["plan", "build"])

    def test_cli_input_error_does_not_have_an_execution_receipt(self):
        code, output, errors = self.cli("--v3-start", self.save_flow())
        self.assertEqual((code, output), (2, ""))
        self.assertIn("Missing prompt", errors)
        self.assertEqual(self.store.list_v3_sessions(), [])
        self.assertEqual(self.adapter.calls, [])

    def test_seeded_engineering_id_starts_through_cli_and_mcp(self):
        flow_id = "engineering_build_astra_first_flow"
        code, output, errors = self.cli("--v3-start", flow_id, "--prompt", "Build", "--workdir", str(self.root))
        self.assertEqual((code, errors), (0, ""))
        cli_session = json.loads(output)
        error, mcp_session = self.call("run_flow", flow_id=flow_id, user_input="Build", workdir=str(self.root))
        self.assertFalse(error)
        for session in (cli_session, mcp_session):
            self.assertEqual(session["flow_id"], flow_id)
            self.assertEqual(session["gate_id"], "gate_confirm_scope")
            self.assertEqual(session["preview"]["workdir"], str(self.root.resolve()))
        self.assertEqual([node_id for node_id, _ in self.adapter.calls], ["astra_assess_plan", "plan_engineering"] * 2)

    def test_retry_cannot_reset_exhausted_turn_time_budget(self):
        clock = SimpleNamespace(now=100.0)
        clock.monotonic = lambda: clock.now
        invoke = self.adapter.invoke

        def late_failure(card, prompt, *, node_id, workdir, **options):
            if node_id == "build":
                clock.now += 2
            return invoke(card, prompt, node_id=node_id, workdir=workdir, **options)

        flow_id = self.save_flow(turn_timeout_s=2)
        with patch("workbench.workflow_v3.time", clock), patch.object(self.adapter, "invoke", late_failure):
            error, receipt = self.call("run_flow", flow_id=flow_id, user_input="Build")
            self.assertTrue(error)
            session_id = self.assert_first_failure(receipt, can_retry=False)
        code, output, errors = self.cli("--v3-retry", session_id)
        self.assertEqual((code, output), (2, ""))
        self.assertIn("Turn time budget exhausted (turn_timeout_s)", errors)
        self.assertEqual([node_id for node_id, _ in self.adapter.calls], ["plan", "build"])

    def test_bound_flow_requires_explicit_directory_and_reuses_it_at_approval(self):
        flow_id = self.save_flow(bound=True)
        for workdir in (None, ".", str(self.root / "missing"), str(Path(__file__).resolve())):
            with self.subTest(workdir=workdir):
                flags = [] if workdir is None else ["--workdir", workdir]
                code, output, errors = self.cli("--v3-start", flow_id, "--prompt", "Build", *flags)
                self.assertEqual((code, output), (2, ""))
                self.assertIn("requires an explicit absolute workdir", errors)
        self.assertEqual(self.store.list_v3_sessions(), [])
        self.assertEqual(self.adapter.calls, [])

        project = self.root / "project"
        project.mkdir()
        error, paused = self.call("run_flow", flow_id=flow_id, user_input="Build", workdir=str(project))
        self.assertFalse(error)
        self.assertEqual(paused["checkpoint"]["workdir"], str(project.resolve()))
        code, output, errors = self.cli("--v3-resume", paused["session_id"], "--workdir", ".")
        self.assertEqual((code, output), (2, ""))
        self.assertIn("uses its bound workdir", errors)
        self.adapter.failed_node = None
        error, completed = self.call("resume_flow", session_id=paused["session_id"],
                                     checkpoint_id=paused["checkpoint_id"], decision="approve")
        self.assertFalse(error)
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(self.adapter.calls, [("plan", str(project.resolve())), ("build", str(project.resolve()))])

    def test_retry_preserves_failed_session_if_bound_directory_is_missing(self):
        project = self.root / "project"
        project.mkdir()
        error, paused = self.call("run_flow", flow_id=self.save_flow(bound=True), user_input="Build",
                                  workdir=str(project))
        self.assertFalse(error)
        error, receipt = self.call("resume_flow", session_id=paused["session_id"],
                                   checkpoint_id=paused["checkpoint_id"], decision="approve")
        self.assertTrue(error)
        session_id = self.assert_first_failure(receipt, can_retry=True)
        failed = self.store.get_v3_session(session_id)

        project.rmdir()
        error, rejected = self.call("retry_flow", session_id=session_id)
        self.assertTrue(error)
        self.assertIn("requires an explicit absolute workdir", rejected["error"])
        self.assertEqual(self.store.get_v3_session(session_id), failed)
        self.assertEqual([node_id for node_id, _ in self.adapter.calls], ["plan", "build"])


if __name__ == "__main__":
    unittest.main()
