"""Exercise each standalone paper workflow path without calling models."""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import paper_revision_tx
from scripts.register_paper_flow import FLOW_ID, TEMPLATE_PATH
from workbench.adapters import AGY_TEXT_ONLY_NOTE, AdapterRegistry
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
        self.legacy_workflow = deepcopy(self.workflow)
        self.legacy_workflow.pop("prior_sections_context", None)
        self.legacy_workflow.pop("journal_style_context", None)
        self.registry = SharedRegistryBridge(root / "registry.json")
        self.calls = []
        self.contexts = {}
        self.prompts = {}
        self.cli_calls = {}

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

    def run_branch(self, mode, responses, user_input="Revise the requested paper section", *,
                   adapter=False, workflow=None):
        self.calls.clear()
        self.contexts.clear()
        self.prompts.clear()
        self.cli_calls.clear()

        def response(node_id, approval=None):
            if node_id == "sol_intake":
                return responses.get(node_id, {"mode": mode})
            if node_id == "sol_apply_write":
                path = Path(approval["path"])
                self.assertEqual(path.parent, self.approvals)
                self.assertEqual(sha256(path.read_bytes()).hexdigest(), approval["op_id"])
                self.assertNotIn("record_sha256", approval)
                if node_id in responses:
                    return {**responses[node_id], "op_id": approval["op_id"]}
                arguments = (path.parent, approval["op_id"])
                result = paper_revision_tx.apply(*arguments)
                verification = paper_revision_tx.verify(*arguments)
                self.assertTrue(verification["ok"])
                return {**result, "verification": verification}
            reply = responses[node_id]
            return reply() if callable(reply) else reply

        def respond(node, resolved, _prompt, context):
            node_id = node["id"]
            self.calls.append(node_id)
            self.contexts[node_id] = context
            self.assertEqual(resolved["card_id"], node["config"]["card_id"])
            self.assertFalse(context["history"])
            self.assertEqual("thread_context" in context, node_id == "sol_intake")
            return wrapped(response(node_id, context.get("write_approval")))

        def run_cli(argv, *, input_text, node_id):
            self.cli_calls[node_id] = (argv, input_text)
            output = wrapped(response(node_id))
            if input_text is None:
                return 0, json.dumps({"response": output}), ""
            terminal = {"event": "result", "result": {"status": "SUCCESS", "response": output}}
            return 0, json.dumps(terminal) + "\n", ""

        class FixtureAdapter(AdapterRegistry):
            def invoke(adapter_self, card, prompt, *, node_id, before_attempt, **kwargs):
                self.calls.append(node_id)
                self.prompts[node_id] = prompt
                if card["provider"] == "agy_cli":
                    return super().invoke(card, prompt, node_id=node_id, before_attempt=before_attempt, **kwargs)
                before_attempt()
                payload = self.prompt_data(node_id)
                return {"output_text": wrapped(response(node_id, payload.get("write_approval")))}

        self.running_workflow = workflow if workflow is not None else (self.workflow if adapter else self.legacy_workflow)
        if adapter:
            self.executor = WorkflowV3Executor(self.registry, adapter_registry=FixtureAdapter(process_runner=run_cli))
        else:
            self.executor = WorkflowV3Executor(self.registry, model_runner=respond)
        return self.executor.run(
            self.running_workflow, user_input, flow_id=FLOW_ID,
            workdir=str(self.project), history=[{"user": "Complete old draft"}],
            thread_context=[{"summary": "Author requested a focused review"}],
        )

    def prompt_data(self, node_id):
        return json.loads(self.prompts[node_id].rsplit("\n\n", 1)[-1])

    def write_style(self):
        sections = ("Abstract", "Introduction", "Methods", "Results", "Discussion", "Conclusion", "Supplement")
        whole_card = (
            "\ufeff## Meta & Samples  \r\nMETA-SENTINEL\r\n"
            "## Section Map\r\n- intro -> introduction\r\n"
            "## Global & Anti-AI\r\n- GLOBAL-SENTINEL：保留公式 $x=\\sqrt{2}$ 与引号 \"A\"。\r\n"
            "## Reading notes\r\nADJACENT-SENTINEL\r\n"
            + "".join(f"## Section: {section}\r\n- {section.upper()}-SENTINEL：保留逐项证据。\r\n"
                      for section in sections)
        )
        path = self.project / "journal_style_profile.md"
        path.write_bytes(whole_card.encode("utf-8"))
        return path

    def decide(self, pending, **arguments):
        return self.executor.resume(
            self.running_workflow, pending["checkpoint"], approval_dir=self.approvals,
            **arguments,
        )

    def partition_paper(self, parts):
        source, sections = b"", []
        for section_id, text in parts.items():
            start = len(source)
            source += text.encode("utf-8")
            sections.append({"section_id": section_id, "start_byte": start, "end_byte": len(source)})
        self.source.write_bytes(source)
        partition = self.run_branch("partition", {"sol_partition": self.proposal("partition", sections=sections)})
        self.assertEqual(self.decide(partition, checkpoint_id=partition["checkpoint_id"])["output"]["status"], "written")

    def approve_section(self, section_id, original, final):
        _, proposal = self.section_proposal(
            "direct_apply", original, section_id=section_id, mode="section_merge", final_text=final,
        )
        approved = self.run_branch("direct_apply", {"sol_prepare_direct": proposal}, {
            "mode": "direct_apply", "section_id": section_id, "author_draft_verbatim": final,
        })
        self.assertEqual(self.decide(approved, checkpoint_id=approved["checkpoint_id"])["output"]["status"], "written")

    def create_ordered_paper(self, method_background="建模背景。"):
        method_quote = "孔隙仅在 2 nm 阈值下统计。  \n适用条件为 373 K。"
        methods = ("# 方法\r\n\r\n扫描说明。\r\n\r\n" + method_quote.replace("\n", "\r\n")
                   + f"\r\n\r\n{method_background}\r\n")
        parts = {
            "methods": methods,
            "results": "# 结果\r\n\r\n薄膜结果段。\r\n\r\n结果末段。\r\n",
            "intro": self.intro.decode(),
            "abstract": "# 摘要\r\n\r\n尚未审定的后续章节。\r\n",
        }
        self.partition_paper(parts)
        for section_id, before, after in (
            ("methods", "扫描说明。", "已批准扫描说明。"),
            ("results", "结果末段。", "已批准结果末段。"),
        ):
            text = parts[section_id]
            self.approve_section(section_id, text, text.replace(before, after))
        self.approvals = self.approvals.with_name("test approvals")
        return {"section_id": "methods", "start_line": 5, "end_line": 6, "quote": method_quote}

    def test_scope_limits_and_only_one_write_node(self):
        self.assertEqual(self.workflow["schedule"], {
            "max_calls_per_turn": 10, "max_context_chars": 120000, "default_max_retries": 0,
            "omit_skipped_inputs": True, "fail_on_compaction": True, "turn_timeout_s": 14400,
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
        style_consumers = [
            "sol_revision_plan", "astra_review_r1", "sol_search_once", "sol_auto_fix_once", "astra_review_r2",
            "neon_revise_draft", "astra_fact_check", "neon_author_polish", "sol_prepare_revision",
            "neon_local_rework", "sol_prepare_local_rework",
        ]
        self.assertEqual(self.workflow["journal_style_context"], {"max_chars": 2000, "consumers": style_consumers})
        self.assertFalse(self.workflow.get("require_explicit_workdir", False))
        for node_id in style_consumers:
            with self.subTest(node_id=node_id):
                prompt = models[node_id]["system_prompt"]
                self.assertIn("作者本轮明确指令", prompt)
                self.assertIn("运行时 journal_style_context", prompt)
                self.assertIn("通用反 AI 写作原则", prompt)
                self.assertIn("中英文高频套话", prompt)
                self.assertIn("Notably", prompt)
                self.assertIn("三点排比", prompt)
                self.assertIn("文字让位给公式", prompt)
                self.assertIn("工程自检", prompt)
                self.assertIn("避免重述前文已定稿参数", prompt)
                self.assertIn("放到讨论或补充材料而非方法节末尾", prompt)
                self.assertNotIn("1500", prompt)
        tampered = deepcopy(self.workflow)
        tampered["journal_style_context"]["consumers"].append("sol_apply_write")
        with self.assertRaisesRegex(ValueError, "journal_style_context"):
            validate_workflow_v3(tampered)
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
        self.write_style()
        proposal = self.proposal("partition", sections=[
            {"section_id": "intro", "start_byte": 0, "end_byte": len(self.intro)},
            {"section_id": "results", "start_byte": len(self.intro), "end_byte": len(self.intro + self.results)},
        ])
        pending = self.run_branch("partition", {"sol_partition": proposal}, adapter=True)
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
        self.assertTrue(all("journal_style_context" not in self.prompt_data(node) for node in self.calls))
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

    def test_revise_adapter_keeps_verified_middle_lines_across_ready_search_and_fix(self):
        middle = self.create_ordered_paper()
        self.write_style()
        bad_quote = {**middle, "quote": "伪造的正文证据。"}
        second_quote = {**middle, "start_line": 8, "end_line": 8, "quote": "建模背景。"}
        row = {"id": "1", "before": "原有论证。", "after": "修订后的论证。"}
        part, proposal = self.section_proposal("revise", self.intro.decode(), changes=[row], comparisons=[row])
        for status, followup in (("ready", None), ("need_sol", "sol_search_once"), ("auto_fix", "sol_auto_fix_once")):
            with self.subTest(status=status):
                first = {"status": status, "protected_items": ["首轮保护项"], "candidates": [row]}
                second = {"status": "ready", "protected_items": ["复审保护项"], "candidates": [row]}
                pending = self.run_branch("revise", {
                    "sol_intake": {"mode": "revise", "section_id": "intro"},
                    "sol_revision_plan": {"prior_sections_delta": [middle, bad_quote],
                                          "nested": {"journal_style_context": "ECHO-SENTINEL"}},
                    "astra_review_r1": {**first, "prior_sections_delta": [middle]},
                    "sol_search_once": {"prior_sections_delta": [second_quote]},
                    "sol_auto_fix_once": {"prior_sections_delta": [second_quote]},
                    "astra_review_r2": second,
                    "neon_revise_draft": {"status": "ready", "comparisons": [row]},
                    "sol_prepare_revision": proposal,
                }, {"mode": "revise", "section_id": "intro"}, adapter=True)

                expected = ["sol_intake", "sol_revision_plan", "astra_review_r1"]
                if followup:
                    expected.extend((followup, "astra_review_r2"))
                expected.extend(("neon_revise_draft", "sol_prepare_revision"))
                self.assertEqual(self.calls, expected)
                self.assertNotIn("prior_sections_context", self.prompt_data("sol_intake"))
                self.assertNotIn("journal_style_context", self.prompt_data("sol_intake"))
                for node in expected[1:]:
                    data = self.prompt_data(node)
                    self.assertIn("prior_sections_context", data)
                    self.assertNotIn("prior_sections_delta", json.dumps(data["input"], ensure_ascii=False))
                    self.assertNotIn("history", data)
                    self.assertNotIn("thread_context", data)
                    self.assertEqual(self.prompts[node].count('"journal_style_context":'), 1)
                    self.assertEqual(data["journal_style_context"]["matched_section_types"], ["introduction"])
                    for marker in ("INTRODUCTION-SENTINEL", "GLOBAL-SENTINEL"):
                        self.assertIn(marker, self.prompts[node])
                    for marker in ("META-SENTINEL", "ADJACENT-SENTINEL", "RESULTS-SENTINEL", "ECHO-SENTINEL"):
                        self.assertNotIn(marker, self.prompts[node])
                self.assertNotIn("journal_style_context", pending["preview"])
                neon = self.prompt_data("neon_revise_draft")
                self.assertEqual(neon["input"], second if followup else first)
                context = neon["prior_sections_context"]
                self.assertEqual([row["section_id"] for row in context["sections"]],
                                 ["methods", "results", "intro", "abstract"])
                self.assertEqual([row["state"] for row in context["sections"][:2]], ["committed_clean", "committed_clean"])
                self.assertEqual(context["adjacent"]["section_id"], "results")
                self.assertEqual(context["adjacent"]["paragraph"]["text"], "已批准结果末段。\r\n")
                self.assertEqual(context["adjacent"]["paragraph"]["start_line"], 5)
                self.assertEqual([item["quote"] for item in context["items"]],
                                 [second_quote["quote"], middle["quote"]] if followup else [middle["quote"]])
                self.assertNotIn("尚未审定的后续章节。", self.prompts["neon_revise_draft"])
                self.assertEqual(pending["status"], "awaiting_human")
                self.assertNotIn("prior_sections_context", pending["preview"])
                self.assertNotIn("prior_sections_delta", pending["preview"])
                self.assertEqual(part.read_bytes(), self.intro)
                self.assertFalse(self.approvals.exists())

    def test_adapter_expands_atomic_excerpt_and_drops_source_drift_between_model_calls(self):
        middle = self.create_ordered_paper()
        partial = {**middle, "end_line": 5, "quote": middle["quote"].split("\n")[0]}
        result_quote = {"section_id": "results", "start_line": 3, "end_line": 3, "quote": "薄膜结果段。"}

        def review():
            context = self.prompt_data("astra_review_r1")["prior_sections_context"]
            self.assertEqual(context["adjacent"]["state"], "committed_clean")
            self.assertEqual(context["adjacent"]["paragraph"]["text"], "已批准结果末段。\r\n")
            items = {item["section_id"]: item for item in context["items"]}
            self.assertEqual(items["results"]["quote"], result_quote["quote"])
            for key, value in middle.items():
                self.assertEqual(items["methods"][key], value)
            results = self.project / "parts" / "results.md"
            results.write_bytes(results.read_bytes().replace("薄膜结果段。".encode(), "手工修改的结果。".encode()))
            return {"status": "ready", "protected_items": ["使用归档证据"]}

        neon = "neon_revise_draft"
        output = self.run_branch("revise", {
            "sol_intake": {"mode": "revise", "section_id": "intro"},
            "sol_revision_plan": {"prior_sections_delta": [partial, result_quote]},
            "astra_review_r1": review,
            neon: {"status": "missing_evidence"},
        }, {"mode": "revise", "section_id": "intro"}, adapter=True)
        self.assertEqual(output["output"], {"status": "missing_evidence"})
        context = self.prompt_data(neon)["prior_sections_context"]
        self.assertEqual(context["adjacent"]["section_id"], "results")
        self.assertEqual(context["adjacent"]["state"], "manual_drift")
        self.assertIsNone(context["adjacent"]["paragraph"])
        self.assertEqual([item["quote"] for item in context["items"]], [middle["quote"]])
        self.assertNotIn(result_quote["quote"], self.prompts[neon])
        self.assertNotIn("手工修改的结果。", self.prompts[neon])

    def test_author_polish_adapter_supplies_exact_disk_or_external_draft_and_uses_appropriate_agy_transport(self):
        paragraph = "背景长段落标记。" * 1000
        middle = self.create_ordered_paper(paragraph)
        oversize = {**middle, "start_line": 8, "end_line": 8, "quote": paragraph}
        neon = "neon_author_polish"
        short = "# 引言\r\n作者逐字提交。  \r\n"
        long = short + ('引用 "阈值" C:\\稿件\\ ⟨α⟩ 💡。\r\n' * 1000) + "作者结尾。\r\n"
        file = self.project / "author.md"
        file.write_bytes(long.encode("utf-8"))
        cases = (({}, None, False), ({"author_draft_verbatim": short}, short, False),
                 ({"author_draft_path": file.name}, long, True))
        for draft, exact, stream in cases:
            with self.subTest(source=list(draft)):
                result = self.run_branch("author_polish", {
                    "sol_intake": {"mode": "author_polish", "section_id": "intro"},
                    "astra_fact_check": {"status": "ready", "prior_sections_delta": [oversize, middle]},
                    neon: {"status": "missing_evidence"},
                }, {"mode": "author_polish", "section_id": "intro", **draft}, adapter=True)
                context = self.prompt_data(neon)
                cross_section = context["prior_sections_context"]
                self.assertEqual([item["quote"] for item in cross_section["items"]], [middle["quote"]])
                self.assertEqual(cross_section["omitted"]["items"], 1)
                self.assertNotIn("背景长段落标记。", self.prompts[neon])
                self.assertEqual(context["input"]["facts"], {"status": "ready"})
                self.assertNotIn("author_polish_draft", self.prompt_data("astra_fact_check"))
                if exact is None:
                    self.assertEqual(context["author_polish_draft"], {
                        "source": "disk_current", "path": "parts/intro.md", "text": self.intro.decode(),
                    })
                    self.assertNotIn("author_draft_verbatim", context["input"]["intake"])
                else:
                    self.assertEqual(context["input"]["intake"]["author_draft_verbatim"], exact)
                    self.assertNotIn("author_polish_draft", context)
                    self.assertEqual(self.prompts[neon].count(json.dumps(exact, ensure_ascii=False)), 1)
                argv, stdin = self.cli_calls[neon]
                expected_prompt = self.prompts[neon] + AGY_TEXT_ONLY_NOTE
                self.assertLess(len(subprocess.list2cmdline(argv).encode("utf-16-le")) // 2, 15_000)
                self.assertNotIn("--resume", argv)
                if stream:
                    utf8 = stdin.encode("utf-8")
                    self.assertGreaterEqual(len(expected_prompt), 15_000)
                    self.assertEqual(utf8.count(b"\n"), 1)
                    self.assertEqual(json.loads(utf8.decode("utf-8")), {
                        "event": "user", "message": {"content": expected_prompt},
                    })
                    self.assertIn("--print=", argv)
                    self.assertNotIn("作者结尾。", subprocess.list2cmdline(argv))
                else:
                    self.assertIsNone(stdin)
                    self.assertEqual(argv[-2:], ["--print", expected_prompt])
                self.assertEqual(result["output"], {"status": "missing_evidence"})
                self.assertFalse(self.approvals.exists())

    def test_strict_budget_stops_before_launching_adapter_with_oversized_required_input(self):
        self.create_ordered_paper()
        self.write_style()
        with self.assertRaises(WorkflowNodeExecutionError) as raised:
            self.run_branch("author_polish", {}, "原" * 120_001, adapter=True)
        self.assertEqual(raised.exception.node_id, "sol_intake")
        self.assertEqual(self.calls, [])
        with self.assertRaises(WorkflowNodeExecutionError) as raised:
            self.run_branch("author_polish", {
                "sol_intake": {"mode": "author_polish", "section_id": "intro"},
                "astra_fact_check": {"status": "ready", "facts": ["证" * 120_001]},
            }, {"mode": "author_polish", "section_id": "intro"}, adapter=True)
        self.assertEqual(raised.exception.node_id, "neon_author_polish")
        self.assertIn("120000", str(raised.exception))
        self.assertEqual(self.calls, ["sol_intake", "astra_fact_check"])
        self.assertFalse(self.cli_calls)
        self.assertFalse(self.approvals.exists())

    def test_fifteen_approved_long_sections_keep_exact_required_prompt_and_bounded_excerpts(self):
        equation = r"仅在 $T=373\,\mathrm{K}$ 时使用 $\ell=(D/F)^{1/4}$，校准阈值为 2 nm。"
        table = "| 温度 | 阈值 |\n|---|---|\n| 373 K | 2 nm |"
        method = equation + "\n" + table
        closing = "本节证据仅适用于 373 K 下的对照模拟。"
        parts, background = {}, {}
        for position in range(1, 16):
            section = "abstract" if position == 1 else f"topic_{position:02d}"
            background[section] = f"第 {position} 节正文。" + "沉积温度、扩散尺度与薄膜形貌的观察。" * 160
            parts[section] = (f"# 章节 {position}\r\n\r\n初稿说明。\r\n\r\n{background[section]}\r\n\r\n"
                              + method.replace("\n", "\r\n") + f"\r\n\r\n{closing}\r\n")
        self.partition_paper(parts)
        for section, original in parts.items():
            self.approve_section(section, original, original.replace("初稿说明。", "完成证据核对。"))
        self.approvals = self.approvals.with_name("test approvals")

        anchor = {"section_id": "topic_03", "start_line": 7, "end_line": 10, "quote": method}
        larger = [{"section_id": section, "start_line": 5, "end_line": 5, "quote": quote}
                  for section, quote in background.items() if section != "topic_15"]
        long_draft = ("# 作者当前稿\r\n\r\n" + ("作者逐字正文与实质限定。" * 12_000)[:114_000]
                      + "\r\n\r\n" + method.replace("\n", "\r\n") + "\r\n")
        draft_path = self.project / "pressure-draft.md"
        draft_path.write_bytes(long_draft.encode("utf-8"))
        neon = "neon_author_polish"
        stop = {"status": "missing_evidence"}
        replies = {"astra_fact_check": {"status": "ready", "prior_sections_delta": [anchor, *larger]}, neon: stop}
        result = self.run_branch("author_polish", replies, {
            "mode": "author_polish", "section_id": "topic_15", "author_draft_path": draft_path.name,
        }, adapter=True)
        self.assertEqual(result["output"], stop)
        prompt = self.prompts[neon]
        self.assertGreater(len(prompt), 116_000)
        self.assertLessEqual(len(prompt + AGY_TEXT_ONLY_NOTE), 120_000)
        _, stdin = self.cli_calls[neon]
        self.assertEqual(json.loads(stdin.encode("utf-8"))["message"]["content"], prompt + AGY_TEXT_ONLY_NOTE)
        data = self.prompt_data(neon)
        self.assertEqual(data["input"]["intake"]["author_draft_verbatim"], long_draft)
        context = data["prior_sections_context"]
        self.assertLessEqual(len(json.dumps(context, ensure_ascii=False, separators=(",", ":"))), 6000)
        self.assertEqual([row["section_id"] for row in context["sections"]], list(parts))
        self.assertTrue(all(row["state"] == "committed_clean" for row in context["sections"]))
        self.assertEqual(context["adjacent"]["section_id"], "topic_14")
        paragraph = context["adjacent"]["paragraph"]["text"]
        self.assertEqual(paragraph, closing + "\r\n")
        self.assertLessEqual(len(paragraph), 800)
        self.assertIn(("topic_03", method), [(item["section_id"], item["quote"]) for item in context["items"]])
        self.assertNotIn(background["topic_15"], prompt)
        for item in context["items"]:
            self.assertIn(item["quote"], {method, background[item["section_id"]]})
        self.assertEqual(len(context["items"]) + context["omitted"]["items"], len(larger) + 1)
        event = next(row for row in result["trace"] if row["node_id"] == neon and row["event"] == "completed")
        self.assertIs(event["prompt_compacted"], False)
        self.assertEqual(event["prompt_chars"], len(prompt))

        self.write_style()
        result = self.run_branch("author_polish", replies, {
            "mode": "author_polish", "section_id": "topic_15", "author_draft_path": draft_path.name,
            "section_types": ["results", "discussion"],
        }, adapter=True)
        prompt = self.prompts[neon]
        data = self.prompt_data(neon)
        self.assertEqual(data["input"]["intake"]["author_draft_verbatim"], long_draft)
        self.assertLessEqual(len(json.loads(self.cli_calls[neon][1])["message"]["content"]), 120_000)
        self.assertIn(("topic_03", method),
                      [(row["section_id"], row["quote"]) for row in data["prior_sections_context"]["items"]])
        style = data["journal_style_context"]
        self.assertEqual(style["matched_section_types"], ["results", "discussion"])
        self.assertEqual(set(style["section_rules"]), {"results", "discussion"})
        trace = next(row for row in result["trace"] if row["node_id"] == neon and row["event"] == "completed")
        self.assertFalse(trace["prompt_compacted"])
        for key, limit in (("prior_sections_context", 6000), ("journal_style_context", 2000)):
            size = len(json.dumps({key: data[key]}, ensure_ascii=False, separators=(",", ":"))) - 1
            self.assertLessEqual(size, limit)
            if key == "journal_style_context":
                self.assertEqual(trace[key]["used_chars"], size)
                self.assertLessEqual(size, trace[key]["effective_max_chars"])

        counterpart = "同一 373 K 校准条件采用 9 nm 阈值。"
        later = {**anchor, "section_id": "topic_15", "conflict": {
            "source": "draft", "quote": counterpart, "summary": "同一条件下，已批准阈值为 2 nm，摘要拟稿写为 9 nm。",
        }}
        replies["astra_fact_check"] = {"status": "ready", "prior_sections_delta": [later]}
        self.run_branch("author_polish", replies, {
            "mode": "author_polish", "section_id": "abstract", "author_draft_verbatim": "# 摘要\r\n" + counterpart,
        }, adapter=True)
        first = self.prompt_data(neon)["prior_sections_context"]
        self.assertIsNone(first["adjacent"])
        self.assertEqual(first["sections"][-1]["position"], "later")
        conflict, = first["conflicts"]
        self.assertEqual(conflict["locked"]["section_id"], "topic_15")
        self.assertEqual(conflict["locked"]["quote"], method)
        self.assertEqual(conflict["other"]["quote"], counterpart)
        self.assertFalse(self.approvals.exists())

    def test_order_is_required_only_for_enabled_revision_snapshot(self):
        part = self.project / "parts" / "intro.md"
        part.parent.mkdir()
        part.write_bytes(self.intro)
        responses = {
            "sol_intake": {"mode": "author_polish", "section_id": "intro"},
            "astra_fact_check": {"status": "ready"},
            "neon_author_polish": {"status": "missing_evidence", "unresolved": ["需补充证据。"]},
        }
        request = {"mode": "author_polish", "section_id": "intro"}
        blocked = self.run_branch("author_polish", responses, request, adapter=True)
        self.assertEqual(blocked["output"]["mode"], "missing_evidence")
        self.assertTrue(blocked["output"]["missing_evidence"])
        self.assertEqual(self.calls, ["sol_intake"])

        legacy = self.run_branch("author_polish", responses, request, adapter=True, workflow=self.legacy_workflow)
        self.assertEqual(legacy["output"], responses["neon_author_polish"])
        self.assertEqual(self.calls, ["sol_intake", "astra_fact_check", "neon_author_polish"])
        for node in self.calls:
            self.assertNotIn("prior_sections_context", self.prompt_data(node))
            self.assertNotIn("author_polish_draft", self.prompt_data(node))

    def test_style_context_without_prior_context_and_invalid_card_diagnostic(self):
        style_path = self.write_style()
        workflow = deepcopy(self.workflow)
        workflow.pop("prior_sections_context")
        current = self.project / "parts" / "003_custom.md"
        current.parent.mkdir()
        current.write_bytes(b"**Abstract:** Clear claim.\r\n")
        request = {"mode": "author_polish", "section_id": "003_custom"}
        replies = {
            "sol_intake": request, "astra_fact_check": {"status": "ready"},
            "neon_author_polish": {"status": "missing_evidence"},
        }
        self.assertEqual(self.run_branch("author_polish", replies, request, adapter=True, workflow=workflow)["status"],
                         "completed")
        data = self.prompt_data("neon_author_polish")
        self.assertNotIn("prior_sections_context", data)
        self.assertEqual(data["journal_style_context"]["matched_section_types"], ["abstract"])
        self.assertEqual(data["author_polish_draft"]["text"], current.read_bytes().decode())
        current.write_bytes(b"# References\r\n")
        self.run_branch("author_polish", replies, request, adapter=True, workflow=workflow)
        style = self.prompt_data("neon_author_polish")["journal_style_context"]
        self.assertEqual(style["matched_section_types"], [])
        self.assertEqual(style["section_rules"], {})
        self.assertTrue(style["fallback"])
        style_path.write_bytes(b"\xff")
        result = self.run_branch("author_polish", replies, request, adapter=True, workflow=workflow)
        self.assertNotIn("journal_style_context", self.prompt_data("neon_author_polish"))
        self.assertIn("UTF-8", str(next(row for row in result["trace"] if row["event"] == "diagnostics")))

    def test_retry_uses_frozen_style_and_next_turn_reads_author_edit(self):
        card = self.write_style()
        workflow = deepcopy(self.workflow)
        workflow.pop("prior_sections_context")
        request = {"mode": "author_polish", "section_id": "intro", "author_draft_verbatim": self.intro.decode()}
        should_fail = True

        def polish():
            if should_fail:
                raise RuntimeError("transient fixture failure")
            return {"status": "missing_evidence"}

        replies = {"sol_intake": request, "astra_fact_check": {"status": "ready"}, "neon_author_polish": polish}
        with self.assertRaises(WorkflowNodeExecutionError) as raised:
            self.run_branch("author_polish", replies, request, adapter=True, workflow=workflow)
        frozen_style = self.prompt_data("neon_author_polish")["journal_style_context"]
        card.write_bytes(card.read_bytes().replace(b"GLOBAL-SENTINEL", b"NEXT-TURN-SENTINEL"))
        should_fail = False
        result = self.executor.retry(self.running_workflow, raised.exception.checkpoint)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.prompt_data("neon_author_polish")["journal_style_context"], frozen_style)
        self.assertEqual(self.calls.count("sol_intake"), 1)
        self.run_branch("author_polish", replies, request, adapter=True, workflow=workflow)
        self.assertIn("NEXT-TURN-SENTINEL", self.prompts["neon_author_polish"])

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

    def test_author_fact_check_routes_ready_and_missing_evidence(self):
        prompt = next(node["config"]["system_prompt"] for node in self.workflow["nodes"]
                      if node["id"] == "astra_fact_check")
        self.assertIn("证据足以核查关键事实时返回 status=ready", prompt)
        self.assertIn("关键事实确实无从核查时返回 status=missing_evidence", prompt)

        for status in ("ready", "missing_evidence"):
            with self.subTest(status=status):
                unresolved = {"status": "missing_evidence", "unresolved": ["缺少图 1 的标尺"]}
                facts = {"status": status, "facts": ["查得单位为 nm"]} if status == "ready" else unresolved
                result = self.run_branch("author_polish", {
                    "astra_fact_check": facts,
                    "neon_author_polish": unresolved,
                })
                expected_calls = ["sol_intake", "astra_fact_check"]
                if status == "ready":
                    expected_calls.append("neon_author_polish")
                    self.assertEqual(self.contexts["neon_author_polish"]["payload"]["facts"], facts)
                self.assertEqual(self.calls, expected_calls)
                self.assertEqual(result["status"], "completed")
                self.assertEqual(result["output"], unresolved)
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

    def section_proposal(self, source_mode, original, *, section_id="intro", **fields):
        relative = f"parts/{section_id}.md"
        part = self.project / relative
        part.parent.mkdir(exist_ok=True)
        part.write_bytes(original.encode("utf-8"))
        proposal = self.proposal(source_mode, section_id=section_id, sequence=1, source_mode=source_mode, **fields)
        proposal["baselines"] = {path: self.baseline(path) for path in (*proposal["baselines"], relative)}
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
        pending = runtime.start_session({"id": FLOW_ID, "workflow": self.legacy_workflow}, draft_input, workdir=self.project)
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
        self.write_style()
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
            }, ensure_ascii=False), adapter=True)
            self.assertEqual(pending["gate_id"], "gate_author_decision")
            self.assertEqual(pending["preview"]["final_text"], text)
            self.assertEqual(self.calls, ["sol_intake", "sol_prepare_direct"])
            direct = self.prompt_data("sol_prepare_direct")
            self.assertEqual(direct["input"]["intake"]["author_draft_verbatim"], text)
            self.assertNotIn("prior_sections_context", direct)
            self.assertNotIn("journal_style_context", direct)
            self.assertNotIn("author_polish_draft", direct)
            self.assertEqual(part.read_bytes(), self.intro)
            self.assertFalse(self.approvals.exists())
        for disallowed in ({"action": "local_rework"}, {"mode": "section_merge", "final_text": "二次改写"}):
            with self.assertRaises(ValueError):
                self.decide(pending, checkpoint_id=pending["checkpoint_id"], user_input=disallowed)
            self.assertFalse(self.approvals.exists())
        result = self.decide(pending, checkpoint_id=pending["checkpoint_id"])
        self.assertEqual(self.calls, ["sol_intake", "sol_prepare_direct", "sol_apply_write"])
        writer = self.prompt_data("sol_apply_write")
        self.assertEqual(set(writer), {"input", "write_approval"})
        self.assertIsNone(writer["input"])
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

    def test_local_rework_adapter_reuses_context_and_approval_redisplays_drift(self):
        middle = self.create_ordered_paper()
        card = self.write_style()
        brief_quote = "同为 373 K，简报给出的孔隙阈值为 4 nm。"
        brief = self.project / "paper_brief.md"
        brief.write_bytes(("# 简报\r\n" + brief_quote + "\r\n").encode())
        conflict = {**middle, "conflict": {
            "source": "paper_brief.md", "quote": brief_quote, "summary": "同一温度下的统计阈值为 2 nm 或 4 nm。",
        }}
        draft_quote = "同为 373 K，作者原稿给出的孔隙阈值为 6 nm。"
        draft_conflict = {**middle, "conflict": {
            "source": "draft", "quote": draft_quote, "summary": "同一条件下作者原稿的 6 nm 阈值与归档记录不同。",
        }}
        unsupported = {**middle, "conflict": {
            "source": "draft", "quote": "不存在的草稿摘录。", "summary": "伪造的冲突。",
        }}
        author = f"# 引言\r\n{draft_quote}\r\n保留原句。\r\n"
        rows = [{"id": "1", "before": draft_quote, "after": "第一稿。"},
                {"id": "2", "before": "保留原句。", "after": "保留原句。"}]
        reference = author.replace(rows[0]["before"], rows[0]["after"])
        part, proposal = self.section_proposal(
            "author_polish", self.intro.decode(), mode="section_merge", final_text=reference,
            reference_section=reference, comparisons=rows,
        )
        local_row = {**rows[0], "after": "返工后定稿。"}
        local_text = reference.replace(rows[0]["after"], local_row["after"])
        local = {**proposal, "comparisons": [local_row, rows[1]], "reference_section": local_text,
                 "final_text": local_text}
        facts = {"status": "ready", "protected_items": ["统计条件为 373 K"]}

        def local_edit():
            cross_section = self.prompt_data("neon_local_rework")["prior_sections_context"]
            self.assertEqual([row["other"]["quote"] for row in cross_section["conflicts"]], [brief_quote])
            brief.write_bytes("# 简报\r\n作者已撤回旧阈值。\r\n".encode())
            return {"status": "ready", "comparisons": [local_row]}

        pending = self.run_branch("author_polish", {
            "sol_intake": {"mode": "author_polish", "section_id": "intro"},
            "astra_fact_check": {**facts, "prior_sections_delta": [conflict, draft_conflict, unsupported]},
            "neon_author_polish": {"status": "ready", "comparisons": rows, "reference_section": reference},
            "sol_prepare_revision": proposal,
            "neon_local_rework": local_edit,
            "sol_prepare_local_rework": local,
        }, {"mode": "author_polish", "section_id": "intro", "author_draft_verbatim": author}, adapter=True)
        self.assertEqual(pending["status"], "awaiting_human")
        first_style = self.prompt_data("neon_author_polish")["journal_style_context"]
        card.write_bytes(card.read_bytes().replace(b"GLOBAL-SENTINEL", b"NEXT-TURN-SENTINEL"))
        polish_context = self.prompt_data("neon_author_polish")["prior_sections_context"]
        self.assertEqual({row["other"]["quote"] for row in polish_context["conflicts"]}, {brief_quote, draft_quote})
        notes = "\n".join(pending["preview"]["review_notes"])
        for expected in ("parts/methods.md:L5", "paper_brief.md:L2", conflict["conflict"]["summary"]):
            self.assertIn(expected, notes)
        self.assertNotIn(unsupported["conflict"]["summary"], notes)
        self.assertNotIn(draft_conflict["conflict"]["summary"], notes)
        self.assertNotIn("prior_sections_context", pending["preview"])
        request = {"action": "local_rework", "locked_items": ["2"], "rework_items": ["1"], "instruction": "缩短句子"}
        reworked = self.decide(pending, checkpoint_id=pending["checkpoint_id"], decision="revise", user_input=request)
        self.assertEqual(reworked["status"], "awaiting_human")
        self.assertNotEqual(reworked["checkpoint_id"], pending["checkpoint_id"])
        self.assertEqual(reworked["preview"]["comparisons"], [local_row, rows[1]])
        self.assertEqual(self.calls, ["sol_intake", "astra_fact_check", "neon_author_polish", "sol_prepare_revision",
                                      "neon_local_rework", "sol_prepare_local_rework"])
        self.assertEqual(self.prompt_data("neon_local_rework")["input"]["facts"], facts)
        for node in ("astra_fact_check", "sol_prepare_revision", "neon_local_rework", "sol_prepare_local_rework"):
            self.assertEqual(self.prompt_data(node)["journal_style_context"], first_style)
        self.assertNotIn("journal_style_context", reworked["preview"])
        self.assertFalse(self.prompt_data("sol_prepare_local_rework")["prior_sections_context"]["conflicts"])
        self.assertNotIn(conflict["conflict"]["summary"], "\n".join(reworked["preview"].get("review_notes", [])))
        self.assertEqual(part.read_bytes(), self.intro)
        self.assertFalse(self.approvals.exists())

        previous = self.project / "parts" / "methods.md"
        previous.write_bytes(previous.read_bytes().replace(b"2 nm", b"5 nm"))
        refreshed = self.decide(reworked, checkpoint_id=reworked["checkpoint_id"])
        self.assertEqual(refreshed["status"], "awaiting_human")
        self.assertNotEqual(refreshed["checkpoint_id"], reworked["checkpoint_id"])
        self.assertTrue(any("parts/methods.md" in note for note in refreshed["preview"]["review_notes"]))
        self.assertNotIn("sol_apply_write", self.calls)
        self.assertFalse(self.approvals.exists())
        result = self.decide(refreshed, checkpoint_id=refreshed["checkpoint_id"])
        self.assertEqual(result["output"]["status"], "written")
        self.assertEqual(part.read_bytes(), local_text.encode("utf-8"))
        self.assertEqual(set(self.prompt_data("sol_apply_write")), {"input", "write_approval"})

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

    def test_revise_mode_verifies_draft_conflicts_strips_intake_echo_and_caps_total_increment(self):
        from workbench.workflow_v3 import _capture_paper_context_delta, _fit_paper_context, _paper_context_preview, _prompt_json

        # 1. Exact increment budget includes JSON key overhead so prompt delta stays <= max_chars.
        snapshot = {
            "order_source": "partition_receipt",
            "sections": [{"section_id": "s1", "title": "S1", "path": "parts/s1.md", "position": "before",
                          "state": "committed_clean", "op_id": "a" * 64, "author_signoff": None}],
            "adjacent": None,
            "items": [{"section_id": "s1", "path": "parts/s1.md", "start_line": 1, "end_line": 1,
                       "op_id": "a" * 64, "quote": "x" * 5800}],
            "conflicts": [],
        }
        settings = {"max_chars": 6000, "adjacent_excerpt_chars": 800}
        fitted = _fit_paper_context(snapshot, settings, lambda _v: True)
        base_prompt = _prompt_json({"input": {}})
        with_prompt = _prompt_json({"input": {}, "prior_sections_context": fitted})
        self.assertLessEqual(len(with_prompt) - len(base_prompt), 6000)

        # 2. revise mode verifies draft conflicts against disk current section and cleans resolved summaries.
        (self.project / "parts").mkdir(exist_ok=True)
        (self.project / "revisions" / "prev").mkdir(parents=True, exist_ok=True)
        (self.project / "parts" / "prev.md").write_text("温度为 300 K，厚度为 2 nm。\n", encoding="utf-8")
        (self.project / "revisions" / "prev" / "01_revise.md").write_text("温度为 300 K，厚度为 2 nm。\n", encoding="utf-8")
        (self.project / "parts" / "curr.md").write_text("温度为 300 K，厚度为 7 nm。\n", encoding="utf-8")
        state = {
            "workdir": str(self.project),
            "outputs": {"sol_intake": {"mode": "revise", "section_id": "curr"}},
            "paper_context": {
                "order_source": "partition_receipt",
                "sections": [
                    {"section_id": "prev", "title": "Prev", "path": "parts/prev.md", "position": "before",
                     "state": "committed_clean", "op_id": "a" * 64, "archive_path": "revisions/prev/01_revise.md",
                     "archive_digest": None, "author_signoff": None},
                    {"section_id": "curr", "title": "Curr", "path": "parts/curr.md", "position": "current",
                     "state": "partition_only", "op_id": "b" * 64, "archive_path": "revisions/curr/00_partition_orig.md",
                     "archive_digest": None, "author_signoff": None},
                ],
                "adjacent": None, "items": [], "conflicts": [],
            },
        }
        delta_result = {
            "status": "ready",
            "prior_sections_delta": [{
                "section_id": "prev", "start_line": 1, "end_line": 1, "quote": "温度为 300 K，厚度为 2 nm。",
                "conflict": {"source": "draft", "quote": "温度为 300 K，厚度为 7 nm。", "summary": "厚度数值不一致（2 nm vs 7 nm）"},
            }],
        }
        _capture_paper_context_delta(state, "astra_review_r1", delta_result, producer=True)
        self.assertEqual(len(state["paper_context"]["conflicts"]), 1)

        # Deduplicate plain review_notes repeating the tracked conflict summary, and drop when resolved.
        payload = {
            "operation_type": "revise", "section_id": "curr", "mode": "section_merge",
            "final_text": "温度为 300 K，厚度为 7 nm。\n",
            "review_notes": ["普通说明：厚度数值不一致（2 nm vs 7 nm）", "保留作者其他批注。"],
        }
        preview1 = _paper_context_preview(state, payload)
        self.assertEqual(len(preview1["review_notes"]), 2)
        self.assertTrue(any(n.startswith("跨节冲突 · ") for n in preview1["review_notes"]))
        self.assertIn("保留作者其他批注。", preview1["review_notes"])

        # After resolving the conflict in final_text, stale plain note is also cleared.
        resolved_payload = {**payload, "final_text": "温度为 300 K，厚度为 2 nm。\n"}
        preview2 = _paper_context_preview(state, resolved_payload)
        self.assertEqual(preview2["review_notes"], ["保留作者其他批注。"])

    def test_style_rule_echoed_into_proposal_prose_is_blocked_before_author_gate(self):
        self.create_ordered_paper()
        self.write_style()
        leaked_after = '修订后的论证。- GLOBAL-SENTINEL：保留公式 $x=\\sqrt{2}$ 与引号 "A"。'
        row = {"id": "1", "before": "原有论证。", "after": leaked_after}
        part, proposal = self.section_proposal(
            "revise", self.intro.decode(),
            changes=[row], comparisons=[row],
            reference_section=f"# 引言\r\n{leaked_after}\r\n",
        )
        result = self.run_branch("revise", {
            "sol_intake": {"mode": "revise", "section_id": "intro"},
            "sol_revision_plan": {"outline": "intro"},
            "astra_review_r1": {"status": "ready", "protected_items": ["保护项"], "candidates": [row]},
            "neon_revise_draft": {"status": "ready", "comparisons": [row], "reference_section": proposal["reference_section"]},
            "sol_prepare_revision": proposal,
        }, {"mode": "revise", "section_id": "intro"}, adapter=True)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["output"]["status"], "preflight_failed")
        self.assertTrue(any("journal_style_context" in note for note in result["output"]["review_notes"]))
        self.assertEqual(part.read_bytes(), self.intro)
        self.assertFalse(self.approvals.exists())

    def test_tight_budget_drops_optional_adjacent_excerpt_before_starving_style_rules(self):
        from workbench.workflow_v3 import _fit_manuscript_contexts, _prompt_json

        node = next(item for item in self.workflow["nodes"] if item["id"] == "astra_review_r1")
        system = node["config"]["system_prompt"]
        max_chars = 120_000
        model_input = {"input": {"draft": "x" * (118_462 - len(system) - 40)}}
        prior = {
            "order_source": "partition_receipt",
            "sections": [
                {"section_id": "methods", "title": "Methods", "path": "parts/methods.md", "position": "prior",
                 "state": "committed_clean", "op_id": "a" * 64, "author_signoff": None},
                {"section_id": "results", "title": "Results", "path": "parts/results.md", "position": "current",
                 "state": "partition_only", "op_id": "b" * 64, "author_signoff": None},
            ],
            "adjacent": {
                "section_id": "methods", "path": "parts/methods.md", "state": "committed_clean",
                "op_id": "a" * 64, "author_signoff": None,
                "paragraph": {"path": "parts/methods.md", "start_line": 1, "end_line": 5, "text": "邻" * 750},
            },
            "items": [{
                "section_id": "methods", "path": "parts/methods.md", "start_line": 1, "end_line": 2,
                "op_id": "a" * 64, "quote": "已核实的跨节方法定义与关键参数。",
            }],
            "conflicts": [],
        }
        style = {
            "section_types": ["results"],
            "fallback": None,
            "global_rules": ["- " + "全局反AI规范" * 58],
            "section_rules": {"results": ["- " + "结果节紧凑规范" * 42]},
        }
        render = lambda payload: f"{system}\n\n{_prompt_json(payload)}"
        meta = {}
        _fit_manuscript_contexts(
            model_input,
            {"prior_sections_context": prior, "journal_style_context": style},
            {"max_chars": 6000, "adjacent_excerpt_chars": 800},
            {"max_chars": 2000, "consumers": ["astra_review_r1"]},
            render, lambda text: len(text) <= max_chars, max_chars, len, meta, "astra_review_r1",
        )
        self.assertLessEqual(len(render(model_input)), max_chars)
        self.assertIn("prior_sections_context", model_input)
        self.assertEqual(len(model_input["prior_sections_context"]["items"]), 1)
        self.assertNotIn("text", model_input["prior_sections_context"]["adjacent"]["paragraph"])
        self.assertIn("journal_style_context", model_input)
        self.assertTrue(model_input["journal_style_context"]["global_rules"])
        self.assertTrue(model_input["journal_style_context"]["section_rules"].get("results"))
        self.assertGreater(meta["journal_style_context"]["used_chars"], 0)


if __name__ == "__main__":
    unittest.main()
