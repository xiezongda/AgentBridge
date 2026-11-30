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
from workbench.workflow_v3 import WorkflowV3Executor, validate_workflow_v3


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

    def run_branch(self, mode, responses):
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
                return wrapped({"mode": mode})
            if node_id == "sol_apply_write":
                approval = context["write_approval"]
                path = Path(approval["path"])
                self.assertEqual(path.parent, self.approvals)
                self.assertEqual(sha256(path.read_bytes()).hexdigest(), approval["record_sha256"])
                arguments = (path.parent, approval["op_id"], approval["record_sha256"])
                result = paper_revision_tx.apply(*arguments)
                verification = paper_revision_tx.verify(*arguments)
                self.assertTrue(verification["ok"])
                return wrapped({**result, "verification": verification})
            return wrapped(responses[node_id])

        self.executor = WorkflowV3Executor(self.registry, model_runner=respond)
        return self.executor.run(
            self.workflow, "Revise the requested paper section", flow_id=FLOW_ID,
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
        proposal = self.proposal("author_polish", section_id="intro", sequence=1, changes=[comparison],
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


if __name__ == "__main__":
    unittest.main()
