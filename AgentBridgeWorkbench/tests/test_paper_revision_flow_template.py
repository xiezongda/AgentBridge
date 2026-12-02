"""Exercise each standalone paper workflow path without calling models."""

from hashlib import sha256
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import paper_revision_tx
from scripts.register_paper_flow import FLOW_ID, TEMPLATE_PATH
from workbench.registry_sync import SharedRegistryBridge
from workbench.session_runtime import SessionRuntime
from workbench.storage import WorkbenchStore
from workbench.workflow_v3 import WorkflowNodeExecutionError, WorkflowV3Executor, _paper_intake_draft, validate_workflow_v3


def wrapped(value):
    return "```json\n" + json.dumps(value, ensure_ascii=False) + "\n```"


class PaperRevisionFlowTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.project = root / "paper project"
        self.project.mkdir()
        self.approvals = root / "approved operations"
        self.source = self.project / "原稿.md"
        self.intro = "# 引言\r\n原有论证。\r\n".encode()
        self.results = "# 结果\r\nKMC 结果。\r\n".encode()
        self.source.write_bytes(self.intro + self.results)
        template = json.loads(TEMPLATE_PATH.read_text(encoding="utf-8"))
        self.assertEqual(template["id"], FLOW_ID)
        self.workflow = validate_workflow_v3(template["workflow"])
        self.registry = SharedRegistryBridge(root / "registry.json")
        self.calls = []
        self.contexts = {}

    def proposal(self, operation_type, **fields):
        return {
            "status": "ready",
            "operation_type": operation_type,
            "source": {"path": self.source.name, "sha256": sha256(self.source.read_bytes()).hexdigest()},
            "evidence": {},
            "baselines": {"paper_manifest.md": None, "revisions/changelog.md": None},
            **fields,
        }

    def baseline(self, relative_path):
        path = self.project / relative_path
        if not path.is_file():
            return None
        contents = path.read_bytes()
        return {"sha256": sha256(contents).hexdigest(), "text": contents.decode()}

    def run_branch(self, mode, responses, user_input="Revise the requested paper section"):
        self.calls.clear()
        self.contexts.clear()

        def respond(node, resolved, _prompt, context):
            node_id = node["id"]
            self.calls.append(node_id)
            self.contexts[node_id] = context
            self.assertEqual(resolved["card_id"], node["config"]["card_id"])
            self.assertFalse(context["history"])
            self.assertEqual("thread_context" in context, node_id == "sol_intake")
            if node_id == "sol_intake":
                return wrapped(responses.get(node_id, {"mode": mode}))
            if node_id == "sol_apply_write":
                approval = context["write_approval"]
                path = Path(approval["path"])
                self.assertEqual(path.parent, self.approvals)
                self.assertEqual(sha256(path.read_bytes()).hexdigest(), approval["record_sha256"])
                if node_id in responses:
                    return wrapped({**responses[node_id], "op_id": approval["op_id"],
                                    "record_sha256": approval["record_sha256"]})
                arguments = (path.parent, approval["op_id"], approval["record_sha256"])
                result = paper_revision_tx.apply(*arguments)
                verification = paper_revision_tx.verify(*arguments)
                self.assertTrue(verification["ok"])
                return wrapped({**result, "verification": verification})
            return wrapped(responses[node_id])

        self.executor = WorkflowV3Executor(self.registry, model_runner=respond)
        return self.executor.run(
            self.workflow, user_input, flow_id=FLOW_ID,
            workdir=str(self.project), history=[{"user": "Complete old draft"}],
            thread_context=[{"summary": "Author requested a focused review"}],
        )

    def decide(self, pending, **arguments):
        return self.executor.resume(
            self.workflow, pending["checkpoint"], approval_dir=self.approvals,
            **arguments,
        )

    def test_scope_limits_and_only_one_write_node(self):
        self.assertEqual(self.workflow["schedule"], {
            "max_calls_per_turn": 10, "max_context_chars": 120000, "default_max_retries": 0,
            "omit_skipped_inputs": True, "fail_on_compaction": True,
        })
        models = {node["id"]: node["config"] for node in self.workflow["nodes"] if node["type"] == "model"}
        self.assertEqual([node_id for node_id, config in models.items()
                          if config["capability_preset"] == "workspace_edit"], ["sol_apply_write"])
        self.assertEqual([node_id for node_id, config in models.items()
                          if config["include_thread_context"]], ["sol_intake"])
        for config in models.values():
            self.assertIs(config["include_history"], False)
            self.assertIs(config["parse_wrapped_json"], True)
            self.assertIs(config["validate_resolved_card"], True)
            providers = ["agy_cli", "openai_compat"] if config["card_id"] == "neon" else ["codex_cli"]
            self.assertEqual(config["allowed_providers"], providers)
        for node_id in ("neon_revise_draft", "neon_author_polish"):
            config = models[node_id]
            self.assertEqual(config["card_id"], "neon")
            self.assertEqual(config["role"], "planner")
            self.assertEqual(config["capability_preset"], "read_only")
            self.assertIs(config["reuse_agy_session"], False)
        self.assertNotIn("inputs", models["neon_revise_draft"])
        self.assertEqual(models["sol_prepare_revision"]["inputs"], {
            "intake": "sol_intake", "review_r1": "astra_review_r1", "review_r2": "astra_review_r2",
            "draft": "neon_revise_draft", "facts": "astra_fact_check", "polish": "neon_author_polish",
        })
        self.assertEqual(models["sol_apply_write"]["requires_gates"], ["gate_author_decision"])
        self.assertEqual(models["sol_apply_write"]["approval_handoff"], "readonly_record_v1")
        self.assertEqual(models["sol_apply_write"]["write_result_validation"], "receipt_v1")
        gates = [node for node in self.workflow["nodes"] if node["type"] == "human_gate"]
        self.assertEqual([node["id"] for node in gates], ["gate_author_decision"])
        self.assertIs(gates[0]["config"]["require_checkpoint_id"], True)
        self.assertNotIn("inputs", gates[0]["config"])

    def test_missing_evidence_stops_after_intake(self):
        result = self.run_branch("missing_evidence", {})
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["output"], {"mode": "missing_evidence"})
        self.assertEqual(self.calls, ["sol_intake"])
        self.assertFalse(self.approvals.exists())

    def test_partition_batch_preview_stays_read_only(self):
        preview = {"status": "batch_preview", "batches": [{"section_id": "intro"}]}
        result = self.run_branch("partition", {"sol_partition": preview})
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["output"], preview)
        self.assertEqual(self.calls, ["sol_intake", "sol_partition"])
        self.assertFalse((self.project / "parts").exists())
        self.assertFalse(self.approvals.exists())

    def test_full_partition_waits_for_matching_checkpoint_and_writes_losslessly(self):
        proposal = self.proposal("partition", sections=[
            {"section_id": "intro", "start_byte": 0, "end_byte": len(self.intro)},
            {"section_id": "results", "start_byte": len(self.intro), "end_byte": len(self.intro + self.results)},
        ])
        pending = self.run_branch("partition", {"sol_partition": proposal})
        self.assertEqual(pending["status"], "awaiting_human")
        self.assertEqual(pending["gate_id"], "gate_author_decision")
        self.assertEqual(pending["preview"], proposal)
        with self.assertRaisesRegex(ValueError, "checkpoint_id"):
            self.decide(pending)
        with self.assertRaisesRegex(ValueError, "checkpoint_id"):
            self.decide(pending, checkpoint_id="wrong")
        for decision, status in (("reject", "rejected"), ("revise", "revision_requested")):
            result = self.decide(pending, checkpoint_id=pending["checkpoint_id"], decision=decision)
            self.assertEqual(result["status"], status)
        self.assertEqual(self.calls, ["sol_intake", "sol_partition"])
        self.assertFalse((self.project / "parts").exists())
        self.assertFalse(self.approvals.exists())

        result = self.decide(pending, checkpoint_id=pending["checkpoint_id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["output"]["status"], "written")
        self.assertTrue(result["output"]["verification"]["ok"])
        self.assertEqual(self.calls, ["sol_intake", "sol_partition", "sol_apply_write"])
        self.assertEqual((self.project / "parts" / "intro.md").read_bytes(), self.intro)
        self.assertEqual((self.project / "parts" / "results.md").read_bytes(), self.results)
        self.assertEqual(self.source.read_bytes(), self.intro + self.results)

    def test_revision_runs_at_most_one_search_or_fix_and_one_second_review(self):
        branches = [("ready", None, None), ("need_sol", "sol_search_once", "search"),
                    ("auto_fix", "sol_auto_fix_once", "auto_fix")]
        part = self.project / "parts" / "intro.md"
        part.parent.mkdir()
        part.write_bytes(self.intro)
        current_text = "原有论证。"
        for sequence, (review_status, selected, input_name) in enumerate(branches, 1):
            with self.subTest(review_status=review_status):
                new_text = f"第 {sequence} 次修订。"
                comparison = {
                    "before": current_text, "after": new_text, "reason": "聚焦论点", "evidence": "结果段",
                }
                draft = {"status": "ready", "comparisons": [comparison],
                         "reference_section": f"# 引言\n{new_text}", "unresolved": []}
                review_r1 = {"status": review_status, "protected_items": ["首轮证据限定"],
                             "candidates": [{**comparison, "after": "首轮候选。"}]}
                review_r2 = {"status": "ready", "protected_items": ["复审证据限定"],
                             "candidates": [comparison]}
                proposal = self.proposal(
                    "revise", section_id="intro", sequence=sequence,
                    changes=[{"id": "c1", **comparison}], reference_section=draft["reference_section"],
                    baselines={path: self.baseline(path) for path in (
                        "parts/intro.md", "paper_manifest.md", "revisions/changelog.md",
                    )},
                )
                pending = self.run_branch("revise", {
                    "sol_revision_plan": {"outline": "methods, results, conclusion"},
                    "astra_review_r1": review_r1,
                    "sol_search_once": {"evidence": "verified"},
                    "sol_auto_fix_once": {"fixes": "narrowed"},
                    "astra_review_r2": review_r2,
                    "neon_revise_draft": draft,
                    "sol_prepare_revision": proposal,
                })
                calls = ["sol_intake", "sol_revision_plan", "astra_review_r1"]
                review_route, chosen_review = "route_review_r1", review_r1
                prepare_inputs = {"intake": {"mode": "revise"}, "review_r1": review_r1, "draft": draft}
                if selected:
                    calls.extend([selected, "astra_review_r2"])
                    payload = self.contexts["astra_review_r2"]["payload"]
                    self.assertEqual(set(payload) & {"search", "auto_fix"}, {input_name})
                    review_route, chosen_review = "route_review_r2", review_r2
                    prepare_inputs["review_r2"] = review_r2
                neon_context = self.contexts["neon_revise_draft"]
                self.assertEqual(neon_context["upstream"], {review_route: chosen_review})
                self.assertEqual(neon_context["payload"], chosen_review)
                self.assertEqual(self.contexts["sol_prepare_revision"]["payload"], prepare_inputs)
                calls.extend(["neon_revise_draft", "sol_prepare_revision"])
                self.assertEqual(self.calls, calls)
                self.assertEqual(pending["status"], "awaiting_human")
                self.assertEqual(pending["preview"], proposal)
                result = self.decide(
                    pending, checkpoint_id=pending["checkpoint_id"],
                    user_input={"decisions": [{"id": "c1", "decision": "ACCEPT"}]},
                )
                self.assertEqual(result["output"]["status"], "written")
                self.assertEqual(self.calls, [*calls, "sol_apply_write"])
                self.assertEqual(result["checkpoint"]["calls_used"], 8 if selected else 6)
                self.assertEqual(part.read_bytes(), self.intro.replace("原有论证。".encode(), new_text.encode()))
                self.assertEqual(self.source.read_bytes(), self.intro + self.results)
                current_text = new_text

    def test_unresolved_second_review_returns_without_another_attempt(self):
        unresolved = {"status": "missing_evidence", "unresolved": ["initial conditions"]}
        result = self.run_branch("revise", {
            "sol_revision_plan": {"outline": "methods"},
            "astra_review_r1": {"status": "need_sol"},
            "sol_search_once": {"evidence": []},
            "astra_review_r2": unresolved,
        })
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["output"], unresolved)
        self.assertEqual(self.calls, ["sol_intake", "sol_revision_plan", "astra_review_r1", "sol_search_once", "astra_review_r2"])

    def test_neon_or_sol_evidence_gap_returns_review_without_entering_author_gate(self):
        unresolved = {"status": "missing_evidence", "unresolved": ["单位与审查记录冲突"]}
        review = {"status": "ready", "protected_items": ["单位 nm"], "candidates": [
            {"before": "原有论证。", "after": "厚度为 10 nm。", "evidence": "表 1"},
        ]}
        draft = {"status": "ready", "comparisons": [
            {"before": "原有论证。", "after": "厚度为 10 cm。", "reason": "改写", "evidence": "表 1"},
        ], "reference_section": "厚度为 10 cm。", "unresolved": []}
        for failing_node in ("neon_revise_draft", "sol_prepare_revision"):
            with self.subTest(failing_node=failing_node):
                responses = {"sol_revision_plan": {}, "astra_review_r1": review,
                             "neon_revise_draft": draft}
                responses[failing_node] = unresolved
                result = self.run_branch("revise", responses)
                self.assertEqual(result["status"], "completed")
                self.assertEqual(result["output"], unresolved)
                self.assertEqual(result["checkpoint"]["outputs"]["final_revision_review"], unresolved)
                self.assertNotIn("awaiting_gate", result["checkpoint"])
                self.assertEqual(self.calls[-1], failing_node)
                self.assertFalse(self.approvals.exists())

    def test_author_polish_accepts_compatible_provider_and_only_writes_approved_local_edit(self):
        self.registry.upsert_card({"id": "neon", "provider": "openai_compat", "base_url": "https://example.test/v1"})
        part = self.project / "parts" / "intro.md"
        part.parent.mkdir()
        part.write_bytes(self.intro)
        comparison = {"id": "c1", "before": "原有论证。", "after": "建议论证。"}
        proposal = self.proposal("author_polish", section_id="intro", sequence=1, changes=[comparison], comparisons=[comparison],
                                 reference_section="润色参考全文。")
        proposal["baselines"]["parts/intro.md"] = {
            "sha256": sha256(self.intro).hexdigest(), "text": self.intro.decode(),
        }
        facts = {"status": "ready", "protected_items": ["保持原有术语"]}
        polish = {"status": "ready", "comparisons": [comparison], "reference_section": "润色参考全文。"}
        pending = self.run_branch("author_polish", {
            "astra_fact_check": facts,
            "neon_author_polish": polish,
            "sol_prepare_revision": proposal,
        })
        self.assertEqual(self.calls, ["sol_intake", "astra_fact_check", "neon_author_polish", "sol_prepare_revision"])
        self.assertEqual(pending["checkpoint"]["active_bindings"]["neon_author_polish"]["provider"], "openai_compat")
        self.assertEqual(self.contexts["neon_author_polish"]["payload"]["facts"], facts)
        self.assertEqual(self.contexts["sol_prepare_revision"]["payload"], {
            "intake": {"mode": "author_polish"}, "facts": facts, "polish": polish,
        })
        self.assertEqual(pending["preview"], proposal)
        author_choice = {"decisions": [{"id": "c1", "decision": "MERGE", "text": "作者决定。"}]}
        result = self.decide(pending, checkpoint_id=pending["checkpoint_id"],
                             user_input=json.dumps(author_choice, ensure_ascii=False))
        self.assertEqual(result["output"]["status"], "written")
        self.assertEqual(part.read_bytes(), self.intro.replace("原有论证。".encode(), "作者决定。".encode()))
        self.assertEqual(self.source.read_bytes(), self.intro + self.results)

    def section_proposal(self, source_mode, original, **fields):
        part = self.project / "parts" / "intro.md"
        part.parent.mkdir(exist_ok=True)
        part.write_bytes(original.encode("utf-8"))
        proposal = self.proposal(source_mode, section_id="intro", sequence=1, source_mode=source_mode, **fields)
        proposal["baselines"]["parts/intro.md"] = self.baseline("parts/intro.md")
        return part, proposal

    def test_author_polish_continuation_accepts_exact_draft_from_previous_gate(self):
        author = "# 引言\r\n作者原句。  \r\n第二段保持原样。\r\n"
        reference = author.replace("作者原句。", "润色建议。")
        comparison = {"id": "1", "before": "作者原句。", "after": "润色建议。"}
        part, proposal = self.section_proposal(
            "author_polish", self.intro.decode(), mode="section_merge", final_text=reference,
            reference_section=reference, comparisons=[comparison],
        )
        responses = {
            "sol_intake": {"mode": "author_polish", "section_id": "intro", "author_draft_verbatim": author},
            "astra_fact_check": {"status": "ready"},
            "neon_author_polish": {"status": "ready", "reference_section": reference, "comparisons": [comparison]},
            "sol_prepare_revision": proposal,
        }

        def respond(node, _resolved, _prompt, context):
            node_id = node["id"]
            self.calls.append(node_id)
            self.contexts[node_id] = context
            return wrapped(responses[node_id])

        store = WorkbenchStore(self.registry.path.parent / "sessions.sqlite3")
        self.addCleanup(store.close)
        runtime = SessionRuntime(store, self.registry, model_runner=respond)
        draft_input = json.dumps({"mode": "author_polish", "section_id": "intro", "author_draft_verbatim": author},
                                 ensure_ascii=False)
        pending = runtime.start_session({"id": FLOW_ID, "workflow": self.workflow}, draft_input, workdir=self.project)
        session_id, checkpoint_id = pending["session_id"], pending["checkpoint_id"]
        self.assertEqual(pending["gate_id"], "gate_author_decision")
        revised = runtime.resume_session(session_id, decision="revise", checkpoint_id=checkpoint_id, user_input=draft_input)
        self.assertEqual(revised["status"], "revision_requested")
        self.calls.clear()
        self.contexts.clear()
        suggested_path = self.project / "model-suggested.md"
        suggested_path.write_bytes(b"A different draft.")
        responses["sol_intake"]["author_draft_path"] = suggested_path.name
        instruction = "继续润色上一轮提交的稿件"
        responses["sol_intake"].update(mode="direct_apply", section_id="wrong-section", author_draft_verbatim=instruction)

        second = runtime.continue_session(session_id, user_input=instruction)
        self.assertEqual(second["status"], "awaiting_human")
        self.assertEqual(second["gate_id"], "gate_author_decision")
        self.assertNotEqual(second["checkpoint_id"], checkpoint_id)
        self.assertEqual(self.calls, ["sol_intake", "astra_fact_check", "neon_author_polish", "sol_prepare_revision"])
        self.assertEqual(self.contexts["sol_intake"]["continuation_feedback"], {
            "source_turn": 1, "gate_id": "gate_author_decision", "checkpoint_id": checkpoint_id,
            "decision": "revise", "user_input": draft_input,
        })
        facts_payload = self.contexts["astra_fact_check"]["payload"]
        intake = facts_payload.get("intake", facts_payload)
        self.assertEqual(intake["author_draft_verbatim"], author)
        self.assertEqual((intake["mode"], intake["section_id"]), ("author_polish", "intro"))
        self.assertNotIn("author_draft_path", intake)
        self.assertEqual(part.read_bytes(), self.intro)

    def test_paper_continuation_accepts_only_explicit_replacement_for_previous_draft(self):
        previous, replacement = "# 引言\r\n上一轮作者原稿。  \r\n", "# 引言\r\n作者明确提交的新稿。  \r\n"
        draft_file = self.project / "new.md"
        draft_file.write_bytes(replacement.encode())
        instruction = "继续润色上一轮提交的稿件"
        result = {"mode": "author_polish", "section_id": "intro", "author_draft_verbatim": instruction}
        feedback = {"decision": "revise", "gate_id": "gate_author_decision",
                    "user_input": f"按以下原稿修订。\r\n```md\r\n{previous}```\r\n"}
        cases = ((instruction, previous, "author_polish"),
                 (f"改用以下新稿。\r\n```md\r\n{replacement}```\r\n", replacement, "author_polish"),
                 ({"author_draft_path": draft_file.name}, replacement, "author_polish"),
                 ({"mode": "direct_apply", "author_draft_verbatim": replacement}, replacement, "direct_apply"))
        for user_input, expected, mode in cases:
            with self.subTest(user_input=user_input):
                intake = _paper_intake_draft(result, user_input, self.project, continuation_feedback=feedback)
                self.assertEqual(intake["author_draft_verbatim"], expected)
                self.assertEqual(intake["mode"], mode)

        raw_feedback = {**feedback, "user_input": "The earlier submission has no draft boundary."}
        intake = _paper_intake_draft(result, instruction, self.project, continuation_feedback=raw_feedback)
        self.assertEqual(intake["mode"], "missing_evidence")
        self.assertNotIn("author_draft_verbatim", intake)
        retry = _paper_intake_draft({**result, "author_draft_verbatim": raw_feedback["user_input"]}, instruction,
                                    self.project, continuation_feedback=raw_feedback)
        self.assertEqual(retry["author_draft_verbatim"], raw_feedback["user_input"])

        # Previous gate submitted author_draft_path; continuation must recover it and ignore model-suggested paths.
        prev_file = self.project / "prev_author.md"
        prev_file.write_bytes(previous.encode())
        other_file = self.project / "other_model_guess.md"
        other_file.write_bytes(b"Unrelated file.")
        path_feedback = {**feedback, "user_input": json.dumps({
            "section_id": "intro", "author_draft_path": prev_file.name,
        }, ensure_ascii=False)}
        recovered = _paper_intake_draft(
            {"mode": "author_polish", "section_id": "intro",
             "author_draft_verbatim": instruction + "。", "author_draft_path": other_file.name},
            instruction, self.project, continuation_feedback=path_feedback,
        )
        self.assertEqual(recovered["author_draft_verbatim"], previous)
        self.assertNotIn("author_draft_path", recovered)

        # Raw previous feedback with trailing-period echo + model-suggested path must not pick model's file.
        rejected = _paper_intake_draft(
            {"mode": "author_polish", "section_id": "intro",
             "author_draft_verbatim": instruction + "。", "author_draft_path": other_file.name},
            instruction, self.project, continuation_feedback=raw_feedback,
        )
        self.assertEqual(rejected["mode"], "missing_evidence")
        self.assertNotIn("author_draft_verbatim", rejected)

    def test_author_polish_requires_the_exact_author_source_in_comparisons(self):
        author = "# 引言\r\n作者原句。\r\n"
        reference = "# 引言\r\n润色建议。\r\n"
        part, proposal = self.section_proposal(
            "author_polish", self.intro.decode(), mode="section_merge", reference_section=reference, final_text=reference,
        )
        pending = self.run_branch("author_polish", {
            "astra_fact_check": {"status": "ready"},
            "neon_author_polish": {"status": "ready", "reference_section": reference,
                                   "comparisons": [{"id": "1", "before": "原有论证。", "after": "润色建议。"}]},
            "sol_prepare_revision": proposal,
        }, {"mode": "author_polish", "section_id": "intro", "author_draft_verbatim": author})
        self.assertEqual(pending["output"]["status"], "preflight_failed")
        self.assertIn("exact source", pending["output"]["review_notes"][0])
        self.assertEqual(part.read_bytes(), self.intro)
        self.assertFalse(self.approvals.exists())

    def test_direct_apply_preserves_exact_structured_or_file_draft_and_light_writer(self):
        text = "# 引言\r\n作者定稿。  \r\n"
        part, proposal = self.section_proposal("direct_apply", self.intro.decode(), mode="section_merge", final_text=text)
        files = self.project / "author.md"
        files.write_bytes(text.encode("utf-8"))
        responses = {
            "sol_intake": {"mode": "direct_apply", "author_draft_verbatim": "模型截断的文本"},
            "sol_prepare_direct": proposal,
        }
        for draft in ({"author_draft_verbatim": text}, {"author_draft_path": files.name}):
            pending = self.run_branch("direct_apply", responses, json.dumps({
                "mode": "direct_apply", "section_id": "intro", **draft,
            }, ensure_ascii=False))
            self.assertEqual(pending["gate_id"], "gate_author_decision")
            self.assertEqual(pending["preview"]["final_text"], text)
            self.assertEqual(self.calls, ["sol_intake", "sol_prepare_direct"])
            self.assertEqual(self.contexts["sol_prepare_direct"]["payload"]["intake"]["author_draft_verbatim"], text)
            self.assertEqual(part.read_bytes(), self.intro)
            self.assertFalse(self.approvals.exists())
        for disallowed in ({"action": "local_rework"}, {"mode": "section_merge", "final_text": "二次改写"}):
            with self.assertRaises(ValueError):
                self.decide(pending, checkpoint_id=pending["checkpoint_id"], user_input=disallowed)
            self.assertFalse(self.approvals.exists())
        result = self.decide(pending, checkpoint_id=pending["checkpoint_id"])
        self.assertEqual(self.calls, ["sol_intake", "sol_prepare_direct", "sol_apply_write"])
        writer = self.contexts["sol_apply_write"]
        self.assertIsNone(writer["payload"])
        self.assertFalse(writer["human_feedback"])
        binding = result["active_bindings"]["sol_apply_write"]
        self.assertEqual((binding["effort"], binding["effort_source"]), ("low", "node_override"))
        self.assertEqual(result["output"]["next_step"], "await_author_section_signoff")
        self.assertEqual(part.read_bytes(), text.encode("utf-8"))

    def test_direct_apply_uses_the_complete_delimited_draft_and_checks_real_receipt(self):
        text = "作者第一句。\r\n作者尾句。\r\n"
        part, proposal = self.section_proposal("direct_apply", self.intro.decode(), mode="section_merge", final_text=text)
        responses = {"sol_intake": {"mode": "direct_apply", "author_draft_verbatim": "作者第一句。"},
                     "sol_prepare_direct": proposal, "sol_apply_write": {"status": "written"}}
        unclear = self.run_branch("direct_apply", responses, "作者锁定终稿\r\n" + text)
        self.assertEqual(unclear["output"]["mode"], "missing_evidence")
        self.assertEqual(self.calls, ["sol_intake"])
        pending = self.run_branch("direct_apply", responses, "作者锁定终稿\r\n```md\r\n" + text + "```\r\n")
        self.assertEqual(pending["preview"]["final_text"], text)
        with self.assertRaisesRegex(WorkflowNodeExecutionError, "Receipt disagrees"):
            self.decide(pending, checkpoint_id=pending["checkpoint_id"])
        self.assertEqual(part.read_bytes(), self.intro)

    def test_inline_author_draft_wins_over_a_path_suggested_by_sol(self):
        author = "# 引言\r\n作者显式提供的完整原稿。  \r\n"
        draft = self.project / "alternate.md"
        draft.write_bytes("磁盘里的不同稿件。".encode())
        part, proposal = self.section_proposal("direct_apply", self.intro.decode(), mode="section_merge", final_text=author)
        pending = self.run_branch("direct_apply", {
            "sol_intake": {"mode": "direct_apply", "section_id": "intro",
                           "author_draft_verbatim": "截断的原稿", "author_draft_path": draft.name},
            "sol_prepare_direct": proposal,
        }, "请按原样使用下面的原稿。\r\n```md\r\n" + author + "```\r\n")
        self.assertEqual(pending["status"], "awaiting_human")
        intake = self.contexts["sol_prepare_direct"]["payload"]["intake"]
        self.assertEqual(intake["author_draft_verbatim"], author)
        self.assertNotIn("author_draft_path", intake)
        self.assertEqual(part.read_bytes(), self.intro)

    def test_author_polish_patch_requires_the_displayed_suggestion_and_unambiguous_draft_anchor(self):
        original = "厚度为 10 nm。\n"
        author = "作者补充背景。\n" + original
        row = {"id": "1", "before": "10 nm", "after": "11 nm"}
        part, proposal = self.section_proposal("author_polish", original, changes=[{**row, "after": "12 nm"}])
        responses = {
            "astra_fact_check": {"status": "ready"},
            "neon_author_polish": {"status": "ready", "comparisons": [row]},
            "sol_prepare_revision": proposal,
        }
        user_input = {"mode": "author_polish", "section_id": "intro", "author_draft_verbatim": author}
        mismatch = self.run_branch("author_polish", responses, user_input)
        self.assertEqual(mismatch["output"]["status"], "preflight_failed")
        self.assertIn("1", mismatch["output"]["review_notes"][0])
        self.assertEqual(part.read_bytes(), original.encode())
        self.assertFalse(self.approvals.exists())

        proposal["changes"] = [row]
        ambiguous = self.run_branch("author_polish", responses, {**user_input, "author_draft_verbatim": author + original})
        self.assertEqual(ambiguous["output"]["status"], "preflight_failed")
        self.assertIn("ambiguous in the external draft", ambiguous["output"]["review_notes"][0])
        pending = self.run_branch("author_polish", responses, user_input)
        self.assertEqual(pending["preview"]["comparisons"], [row])
        self.decide(pending, checkpoint_id=pending["checkpoint_id"],
                    user_input={"decisions": [{"id": "1", "decision": "ACCEPT"}]})
        self.assertEqual(part.read_bytes(), original.replace("10 nm", "11 nm").encode())

    def test_revision_binds_legacy_unnumbered_comparison_to_the_displayed_change_id(self):
        original = "厚度为 10 nm。\n"
        row = {"before": "10 nm", "after": "11 nm", "reason": "核对厚度"}
        part, proposal = self.section_proposal("revise", original, comparisons=[row], changes=[{**row, "id": "c1"}])
        responses = {
            "sol_revision_plan": {"outline": "核对引言"},
            "astra_review_r1": {"status": "ready", "candidates": [row]},
            "neon_revise_draft": {"status": "ready", "comparisons": [row]},
            "sol_prepare_revision": proposal,
        }
        pending = self.run_branch("revise", responses)
        self.assertEqual(pending["status"], "awaiting_human")
        self.assertEqual(pending["preview"]["comparisons"], [{**row, "id": "c1"}])
        self.decide(pending, checkpoint_id=pending["checkpoint_id"],
                    user_input={"decisions": [{"id": "c1", "decision": "ACCEPT"}]})
        self.assertEqual(part.read_bytes(), original.replace("10 nm", "11 nm").encode())

    def test_section_merge_gate_rejects_a_new_draft_sent_as_approval(self):
        old_text = "已经送审的定稿。\r\n"
        part, proposal = self.section_proposal("direct_apply", self.intro.decode(), mode="section_merge", final_text=old_text)
        pending = self.run_branch("direct_apply", {"sol_prepare_direct": proposal}, {
            "mode": "direct_apply", "section_id": "intro", "author_draft_verbatim": old_text,
        })
        for field in ("author_draft_verbatim", "unrecognized_new_author_draft"):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "decision=revise"):
                self.decide(pending, checkpoint_id=pending["checkpoint_id"], user_input={field: "作者刚提供的新稿"})
        with self.assertRaisesRegex(ValueError, "decision=revise"):
            self.decide(pending, checkpoint_id=pending["checkpoint_id"], user_input={
                "mode": "section_merge", "final_text": "作者刚提供的新稿",
            })
        self.assertEqual(part.read_bytes(), self.intro)
        self.assertFalse(self.approvals.exists())
        self.assertNotIn("sol_apply_write", self.calls)

    def test_direct_apply_blocks_model_rewrite_and_invalid_disk_baseline_before_gate(self):
        text = "逐字定稿\r\n"
        part, proposal = self.section_proposal("direct_apply", self.intro.decode(), mode="section_merge", final_text=text)
        user_input = json.dumps({"mode": "direct_apply", "section_id": "intro", "final_text": text}, ensure_ascii=False)
        cases = (
            ({**proposal, "final_text": "模型二次修改"}, "exact locked author text"),
            ({**proposal, "section_id": "other"}, "single section"),
        )
        for submitted, error in cases:
            result = self.run_branch("direct_apply", {"sol_prepare_direct": submitted}, user_input)
            self.assertEqual(result["output"]["status"], "preflight_failed")
            self.assertIn(error, result["output"]["review_notes"][0])
        part.write_bytes(b"changed on disk")
        result = self.run_branch("direct_apply", {"sol_prepare_direct": proposal}, user_input)
        self.assertEqual(result["output"]["status"], "preflight_failed")
        self.assertFalse(self.approvals.exists())
        self.assertFalse((self.project / "revisions").exists())

    def test_local_rework_reuses_review_renews_gate_and_preserves_locked_text(self):
        author = "# 引言\r\n作者原句。\r\n保留原句。\r\n"
        initial_reference = author.replace("作者原句。", "第一稿。")
        comparisons = [
            {"id": "7", "before": "作者原句。", "after": "第一稿。", "reason": "精炼", "protected_item_ids": ["nm"]},
            {"id": "1", "before": "保留原句。", "after": "保留原句。", "evidence": "作者决定"},
        ]
        part, old = self.section_proposal(
            "author_polish", self.intro.decode(), mode="section_merge", final_text=initial_reference,
            reference_section=initial_reference, comparisons=comparisons,
            review_notes=["作者保留原句。"],
        )
        local_text = initial_reference.replace("第一稿。", "返工定稿。")
        local_row = {**comparisons[0], "after": "返工定稿。"}
        local = {**old, "comparisons": [local_row, comparisons[1]], "final_text": local_text,
                 "reference_section": local_text, "review_notes": ["局部返工说明。"]}
        responses = {
            "sol_intake": {"mode": "author_polish", "author_draft_verbatim": "截断稿"},
            "astra_fact_check": {"status": "ready", "protected_items": ["单位 nm"], "code_trace_notes": ["J↔F"],
                                 "review_notes": ["建议补充定义。"]},
            "neon_author_polish": {"status": "ready", "comparisons": comparisons,
                                  "review_notes": ["建议补充定义。", "作者保留原句。"]},
            "sol_prepare_revision": old,
            "neon_local_rework": {"status": "ready", "comparisons": [local_row]},
            "sol_prepare_local_rework": local,
        }
        user_input = json.dumps({"mode": "author_polish", "section_id": "intro", "author_draft_verbatim": author},
                                ensure_ascii=False)
        pending = self.run_branch("author_polish", responses, user_input)
        for node in ("astra_fact_check", "neon_author_polish"):
            payload = self.contexts[node]["payload"]
            self.assertEqual(payload.get("intake", payload)["author_draft_verbatim"], author)
        self.assertEqual(pending["preview"]["review_notes"], ["建议补充定义。", "作者保留原句。"])
        request = {"action": "local_rework", "locked_items": ["1"], "rework_items": ["7"], "instruction": "只调整语气"}
        part.write_bytes(b"changed on disk")
        with self.assertRaisesRegex(ValueError, "parts/intro.md"):
            self.decide(pending, checkpoint_id=pending["checkpoint_id"], decision="revise", user_input=request)
        self.assertNotIn("neon_local_rework", self.calls)
        self.assertFalse(self.approvals.exists())
        part.write_bytes(self.intro)
        second = self.decide(pending, checkpoint_id=pending["checkpoint_id"], decision="revise", user_input=request)
        self.assertEqual(second["gate_id"], "gate_author_decision")
        self.assertNotEqual(second["checkpoint_id"], pending["checkpoint_id"])
        self.assertEqual(second["preview"], {**local, "review_notes": [*pending["preview"]["review_notes"], *local["review_notes"]]})
        self.assertEqual(self.calls, ["sol_intake", "astra_fact_check", "neon_author_polish", "sol_prepare_revision",
                                      "neon_local_rework", "sol_prepare_local_rework"])
        self.assertEqual(self.contexts["neon_local_rework"]["payload"]["facts"], responses["astra_fact_check"])
        self.assertEqual(part.read_bytes(), self.intro)
        self.assertFalse(self.approvals.exists())
        with self.assertRaisesRegex(ValueError, "already used"):
            self.decide(second, checkpoint_id=second["checkpoint_id"], decision="revise", user_input=request)
        result = self.decide(second, checkpoint_id=second["checkpoint_id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["output"]["next_step"], "await_author_section_signoff")
        self.assertEqual(part.read_bytes(), local_text.encode("utf-8"))

        part.write_bytes(self.intro)
        self.approvals = self.approvals.with_name("unused after rejected local rework")
        old["sequence"] = 2
        old["baselines"] = {path: self.baseline(path) for path in old["baselines"]}
        overlapping = {**comparisons[1], "after": "第一稿。\r\n保留原句。"}
        for initial_rows, revised_rows, error in (
            (comparisons, [local_row, {**comparisons[1], "after": "越界改写。"}], "locked comparison"),
            (comparisons, [{**local_row, "protected_item_ids": []}, comparisons[1]], "protected items"),
            ([comparisons[0], overlapping], [local_row, overlapping], "without overlap"),
        ):
            with self.subTest(error=error):
                responses["neon_author_polish"] = {"status": "ready", "comparisons": initial_rows}
                responses["sol_prepare_local_rework"] = {**local, "comparisons": revised_rows,
                                                         "sequence": 2, "baselines": old["baselines"]}
                pending = self.run_branch("author_polish", responses, user_input)
                blocked = self.decide(pending, checkpoint_id=pending["checkpoint_id"], decision="revise", user_input=request)
                self.assertIn(error, blocked["output"]["review_notes"][0])
                self.assertFalse(self.approvals.exists())
                self.assertEqual(part.read_bytes(), self.intro)

    def test_local_rework_blocks_changed_protected_values_units_and_text_under_the_same_ids(self):
        author = "膜厚为 2 nm，仅适用于真空条件。\n"
        row = {"id": "1", "before": author.strip(), "after": "膜厚为 2 nm，仅限真空条件。",
               "protected_item_ids": ["thickness", "scope"]}
        reference = row["after"] + "\n"
        part, original = self.section_proposal(
            "author_polish", self.intro.decode(), mode="section_merge", final_text=reference, reference_section=reference,
        )
        responses = {
            "astra_fact_check": {"status": "ready", "protected_items": [
                {"id": "thickness", "value": 2, "unit": "nm"}, {"id": "scope", "text": "仅限真空条件"},
            ]},
            "neon_author_polish": {"status": "ready", "comparisons": [row]},
            "sol_prepare_revision": original,
        }
        user_input = {"mode": "author_polish", "section_id": "intro", "author_draft_verbatim": author}
        rework = {"action": "local_rework", "rework_items": ["1"], "instruction": "缩短措辞"}
        for old, new in (("2 nm", "12 um"), ("2 nm", "12 nm"), ("2 nm", "2 um"),
                         ("2 nm", "1e2 nm"), ("2 nm", "2 nm-1"), ("2 nm", "2 nm/秒"),
                         ("仅限真空条件", "适用于全部条件")):
            with self.subTest(new=new):
                replacement = row["after"].replace(old, new)
                revised_row = {**row, "after": replacement}
                responses["neon_local_rework"] = {"status": "ready", "comparisons": [revised_row]}
                responses["sol_prepare_local_rework"] = {
                    **original, "comparisons": [revised_row], "final_text": replacement + "\n",
                    "reference_section": replacement + "\n",
                }
                pending = self.run_branch("author_polish", responses, user_input)
                blocked = self.decide(pending, checkpoint_id=pending["checkpoint_id"], decision="revise", user_input=rework)
                self.assertEqual(blocked["output"]["status"], "preflight_failed")
                error = blocked["output"]["review_notes"][0]
                for diagnostic in ("protected fact", "comparison 1", old, new):
                    self.assertIn(diagnostic, error)
                self.assertEqual(part.read_bytes(), self.intro)
                self.assertFalse(self.approvals.exists())

    def test_local_rework_clause_comma_entity_swap_and_valid_respectively_paraphrase(self):
        from workbench.workflow_v3 import _PAPER_QUANTITY, _paper_quantity_binding_changed

        protected = {"2 nm", "12 nm"}
        comma_before = "For A, the thickness was 2 nm. For B, the thickness was 12 nm."
        comma_swapped = "For B, the thickness was 2 nm. For A, the thickness was 12 nm."
        self.assertTrue(_paper_quantity_binding_changed(
            comma_before, comma_swapped,
            list(_PAPER_QUANTITY.finditer(comma_before)),
            list(_PAPER_QUANTITY.finditer(comma_swapped)),
            protected,
        ))

        resp_before = "The untreated and annealed films were 2 nm and 12 nm thick, respectively."
        resp_valid = "The annealed and untreated films were 12 nm and 2 nm thick, respectively."
        resp_swapped_only = "The annealed and untreated films were 2 nm and 12 nm thick, respectively."
        self.assertFalse(_paper_quantity_binding_changed(
            resp_before, resp_valid,
            list(_PAPER_QUANTITY.finditer(resp_before)),
            list(_PAPER_QUANTITY.finditer(resp_valid)),
            protected,
        ))
        self.assertTrue(_paper_quantity_binding_changed(
            resp_before, resp_swapped_only,
            list(_PAPER_QUANTITY.finditer(resp_before)),
            list(_PAPER_QUANTITY.finditer(resp_swapped_only)),
            protected,
        ))


if __name__ == "__main__":
    unittest.main()
