import json
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from workbench.adapters import AdapterRegistry
from workbench.tool_plugins import ToolPluginRegistry
from workbench.workflow_v3 import WorkflowNodeExecutionError, WorkflowV3Executor, compile_intent_to_v3


class FixtureRegistry:
    def __init__(self, provider="codex_cli"):
        self.provider = provider

    def resolve_role(self, role, **_options):
        card = {"id": "fixture", "provider": self.provider, "model_id": "fixture", "executable": "unused"}
        return {
            "role": role, "card_id": card["id"], "provider": card["provider"], "model_id": card["model_id"],
            "effort": "high", "source": "fixture", "timeout_s": 1500, "card": card,
        }

    def redact_secrets(self, value, **_options):
        return value


def workflow(*steps, schedule=None):
    intent = {"name": "Recovery", "goal": "Exercise recovery telemetry", "steps": list(steps)}
    if schedule is not None:
        intent["schedule"] = schedule
    return compile_intent_to_v3(intent)


def model(node_id="review", **settings):
    return {"id": node_id, "kind": "model", "role": "executor", **settings}


class V3RecoveryTest(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        clock = SimpleNamespace(monotonic=lambda: self.now, sleep=self.advance_clock)
        for module in ("workbench.workflow_v3", "workbench.adapters", "workbench.tool_plugins"):
            time_patch = patch(f"{module}.time", clock)
            time_patch.start()
            self.addCleanup(time_patch.stop)
        self.events = []

    def advance_clock(self, seconds):
        self.now += seconds

    def executor(self, invoke):
        return WorkflowV3Executor(
            FixtureRegistry(), adapter_registry=SimpleNamespace(invoke=invoke), on_node_event=self.events.append,
        )

    def test_round_deadline_includes_prompt_setup_and_prevents_next_launch(self):
        calls = []

        def invoke(_card, _prompt, **options):
            calls.append((self.now, options))
            self.now += 4
            return {"output_text": "first reply"}

        executor = self.executor(invoke)
        prompt_builder = executor._model_prompt

        def build_prompt(*args):
            self.now += 2
            return prompt_builder(*args)

        flow = workflow(model("first"), model("second"), schedule={"turn_timeout_s": 7})
        with patch.object(executor, "_model_prompt", side_effect=build_prompt):
            with self.assertRaisesRegex(WorkflowNodeExecutionError, "deadline") as failure:
                executor.run(flow, "input")

        self.assertEqual(len(calls), 1)
        call_time, options = calls[0]
        self.assertEqual(call_time, 102.0)
        self.assertEqual(options["deadline"], 107.0)
        self.assertEqual(options["timeout_s"], 5)
        self.assertEqual(failure.exception.node_id, "second")
        self.assertEqual(self.events[-1]["status"], "failed")

    def test_recovery_callbacks_and_terminal_report_use_one_metric_and_cumulative_usage(self):
        call = {}

        def invoke(_card, _prompt, **options):
            call.update(options)
            options["on_usage"]({"input_tokens": 3, "output_tokens": 1})
            options["on_recovery"]({"event": "retry_scheduled", "provider": "codex_cli", "attempt": 2})
            options["on_usage"]({"input_tokens": 8, "output_tokens": 2})
            self.now += 4
            return {"output_text": "reply", "usage": {"input_tokens": 8, "output_tokens": 2}}

        result = self.executor(invoke).run(workflow(model()), "input")
        self.assertEqual(result["output"], "reply")
        self.assertEqual(call["sandbox_mode"], "read-only")
        self.assertEqual(call["deadline"], 1600.0)
        node_trace = [entry for entry in result["trace"] if entry["node_id"] == "review"]
        self.assertEqual([entry["event"] for entry in node_trace], ["recovery", "completed"])
        metric_id = node_trace[-1]["metric_id"]
        self.assertEqual({entry["metric_id"] for entry in node_trace}, {metric_id})
        self.assertEqual({event["id"] for event in self.events}, {metric_id})
        self.assertEqual({event["created_at"] for event in self.events}, {node_trace[-1]["started_at"]})
        self.assertEqual(node_trace[-1]["usage"]["total_tokens"], 10)
        self.assertEqual(self.events[-1]["total_tokens"], 10)
        self.assertEqual([event["status"] for event in self.events].count("completed"), 1)
        event_count = len(self.events)
        call["on_usage"]({"input_tokens": 100})
        self.assertEqual(len(self.events), event_count)

    def test_write_failure_retains_partial_usage_and_old_adapter_signature(self):
        def invoke(_card, _prompt, *, effort, timeout_s, sandbox_mode, workdir, node_id,
                   on_usage, resume_conversation_id):
            self.assertEqual(sandbox_mode, "workspace-write")
            self.assertEqual(timeout_s, 30)
            on_usage({"input_tokens": 5, "output_tokens": 1})
            error = RuntimeError("interrupted")
            error.usage = {"input_tokens": 8, "output_tokens": 3}
            raise error

        flow = workflow(model(capability_preset="workspace_edit", timeout_s_override=30))
        with self.assertRaisesRegex(WorkflowNodeExecutionError, "interrupted") as failure:
            self.executor(invoke).run(flow, "input")

        terminal = failure.exception.trace[-1]
        self.assertEqual(terminal["event"], "failed")
        self.assertEqual(terminal["usage"]["total_tokens"], 11)
        self.assertEqual([event["status"] for event in self.events], ["running", "running", "failed"])
        self.assertEqual(self.events[-1]["total_tokens"], 11)
        self.assertEqual(self.events[-1]["id"], terminal["metric_id"])

    def test_active_node_preserves_partial_usage_at_round_deadline(self):
        launches = []
        stdout = json.dumps({"type": "turn.completed", "usage": {"input_tokens": 12, "output_tokens": 3}})

        def process(argv, *, timeout):
            launches.append(timeout)
            self.now += timeout
            raise TimeoutExpired(argv, timeout, output=stdout)

        executor = WorkflowV3Executor(
            FixtureRegistry(), adapter_registry=AdapterRegistry(process_runner=process), on_node_event=self.events.append,
        )
        flow = workflow(model(), schedule={"turn_timeout_s": 7})
        with self.assertRaises(WorkflowNodeExecutionError) as failure:
            executor.run(flow, "input")

        self.assertEqual(launches, [7])
        terminal = failure.exception.trace[-1]
        self.assertEqual(terminal["event"], "failed")
        self.assertEqual(terminal["usage"]["total_tokens"], 15)
        self.assertEqual(terminal["latency_ms"], 7000)
        self.assertEqual([event["status"] for event in self.events].count("failed"), 1)
        self.assertEqual(self.events[-1]["total_tokens"], 15)

    def test_explicit_round_call_budget_counts_provider_recovery_attempts(self):
        launches = []
        success = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "reply"}})

        class ProbedRegistry(FixtureRegistry):
            def resolve_role(self, role, **_options):
                resolved = super().resolve_role(role, **_options)
                resolved["card"]["base_url"] = "https://fixture.invalid/health"
                return resolved

        def process(argv, *, node_id):
            launches.append(node_id)
            if len(launches) == 1:
                return 1, "", "connection reset"
            return 0, success, ""

        executor = WorkflowV3Executor(ProbedRegistry(), adapter_registry=AdapterRegistry(process_runner=process))
        flow = workflow(model("first"), model("second"), schedule={"max_calls_per_turn": 2})
        with patch("workbench.adapters._http_exchange", return_value={}):
            with self.assertRaisesRegex(WorkflowNodeExecutionError, "max_calls_per_turn") as failure:
                executor.run(flow, "input")
        self.assertEqual(failure.exception.node_id, "second")
        self.assertEqual(launches, ["first", "first"])

        launches.clear()
        limited = workflow(model(max_retries_override=0), schedule={"default_max_retries": 2})
        with self.assertRaises(WorkflowNodeExecutionError):
            executor.run(limited, "input")
        self.assertEqual(launches, ["review"])

    def test_round_call_budget_persists_across_human_gate_and_blocked_node_not_counted(self):
        from workbench.telemetry import summarize_trace_usage
        launches = []

        def invoke(_card, _prompt, *, node_id, before_attempt=None, **_options):
            if before_attempt is not None:
                before_attempt()
            launches.append(node_id)
            return {"output_text": "ok", "usage": {"total_tokens": 5}}

        gate = {"id": "gate", "kind": "human_gate", "prompt": "Approve?"}
        flow = workflow(model("first"), gate, model("second"), schedule={"max_calls_per_turn": 1})
        executor = self.executor(invoke)
        paused = executor.run(flow, "input")
        self.assertEqual(paused["status"], "awaiting_human")
        self.assertEqual(launches, ["first"])
        with self.assertRaisesRegex(WorkflowNodeExecutionError, "max_calls_per_turn") as failure:
            executor.resume(flow, paused["checkpoint"], decision="approve", checkpoint_id=paused["checkpoint_id"])
        self.assertEqual(launches, ["first"])
        summary = summarize_trace_usage(failure.exception.trace)
        self.assertEqual(summary["calls"], 1)
        self.assertEqual(summary["total_tokens"], 5)

    def test_gate_freezes_one_second_and_tool_processes_share_that_budget(self):
        launches = []

        def plan(_node, _resolved, _prompt, _context):
            self.advance_clock(9)
            return "plan"

        def run_process(argv, **options):
            suite = argv[argv.index("-m") + 1]
            launches.append((suite, options["timeout"]))
            self.advance_clock(0.75 if suite == "unittest" else 0.25)
            return CompletedProcess(argv, 0, "ok", "")

        store = SimpleNamespace(get_tool_settings=lambda: {"verification_mode": "live"})
        plugins = ToolPluginRegistry(store, FixtureRegistry(), runner=run_process)
        self.enterContext(patch.object(plugins, "_redactor", return_value=lambda value: value))
        executor = WorkflowV3Executor(FixtureRegistry(), model_runner=plan, tool_plugins=plugins)
        gate = {"id": "gate", "kind": "human_gate", "prompt": "Approve?"}
        verifier = {"id": "verify", "kind": "tool", "tool_name": "run_verifier", "capability_preset": "local_tool_access"}
        flow = workflow(model("plan"), gate, verifier, {**verifier, "id": "late"},
                        schedule={"turn_timeout_s": 10})
        next(node for node in flow["nodes"] if node["id"] == "verify")["config"]["verification_commands"] = [
            "unittest", "pytest",
        ]
        paused = executor.run(flow, "input", workdir=str(Path.cwd()))
        checkpoint = json.loads(json.dumps(paused["checkpoint"]))
        self.assertEqual(checkpoint["remaining_turn_budget_s"], 1)
        self.advance_clock(4_000)
        with self.assertRaisesRegex(WorkflowNodeExecutionError, "Tool deadline") as failure:
            executor.resume(flow, checkpoint)
        self.assertEqual(failure.exception.node_id, "late")
        self.assertEqual(launches, [("unittest", 1), ("pytest", 0.25)])
        self.assertEqual(failure.exception.checkpoint["remaining_turn_budget_s"], 0)
        self.assertEqual(executor.run(flow, "fresh turn", workdir=str(Path.cwd()))["checkpoint"][
            "remaining_turn_budget_s"], 1)

    def test_legacy_checkpoint_resumes_with_default_allowance_and_custom_tool_signature(self):
        gate = {"id": "gate", "kind": "human_gate", "prompt": "Approve?"}
        verifier = {"id": "verify", "kind": "tool", "tool_name": "run_verifier"}
        flow = workflow(model("first"), gate, verifier, model("second"), schedule={"turn_timeout_s": 10})
        launches = []

        def invoke(_card, _prompt, *, node_id, timeout_s, **_options):
            if node_id == "first":
                self.advance_clock(9)
            else:
                launches.append((node_id, timeout_s))
            return {"output_text": "ok"}

        def run_tool(node, name, payload, capabilities):
            launches.append((node["id"], name))
            self.advance_clock(2)
            return {"passed": True}

        executor = WorkflowV3Executor(FixtureRegistry(), adapter_registry=SimpleNamespace(invoke=invoke),
                                      tool_runner=run_tool)
        paused = executor.run(flow, "input")
        self.advance_clock(500)
        with self.assertRaisesRegex(WorkflowNodeExecutionError, "Model deadline") as failure:
            executor.resume(flow, paused["checkpoint"])
        self.assertEqual(failure.exception.node_id, "second")
        self.assertEqual(launches, [("verify", "run_verifier")])

        legacy = {key: value for key, value in paused["checkpoint"].items() if key != "remaining_turn_budget_s"}
        launches.clear()
        self.assertEqual(executor.resume(flow, legacy)["status"], "completed")
        self.assertEqual(launches, [("verify", "run_verifier"), ("second", 8)])

    def test_agy_uses_its_own_effective_permissions(self):
        permissions = []

        def invoke(card, _prompt, *, sandbox_mode, **_options):
            permissions.append((card["agy_mode"], sandbox_mode))
            return {"output_text": "reply"}

        executor = WorkflowV3Executor(FixtureRegistry("agy_cli"), adapter_registry=SimpleNamespace(invoke=invoke))
        executor.run(workflow(model(capability_preset="workspace_edit", agy_mode="plan")), "input")
        executor.run(workflow(model(capability_preset="workspace_edit", sandbox_mode="read-only")), "input")
        self.assertEqual(permissions, [("plan", "read-only"), ("accept-edits", "workspace-write")])

    def test_real_tool_subprocess_kills_pipe_inheriting_grandchild_at_deadline(self):
        import subprocess as real_subprocess
        import sys
        import time as real_time
        from workbench.tool_plugins import _run_bounded_subprocess

        grandchild = "import time; time.sleep(2.5)"
        parent = (
            "import subprocess, sys, time; "
            f"subprocess.Popen([sys.executable, '-I', '-B', '-c', {grandchild!r}]); "
            "time.sleep(2.5)"
        )
        started = real_time.monotonic()
        with (
            patch("workbench.tool_plugins.time", real_time),
            patch("workbench.adapters.time", real_time),
            self.assertRaises(real_subprocess.TimeoutExpired),
        ):
            _run_bounded_subprocess(
                [sys.executable, "-I", "-B", "-c", parent],
                cwd=str(Path.cwd()),
                timeout=0.5,
                deadline=started + 0.5,
            )
        elapsed = real_time.monotonic() - started
        self.assertLess(elapsed, 1.5)

    def test_paper_gate_preflight_respects_remaining_turn_budget(self):
        import subprocess as real_subprocess
        from tempfile import TemporaryDirectory

        seen_timeouts = []

        def fake_run(argv, **kwargs):
            seen_timeouts.append(kwargs["timeout"])
            return real_subprocess.CompletedProcess(argv, 0, b'{"ok": true}', b"")

        with TemporaryDirectory() as tmpdir:
            gate = {
                "id": "gate_author", "type": "human_gate", "label": "Approve",
                "config": {"prompt": "Approve?", "paper_local_rework": {"router": "route", "target": "rework"}},
            }
            flow = {
                "format_version": 3, "name": "Paper budget", "goal": "Check preflight deadline",
                "schedule": {"turn_timeout_s": 300},
                "nodes": [
                    {"id": "input", "type": "user_input", "label": "Input", "config": {}},
                    gate,
                    {"id": "output", "type": "final_output", "label": "Output", "config": {}},
                ],
                "edges": [
                    {"id": "e1", "source": "input", "target": "gate_author"},
                    {"id": "e2", "source": "gate_author", "target": "output"},
                ],
            }
            checkpoint = {
                "version": 1, "workdir": tmpdir, "remaining_turn_budget_s": 1,
                "awaiting_gate": {"node_id": "gate_author", "checkpoint_id": "cp1", "preview": {"mode": "section_merge"}},
            }
            with patch("workbench.workflow_v3.subprocess.run", side_effect=fake_run):
                WorkflowV3Executor.validate_paper_gate(flow, checkpoint, decision="approve", user_input="ok")
        self.assertEqual(len(seen_timeouts), 1)
        self.assertLessEqual(seen_timeouts[0], 1.0)
        self.assertGreater(seen_timeouts[0], 0.0)


if __name__ == "__main__":
    unittest.main()
