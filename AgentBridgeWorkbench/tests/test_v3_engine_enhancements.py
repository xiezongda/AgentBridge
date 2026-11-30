import json
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from subprocess import list2cmdline
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from workbench.adapters import AdapterRegistry, build_agy_command
from workbench.registry_sync import SharedRegistryBridge
from workbench.session_runtime import SessionRuntime
from workbench.storage import ConflictError, WorkbenchStore
from workbench.workflow_v3 import WorkflowNodeExecutionError, WorkflowV3Executor, _structured, validate_workflow_v3


def _node(node_id, kind, **config):
    return {"id": node_id, "type": kind, "config": config}


def _workflow(*nodes, **schedule):
    nodes = [_node("input", "user_input"), *nodes, _node("final", "final_output")]
    return {
        "format_version": 3,
        "schedule": schedule,
        "nodes": nodes,
        "edges": [{"source": left["id"], "target": right["id"]} for left, right in zip(nodes, nodes[1:])],
    }


def _flow(nodes, edges, **schedule):
    return {
        "format_version": 3,
        "nodes": nodes,
        "edges": [{"source": source, "target": target} for source, target in edges],
        "schedule": schedule,
    }


class V3EngineEnhancementTests(unittest.TestCase):
    def setUp(self):
        self.tmp_path = Path(self.enterContext(TemporaryDirectory())).resolve()

    def _session_services(self):
        store = WorkbenchStore(self.tmp_path / "workbench.sqlite3")
        self.addCleanup(store.close)
        registry = SharedRegistryBridge(self.tmp_path / "registry.json")
        return store, registry

    def _check_opt_in_config_is_validated(self, field, value):
        with self.assertRaisesRegex(ValueError, field):
            validate_workflow_v3(_workflow(_node("model", "model", card_id="sol", **{field: value})))

    def test_rejects_null_thread_context_flag(self):
        self._check_opt_in_config_is_validated("include_thread_context", None)

    def test_rejects_integer_wrapped_json_flag(self):
        self._check_opt_in_config_is_validated("parse_wrapped_json", 1)

    def test_rejects_string_card_validation_flag(self):
        self._check_opt_in_config_is_validated("validate_resolved_card", "true")

    def test_rejects_unknown_allowed_provider(self):
        self._check_opt_in_config_is_validated("allowed_providers", ["invalid"])

    def test_rejects_duplicate_allowed_providers(self):
        self._check_opt_in_config_is_validated("allowed_providers", ["codex_cli", "codex_cli"])

    def test_rejects_unknown_approval_handoff(self):
        self._check_opt_in_config_is_validated("approval_handoff", "unknown")

    def test_rejects_receipt_validation_without_handoff(self):
        self._check_opt_in_config_is_validated("write_result_validation", "receipt_v1")

    def _check_opt_in_schedule_rejects_non_boolean(self, field):
        with self.assertRaisesRegex(ValueError, field):
            validate_workflow_v3(_workflow(**{field: 0}))

    def test_rejects_non_boolean_omit_skipped_inputs(self):
        self._check_opt_in_schedule_rejects_non_boolean("omit_skipped_inputs")

    def test_rejects_non_boolean_fail_on_compaction(self):
        self._check_opt_in_schedule_rejects_non_boolean("fail_on_compaction")

    def test_required_checkpoint_rejects_before_claim(self):
        store, registry = self._session_services()
        runtime = SessionRuntime(store, registry)
        pending = runtime.start_session(_workflow(_node("gate", "human_gate", prompt="Approve?", require_checkpoint_id=True)), "run")
        session_id = pending["session_id"]
        original = store.get_v3_session(session_id)
        for supplied, decision in ((None, "approve"), ("wrong", "approve"), (None, "revise"), (None, "reject")):
            with self.assertRaisesRegex(ConflictError, "checkpoint_id"):
                runtime.resume_session(session_id, decision=decision, checkpoint_id=supplied)
            assert store.get_v3_session(session_id) == original
        assert runtime.resume_session(session_id, checkpoint_id=pending["checkpoint_id"])["status"] == "completed"

    def test_session_resume_persists_frozen_approval_reference(self):
        tmp_path = self.tmp_path
        store, registry = self._session_services()
        project = tmp_path / "project"
        project.mkdir()
        proposal = {"action": "create revision", "before": "旧文本", "after": "新文本"}
        author_input = {"choice": "原样采用"}
        workflow = _workflow(
            _node("gate", "human_gate", prompt="Apply?", require_checkpoint_id=True),
            _node("writer", "model", card_id="sol", capability_preset="workspace_edit", requires_gates=["gate"],
                  approval_handoff="readonly_record_v1", write_result_validation="receipt_v1"),
        )
        refs = []

        def writer(_node, _resolved, _prompt, context):
            ref = context["write_approval"]
            refs.append(ref)
            path = Path(ref["path"])
            assert path.parent == registry.path.parent / ".agentbridge-approvals"
            raw = path.read_bytes()
            assert sha256(raw).hexdigest() == ref["record_sha256"]
            assert json.loads(raw)["preview"] == proposal
            assert json.loads(raw)["user_choice"] == {"decision": "approve", "user_input": author_input}
            return {"status": "written", "op_id": ref["op_id"], "record_sha256": ref["record_sha256"]}

        original = SessionRuntime(store, registry, model_runner=writer)
        pending = original.start_session(workflow, proposal, workdir=project)
        session_id = pending["session_id"]
        assert not refs and not (tmp_path / ".agentbridge-approvals").exists()
        resumed = SessionRuntime(store, registry, model_runner=writer)
        done = resumed.resume_session(session_id, checkpoint_id=pending["checkpoint_id"], user_input=author_input)
        assert done["status"] == "completed"
        assert store.get_v3_session(session_id)["checkpoint"]["write_approvals"]["writer"] == refs[0]

    def _check_write_approval_keeps_checkpoint(self, workdir):
        store, registry = self._session_services()
        calls = []

        def writer(_node, _resolved, _prompt, context):
            approval = context["write_approval"]
            calls.append(approval)
            return {"status": "written", "op_id": approval["op_id"], "record_sha256": approval["record_sha256"]}

        workflow = _workflow(
            _node("gate", "human_gate", prompt="Apply?", require_checkpoint_id=True),
            _node("writer", "model", card_id="sol", capability_preset="workspace_edit", requires_gates=["gate"],
                  approval_handoff="readonly_record_v1", write_result_validation="receipt_v1"),
        )
        runtime = SessionRuntime(store, registry, model_runner=writer)
        pending = runtime.start_session(workflow, {"replacement": "new"}, workdir=workdir)
        session_id, checkpoint_id = pending["session_id"], pending["checkpoint_id"]
        original = store.get_v3_session(session_id)
        self.assertEqual(original["status"], "awaiting_human")

        with self.assertRaisesRegex(ValueError, "workdir"):
            runtime.resume_session(session_id, checkpoint_id=checkpoint_id)
        self.assertEqual(store.get_v3_session(session_id), original)
        self.assertEqual(original["checkpoint"]["awaiting_gate"]["checkpoint_id"], checkpoint_id)
        self.assertEqual(calls, [])
        self.assertFalse((self.tmp_path / ".agentbridge-approvals").exists())
        return runtime, session_id, checkpoint_id, calls

    def test_write_approval_without_workdir_keeps_checkpoint(self):
        self._check_write_approval_keeps_checkpoint(None)

    def test_write_approval_with_missing_directory_can_retry_same_checkpoint(self):
        project = self.tmp_path / "project"
        runtime, session_id, checkpoint_id, calls = self._check_write_approval_keeps_checkpoint(project)
        project.mkdir()
        done = runtime.resume_session(session_id, checkpoint_id=checkpoint_id)
        self.assertEqual(done["status"], "completed")
        self.assertEqual(len(calls), 1)

    def test_write_approval_with_file_as_workdir_keeps_checkpoint(self):
        file = self.tmp_path / "file"
        file.touch()
        self._check_write_approval_keeps_checkpoint(file)

    def test_revision_feedback_survives_shared_context_and_continues_once(self):
        store, registry = self._session_services()
        prompts = []

        def runner(node, _resolved, _prompt, context):
            prompts.append((node["id"], context))
            return {"output_text": "model response"}

        runtime = SessionRuntime(store, registry, model_runner=runner)
        thread_id = store.create_thread("reference")["thread_id"]
        runtime.start_session(_workflow(_node("seed", "model", card_id="sol")), "shared reference", thread_id=thread_id)
        workflow = _workflow(
            _node("first", "model", card_id="sol", include_thread_context=True),
            _node("earlier_gate", "human_gate", prompt="First gate?"),
            _node("second", "model", card_id="sol", include_thread_context=False),
            _node("revision_gate", "human_gate", prompt="Final gate?", require_checkpoint_id=True),
            max_calls_per_turn=2,
        )
        start = runtime.start_session(workflow, "round one", thread_id=thread_id)
        session_id = start["session_id"]
        pending = runtime.resume_session(session_id, checkpoint_id=start["checkpoint_id"], user_input="other gate")
        revised = runtime.resume_session(
            session_id, decision="revise", checkpoint_id=pending["checkpoint_id"], user_input="精确保留这一条意见。",
        )
        assert revised["status"] == "revision_requested"
        assert revised["can_continue"] is True

        barrier = Barrier(2, timeout=10)

        def continue_from_same_revision(_index):
            contender = SessionRuntime(store, registry, model_runner=runner)
            old_record = contender._get(session_id)
            barrier.wait()
            try:
                return contender._continue(old_record, "round two", None)
            except ConflictError:
                return None

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = [value for value in workers.map(continue_from_same_revision, range(2)) if value is not None]
        assert len(results) == 1
        second = results[0]
        assert second["turn"] == 2
        assert second["gate_id"] == "earlier_gate"
        assert second["checkpoint_id"] != start["checkpoint_id"]
        assert second["checkpoint"]["calls_used"] == 1
        assert second["checkpoint"]["decisions"] == {}
        assert second["checkpoint"]["route_targets"] == {}
        assert second["checkpoint"]["agy_conversations"] == {}
        first_context = prompts[-1][1]
        assert "shared reference" in str(first_context["thread_context"])
        feedback = {
            "source_turn": 1, "gate_id": "revision_gate", "checkpoint_id": pending["checkpoint_id"],
            "decision": "revise", "user_input": "精确保留这一条意见。",
        }
        assert first_context["continuation_feedback"] == feedback
        runtime.resume_session(session_id, checkpoint_id=second["checkpoint_id"])
        assert prompts[-1][0] == "second"
        assert "continuation_feedback" not in prompts[-1][1]
        assert "thread_context" not in prompts[-1][1]

    def _check_thread_context_explicit_and_inherited(self, flags, included):
        store, registry = self._session_services()
        contexts = []

        def runner(_node, _resolved, _prompt, context):
            contexts.append(context)
            return {"output_text": "summary"}

        runtime = SessionRuntime(store, registry, model_runner=runner)
        thread_id = store.create_thread()["thread_id"]
        runtime.start_session(_workflow(_node("seed", "model", card_id="sol")), "history source", thread_id=thread_id)
        nodes = [_node(f"model{i}", "model", card_id="sol", **({} if flag is None else {"include_thread_context": flag}))
                 for i, flag in enumerate(flags)]
        runtime.start_session(_workflow(*nodes), "current input", thread_id=thread_id)
        assert ["thread_context" in context for context in contexts[-2:]] == included

    def test_thread_context_defaults_to_first_model(self):
        self._check_thread_context_explicit_and_inherited((None, None), [True, False])

    def test_thread_context_respects_all_explicit_false(self):
        self._check_thread_context_explicit_and_inherited((False, False), [False, False])

    def test_thread_context_falls_back_to_first_eligible_model(self):
        self._check_thread_context_explicit_and_inherited((False, None), [False, True])

    def test_thread_context_prefers_explicit_true(self):
        self._check_thread_context_explicit_and_inherited((None, True), [False, True])

    def test_thread_context_reaches_each_explicit_true(self):
        self._check_thread_context_explicit_and_inherited((True, True), [True, True])

    def _check_routed_thread_context(self, flags, branch, expected):
        store, registry = self._session_services()
        seen = {}

        def runner(node, _resolved, _prompt, context):
            seen[node["id"]] = context.get("thread_context")
            return {"output_text": "previous round response"}

        runtime = SessionRuntime(store, registry, model_runner=runner)
        thread_id = store.create_thread()["thread_id"]
        runtime.start_session(_workflow(_node("seed", "model", card_id="sol")), "previous round", thread_id=thread_id)
        seen.clear()
        models = [
            _node(node_id, "model", card_id="sol", **({} if flag is None else {"include_thread_context": flag}))
            for node_id, flag in zip(("a", "b", "join"), flags, strict=True)
        ]
        flow = _flow([
            _node("input", "user_input"),
            _node("router", "router", field="branch", routes={"a": "a", "b": "b_context"}),
            *models, _node("b_context", "context"), _node("final", "final_output"),
        ], [("input", "router"), ("router", "a"), ("router", "b_context"), ("b_context", "b"),
            ("a", "join"), ("b", "join"), ("join", "final")])

        result = runtime.start_session(flow, {"branch": branch}, thread_id=thread_id)
        self.assertEqual(result["status"], "completed")
        inactive = "a" if branch == "b" else "b"
        self.assertIn(inactive, result["checkpoint"]["skipped"])
        self.assertEqual(list(seen), [branch, "join"])
        received = {node_id for node_id, reference in seen.items() if reference is not None}
        self.assertEqual(received, expected)
        for node_id in received:
            self.assertIn("previous round response", str(seen[node_id]))

    def test_thread_context_ignores_explicit_true_on_unreachable_branch(self):
        self._check_routed_thread_context((None, True, None), "a", {"a"})

    def test_thread_context_respects_explicit_false_on_selected_branch(self):
        self._check_routed_thread_context((False, True, False), "a", set())

    def test_thread_context_respects_all_false_on_selected_path(self):
        self._check_routed_thread_context((False, False, False), "a", set())

    def test_thread_context_reaches_explicit_true_on_selected_branch(self):
        self._check_routed_thread_context((None, True, None), "b", {"b"})

    def test_wrapped_json_prefers_final_fence_and_rejects_ambiguous_or_invalid(self):
        twice = '```json\n{"ok":false}\n```\nRevision\n```JSON\n{"ok":true}\n```'
        assert _structured(twice) == twice
        assert _structured(twice, parse_wrapped_json=True) == {"ok": True}
        assert _structured('Start\n{"detail":{"x":"[}]"},"ok":true}\nEnd', parse_wrapped_json=True) == {
            "detail": {"x": "[}]"}, "ok": True,
        }
        assert _structured('```text\n{"ok":false}\n```\nAnswer: {"ok":true}', parse_wrapped_json=True) == {"ok": True}
        for invalid in (
            twice + '\n```json\n{"ok":false}', 'Two: {"ok":false} versus {"ok":true}',
            '```json\n{"ok":true,"ok":false}\n```', '```json\n{"ok":true,"x":NaN}\n```',
            '{"ok":true,"x":1e1000}', 'Prose [{"ok":true}] prose',
        ):
            assert _structured(invalid, parse_wrapped_json=True) == invalid

    def test_router_can_opt_in_to_wrapped_inputs(self):
        tmp_path = self.tmp_path
        registry = SharedRegistryBridge(tmp_path / "registry.json")
        flow = _flow([
            _node("input", "user_input"),
            _node("router", "router", field="ok", field_type="boolean", parse_wrapped_json=True,
                  routes={"true": "accept"}, default="return"),
            _node("accept", "final_output"), _node("return", "final_output"),
        ], [("input", "router"), ("router", "accept"), ("router", "return")])
        result = WorkflowV3Executor(registry).run(flow, '```json\n{"ok":true}\n```')
        assert result["checkpoint"]["route_targets"]["router"] == "accept"

    def _stage_route(self, report, *, named=False, router_opt_in=True, model_opt_in=False):
        config = {"inputs": {"report": "model" if model_opt_in else "input"}} if named else {}
        router = _node(
            "router", "router", field="report.stage" if named else "stage", field_type="string",
            routes={"ready": "ready"}, default="default", parse_wrapped_json=router_opt_in, **config,
        )
        flow = _flow([
            _node("input", "user_input"),
            *([_node("model", "model", card_id="sol", parse_wrapped_json=True)] if model_opt_in else []),
            router, _node("ready", "final_output"), _node("default", "final_output"),
        ], [*([("input", "model"), ("model", "router")] if model_opt_in else [("input", "router")]),
            ("router", "ready"), ("router", "default")])
        registry = SharedRegistryBridge(self.tmp_path / "registry.json")
        result = WorkflowV3Executor(registry, model_runner=lambda *_: report).run(flow, report)
        return result["checkpoint"]["route_targets"]["router"]

    def test_wrapped_json_rejects_complete_object_followed_by_truncated_object(self):
        report = 'Draft {"stage":"ready"}. Correction: {"stage":'
        self.assertEqual(_structured(report, parse_wrapped_json=True), report)
        self.assertEqual(self._stage_route(report), "default")

    def test_wrapped_json_rejects_multiple_or_malformed_outer_objects(self):
        for report in (
            'Draft {"stage":"ready"}. Correction: {"stage":"hold"}',
            'Draft {"stage":"ready"}. Correction: {]',
        ):
            with self.subTest(report=report):
                self.assertEqual(_structured(report, parse_wrapped_json=True), report)
                self.assertEqual(self._stage_route(report), "default")

    def test_router_opt_in_parses_direct_and_named_wrapped_inputs(self):
        report = 'Result: {"stage":"ready"}'
        self.assertEqual(self._stage_route(report), "ready")
        self.assertEqual(self._stage_route(report, named=True), "ready")

    def test_model_opt_in_parses_direct_and_named_wrapped_inputs(self):
        report = 'Result: {"stage":"ready"}'
        for named in (False, True):
            with self.subTest(named=named):
                self.assertEqual(self._stage_route(report, named=named, router_opt_in=False, model_opt_in=True), "ready")

    def test_named_router_rejects_truncated_duplicate_and_nonfinite_json(self):
        for report in (
            'Draft {"stage":"ready"}. Correction: {"stage":',
            'Result: {"stage":"hold","stage":"ready"}',
            'Result: {"stage":"ready","score":NaN}',
            'Result: {"stage":"ready","score":1e1000}',
        ):
            with self.subTest(report=report):
                self.assertEqual(self._stage_route(report, named=True), "default")
                self.assertEqual(self._stage_route(report, named=True, router_opt_in=False, model_opt_in=True),
                                 "default")

    def test_router_without_opt_in_keeps_existing_wrapped_and_named_behavior(self):
        wrapped = 'Result: {"stage":"ready"}'
        self.assertEqual(self._stage_route(wrapped, router_opt_in=False), "default")
        self.assertEqual(self._stage_route(wrapped, named=True, router_opt_in=False), "default")
        self.assertEqual(self._stage_route('{"stage":"ready"}', router_opt_in=False), "ready")
        self.assertEqual(self._stage_route('{"stage":"ready"}', named=True, router_opt_in=False), "default")

    def _check_router_defaults_and_named_inputs_preserve_explicit_null(self, omit_skipped, report, accepted):
        tmp_path = self.tmp_path
        registry = SharedRegistryBridge(tmp_path / "registry.json")
        executor = WorkflowV3Executor(registry, model_runner=lambda *_: report)
        flow = _flow([
            _node("input", "user_input"), _node("none", "context", text=None),
            _node("model", "model", card_id="sol", parse_wrapped_json=True),
            _node("router", "router", field="ok", field_type="boolean", routes={"true": "accept"}, default="return"),
            _node("accept", "context", text="accepted"), _node("return", "context", text="default"),
            _node("final", "final_output", inputs={"choice": "none", "accepted": "accept", "default": "return"}),
        ], [("input", "model"), ("input", "none"), ("model", "router"), ("router", "accept"), ("router", "return"),
            ("none", "final"), ("accept", "final"), ("return", "final")], omit_skipped_inputs=omit_skipped)
        expected = {"choice": None, "accepted": "accepted"} if accepted else {"choice": None, "default": "default"}
        if not omit_skipped:
            expected["default" if accepted else "accepted"] = None
        assert executor.run(flow, "prompt")["output"] == expected

    def test_router_accept_preserves_skipped_placeholders(self):
        self._check_router_defaults_and_named_inputs_preserve_explicit_null(False, '```json\n{"ok":true}\n```', True)

    def test_router_accept_omits_skipped_values(self):
        self._check_router_defaults_and_named_inputs_preserve_explicit_null(True, '```json\n{"ok":true}\n```', True)

    def test_router_default_preserves_skipped_placeholders(self):
        self._check_router_defaults_and_named_inputs_preserve_explicit_null(False, '```json\n{"ok":true,"x":Infinity}\n```', False)

    def test_router_default_omits_skipped_values(self):
        self._check_router_defaults_and_named_inputs_preserve_explicit_null(True, '```json\n{"ok":true,"x":Infinity}\n```', False)

    def _check_real_adapter_routes_invalid_legacy_output_to_default(self, report, legacy_output, named_input):
        tmp_path = self.tmp_path
        registry = SharedRegistryBridge(tmp_path / "registry.json")
        stdout = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": report}})

        def run_process(_argv, **_kwargs):
            return SimpleNamespace(stdout=stdout, stderr="", returncode=0)

        executor = WorkflowV3Executor(registry, adapter_registry=AdapterRegistry(process_runner=run_process))
        nodes = [_node("input", "user_input"), _node("model", "model", card_id="sol"), _node(
            "router", "router", field="audit.ok" if named_input else "ok", field_type="boolean",
            routes={"true": "accept"}, default="return", **({"inputs": {"audit": "model"}} if named_input else {}),
        ), _node("accept", "final_output"), _node("return", "final_output")]
        flow = _flow(nodes, [("input", "model"), ("model", "router"), ("router", "accept"), ("router", "return")])
        result = executor.run(flow, "prompt")
        state = result["checkpoint"]
        assert state["outputs"]["model"] == legacy_output
        assert state["route_targets"]["router"] == "return"
        assert "accept" in state["skipped"]

    def test_real_adapter_routes_duplicate_keys_to_default(self):
        self._check_real_adapter_routes_invalid_legacy_output_to_default('{"ok":false,"ok":true}', {"ok": True}, False)

    def test_real_adapter_routes_named_duplicate_keys_to_default(self):
        self._check_real_adapter_routes_invalid_legacy_output_to_default('{"ok":false,"ok":true}', {"ok": True}, True)

    def test_real_adapter_routes_nonfinite_numbers_to_default(self):
        self._check_real_adapter_routes_invalid_legacy_output_to_default('{"ok":true,"score":NaN}', '{"ok":true,"score":NaN}', False)

    def test_real_adapter_routes_named_nonfinite_numbers_to_default(self):
        self._check_real_adapter_routes_invalid_legacy_output_to_default('{"ok":true,"score":NaN}', '{"ok":true,"score":NaN}', True)

    def test_strict_prompt_rejects_required_compaction_before_any_attempt(self):
        tmp_path = self.tmp_path
        registry = SharedRegistryBridge(tmp_path / "registry.json")
        launched = []
        executor = WorkflowV3Executor(registry, model_runner=lambda *_: launched.append(1))
        flow = _workflow(_node("model", "model", card_id="sol"), max_context_chars=200, fail_on_compaction=True)
        with self.assertRaisesRegex(WorkflowNodeExecutionError, "prompt budget") as failure:
            executor.run(flow, "x" * 500)
        assert not launched
        state = failure.exception.checkpoint
        assert state["calls_used"] == 0
        assert state["trace"][-1]["model_launched"] is False
        assert state["trace"][-1]["prompt_compacted"] is True
        assert state["trace"][-1]["prompt_chars"] > 500

    def test_escaped_agy_command_verifies_utf16_before_building_strict_argv(self):
        text = "\U0001f4a1" * 8_000
        with self.assertRaisesRegex(ValueError, "escaped Windows command limit"):
            build_agy_command("agy.exe", "neon", text, 30, truncate_prompt=False)
        argv = build_agy_command("agy.exe", "neon", text, 30)
        assert len(list2cmdline(argv).encode("utf-16-le")) // 2 < 15_000
        assert "[context truncated]" in argv[-1]

    def test_card_and_provider_guards_check_effective_overrides_before_adapter(self):
        tmp_path = self.tmp_path
        registry = SharedRegistryBridge(tmp_path / "registry.json")
        launched = []
        executor = WorkflowV3Executor(registry, adapter_registry=SimpleNamespace(invoke=lambda *_args, **_kwargs: launched.append(1)))
        card_flow = _workflow(_node("model", "model", role="writer", card_id="sol",
                                 validate_resolved_card=True, allowed_providers=["codex_cli"]))
        with self.assertRaisesRegex(WorkflowNodeExecutionError, "Resolved card") as failure:
            executor.run(card_flow, "input", model_overrides={"writer": "astra"})
        assert failure.exception.checkpoint["calls_used"] == 0
        provider_flow = _workflow(_node("model", "model", card_id="sol", allowed_providers=["codex_cli"]))
        with self.assertRaisesRegex(WorkflowNodeExecutionError, "allowed_providers") as failure:
            executor.run(provider_flow, "input", model_overrides={"model": "neon"})
        assert failure.exception.checkpoint["calls_used"] == 0
        assert not launched

    def _check_write_handoff_freezes_exact_proposal_and_requires_matching_receipt(self, receipt):
        tmp_path = self.tmp_path
        registry = SharedRegistryBridge(tmp_path / "registry.json")
        writes = []

        def run_writer(_node, _resolved, _system, context):
            ref = context["write_approval"]
            path = Path(ref["path"])
            record = json.loads(path.read_bytes())
            assert sha256(path.read_bytes()).hexdigest() == ref["record_sha256"]
            assert record["preview"] == {"replacement": "exact text"}
            assert record["user_choice"] == {"decision": "approve", "user_input": "choice A"}
            assert record["workdir"] == str(tmp_path.resolve())
            assert record["op_id"] == ref["op_id"]
            assert path.stat().st_mode & 0o222 == 0
            writes.append(path)
            if receipt == "missing":
                return {}
            return {"status": "blocked" if receipt == "blocked" else "written", "op_id": ref["op_id"],
                    "record_sha256": "different" if receipt == "mismatch" else ref["record_sha256"]}

        flow = _workflow(_node("gate", "human_gate", prompt="Approve?", require_checkpoint_id=True), _node(
            "writer", "model", card_id="sol", capability_preset="workspace_edit", requires_gates=["gate"],
            approval_handoff="readonly_record_v1", write_result_validation="receipt_v1",
        ))
        executor = WorkflowV3Executor(registry, model_runner=run_writer)
        pending = executor.run(flow, {"replacement": "exact text"}, workdir=str(tmp_path))
        args = (flow, pending["checkpoint"])
        with self.assertRaisesRegex(ValueError, "checkpoint_id"):
            executor.resume(*args)
        assert not writes
        assert not (tmp_path / ".agentbridge-approvals").exists()

        try:
            options = {"checkpoint_id": pending["checkpoint_id"], "user_input": "choice A"}
            if receipt == "valid":
                assert executor.resume(*args, **options)["status"] == "completed"
            else:
                with self.assertRaisesRegex(WorkflowNodeExecutionError, "receipt") as failure:
                    executor.resume(*args, **options)
                assert "writer" not in failure.exception.checkpoint["outputs"]
            assert len(writes) == 1
        finally:
            for path in writes:
                path.chmod(0o600)

    def test_write_handoff_accepts_matching_receipt(self):
        self._check_write_handoff_freezes_exact_proposal_and_requires_matching_receipt("valid")

    def test_write_handoff_rejects_blocked_receipt(self):
        self._check_write_handoff_freezes_exact_proposal_and_requires_matching_receipt("blocked")

    def test_write_handoff_rejects_missing_receipt(self):
        self._check_write_handoff_freezes_exact_proposal_and_requires_matching_receipt("missing")

    def test_write_handoff_rejects_mismatched_receipt(self):
        self._check_write_handoff_freezes_exact_proposal_and_requires_matching_receipt("mismatch")

    def test_live_engineering_flow_empty_workdir_keeps_checkpoint_on_approval(self):
        store, registry = self._session_services()
        store.update_tool_settings({"zotero_mode": "live"})
        calls = []

        def runner(node, _resolved, _prompt, _context):
            calls.append(node["id"])
            return {"output_text": "planned"}

        runtime = SessionRuntime(store, registry, model_runner=runner)
        pending = runtime.start_session("engineering_build_flow", "Build tool", workdir=None)
        session_id, checkpoint_id = pending["session_id"], pending["checkpoint_id"]
        self.assertEqual(pending["gate_id"], "gate_confirm_scope")
        self.assertEqual(calls, ["plan_engineering"])
        before = store.get_v3_session(session_id)

        with self.assertRaisesRegex(ValueError, "workdir"):
            runtime.resume_session(session_id, checkpoint_id=checkpoint_id)
        self.assertEqual(calls, ["plan_engineering"])
        after = store.get_v3_session(session_id)
        self.assertEqual(after, before)
        self.assertEqual(after["status"], "awaiting_human")
        self.assertEqual(after["checkpoint_id"], checkpoint_id)

    def test_wrapped_json_rejects_stray_trailing_closing_delimiters(self):
        for report in ('{"stage":"ready"}}', '{"stage":"ready"}]'):
            for named in (False, True):
                for router_opt_in, model_opt_in in ((True, False), (False, True)):
                    with self.subTest(report=report, named=named, router_opt_in=router_opt_in, model_opt_in=model_opt_in):
                        self.assertEqual(_structured(report, parse_wrapped_json=True), report)
                        self.assertEqual(
                            self._stage_route(report, named=named, router_opt_in=router_opt_in, model_opt_in=model_opt_in),
                            "default",
                        )

    def test_thread_context_fallback_reaches_pre_router_model_when_explicit_true_is_conditional(self):
        store, registry = self._session_services()
        seen = {}

        def runner(node, _resolved, _prompt, context):
            seen[node["id"]] = context.get("thread_context")
            return {"branch": "end"} if node["id"] == "a" else {"output_text": "done"}

        runtime = SessionRuntime(store, registry, model_runner=runner)
        thread_id = store.create_thread()["thread_id"]
        runtime.start_session(_workflow(_node("seed", "model", card_id="sol")), "prior summary", thread_id=thread_id)
        seen.clear()
        flow = _flow([
            _node("input", "user_input"),
            _node("a", "model", card_id="sol"),
            _node("router", "router", field="branch", routes={"b": "b", "end": "end"}),
            _node("b", "model", card_id="sol", include_thread_context=True),
            _node("end", "final_output"),
            _node("done", "final_output"),
        ], [("input", "a"), ("a", "router"), ("router", "b"), ("router", "end"), ("b", "done")])
        result = runtime.start_session(flow, "go", thread_id=thread_id)
        self.assertEqual(result["status"], "completed")
        self.assertIn("b", result["checkpoint"]["skipped"])
        self.assertEqual(list(seen), ["a"])
        self.assertIn("prior summary", str(seen["a"]))

    def test_thread_context_fallback_reaches_omitted_model_when_legacy_target_is_explicit_false(self):
        store, registry = self._session_services()
        seen = {}

        def runner(node, _resolved, _prompt, context):
            seen[node["id"]] = context.get("thread_context")
            return {"output_text": "ok"}

        runtime = SessionRuntime(store, registry, model_runner=runner)
        thread_id = store.create_thread()["thread_id"]
        runtime.start_session(_workflow(_node("seed", "model", card_id="sol")), "legacy summary", thread_id=thread_id)
        seen.clear()
        flow = _workflow(
            _node("plan", "model", card_id="sol", include_thread_context=False),
            _node("fallback", "model", card_id="sol"),
        )
        store.create_template({"id": "multi_model_plan_execute_daily", "name": "daily", "workflow": flow})
        result = runtime.start_session("multi_model_plan_execute_daily", "next", thread_id=thread_id)
        self.assertEqual(result["status"], "completed")
        self.assertIsNone(seen["plan"])
        self.assertIn("legacy summary", str(seen["fallback"]))
