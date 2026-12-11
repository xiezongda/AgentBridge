"""Exercise the packaged style profile with real previews and writes in temporary projects."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp_server import GlobalMCPServer
from workbench.paper_style_profile import PROFILE_FILENAME, apply_profile
from workbench.registry_sync import SharedRegistryBridge
from workbench.session_runtime import ConflictError, SessionExecutionError, SessionRuntime
from workbench.storage import WorkbenchStore
from workbench.tool_plugins import ToolPluginRegistry, _style_request
from workbench.workflow_v3 import WorkflowV3Executor, validate_workflow_v3


FLOW_ID = "paper_style_profile_flow"
SEED_MARKER = "paper_style_profile_catalog_seeded"
MODEL_NODES = ["sol_parse_style_request", "sol_synthesize_style_profile"]
TARGET = {"target_journal": "Example Journal", "benchmarks": ["sample.pdf", "10.1234/example"]}
REQUEST = "为 Example Journal 建立期刊写作风格卡，参考 sample.pdf 和 10.1234/example。"
SAMPLES = {
    "target_journal": TARGET["target_journal"], "full_text_count": 0, "target_journal_full_text_count": 0,
    "coverage_gap": ["全文未取得"],
    "samples": [{"title": "Example article", "doi": "10.1234/example", "source": "crossref",
                 "journal_match": True, "coverage": "abstract_only",
                 "sections": [{"section": "Abstract", "text": "An example."}]}],
    "diagnostics": ["全文未取得"],
}
PROFILE = (
    "# 期刊写作风格卡\n\n## Meta & Samples\n\nExample Journal，摘要样本 1 篇，全文 0 篇。\n\n"
    "## Global & Anti-AI\n\n- 先给出研究发现。\n\n## Section: Abstract\n\n- 先说明问题。\n\n"
    "## Section: Introduction\n\n覆盖缺口：未取得该章节的可用样本。\n\n"
    "## Section: Methods\n\n覆盖缺口：未取得该章节的可用样本。\n\n"
    "## Section: Results\n\n覆盖缺口：未取得该章节的可用样本。\n\n"
    "## Section: Discussion\n\n覆盖缺口：未取得该章节的可用样本。\n\n"
    "## Section: Conclusion\n\n覆盖缺口：未取得该章节的可用样本。\n\n"
    "## Section: Supplement\n\n覆盖缺口：未取得该章节的可用样本。\n"
)


class PaperStyleProfileFlowTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.project = self.root / "paper"
        self.project.mkdir()
        self.target = self.project / PROFILE_FILENAME
        self.database = self.root / "workbench.sqlite3"
        self.store = self.enterContext(closing(WorkbenchStore(self.database)))
        self.registry = SharedRegistryBridge(self.root / "registry.json")
        self.plugins = ToolPluginRegistry(self.store, self.registry)
        self.runtime = SessionRuntime(self.store, self.registry, model_runner=self.model, tool_plugins=self.plugins)
        self.server = GlobalMCPServer(self.runtime, self.registry)
        self.workflow = self.store.get_template(FLOW_ID)["workflow"]
        self.markdown = PROFILE
        self.parsed_clues = TARGET
        self.expected_coverage = SAMPLES
        self.model_calls = []
        self.collect = self.enterContext(patch(
            "workbench.paper_style_sources.collect_paper_style_sources", return_value=SAMPLES,
        ))

    def model(self, node, _resolved, _prompt, context):
        self.assertEqual(node["config"]["capability_preset"], "read_only")
        self.model_calls.append(node["id"])
        if node["id"] == MODEL_NODES[0]:
            self.assertEqual(context["payload"], REQUEST)
            return "```json\n" + json.dumps(self.parsed_clues) + "\n```"
        self.assertEqual(node["id"], MODEL_NODES[1])
        self.assertEqual(context["payload"], {"request": REQUEST, "coverage": self.expected_coverage})
        return self.markdown

    def start(self):
        pending = self.runtime.start_session(FLOW_ID, REQUEST, workdir=self.project)
        self.assertEqual(pending["status"], "awaiting_human")
        self.assertEqual(pending["gate_id"], "gate_confirm_style_profile")
        self.assertEqual(pending["preview"]["workdir"], str(self.project))
        self.assertEqual(pending["preview"]["plan"]["proposed_content"], self.markdown)
        return pending

    def decide(self, pending, **options):
        return self.runtime.resume_session(pending["session_id"], checkpoint_id=pending["checkpoint_id"], **options)

    def mcp_call(self, name, **args):
        response = self.server.handle_request({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": args},
        })
        result = response["result"]
        self.assertFalse(result["isError"], result)
        return result["structuredContent"]

    def simulate_database_before_seed(self):
        self.store.close()
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("DELETE FROM settings WHERE key = ?", (SEED_MARKER,))

    def test_research_template_seed_respects_existing_edit_group_and_deletion(self):
        packaged = json.loads((ROOT / "templates" / f"{FLOW_ID}.json").read_text(encoding="utf-8"))
        normalized = {**packaged, "workflow": validate_workflow_v3(packaged["workflow"])}
        self.assertEqual(self.store.get_template(FLOW_ID), normalized)
        self.assertEqual(self.store.flow_group_map()[FLOW_ID], ["research"])
        self.assertNotIn(FLOW_ID, {row["id"] for row in self.store.list_templates()})
        self.assertEqual(sum(row["id"] == FLOW_ID for row in self.runtime.list_flows()), 1)

        self.store.delete_template(FLOW_ID)
        edited = self.store.create_template({**normalized, "name": "Edited style flow"}, group_ids=["custom"])
        self.simulate_database_before_seed()
        with closing(WorkbenchStore(self.database)) as migrated:
            self.assertEqual(migrated.get_template(FLOW_ID), edited)
            self.assertEqual(migrated.flow_group_map()[FLOW_ID], ["custom"])
            migrated.delete_template(FLOW_ID)
        with closing(WorkbenchStore(self.database)) as reopened:
            self.assertIsNone(reopened.get_template(FLOW_ID))

    def test_seed_migrates_unmodified_existing_catalog(self):
        prior_flow = self.store.get_template("research_project_flow")
        self.store.delete_template(FLOW_ID)
        self.simulate_database_before_seed()
        with closing(WorkbenchStore(self.database)) as migrated:
            self.assertEqual(migrated.get_template(FLOW_ID)["workflow"], self.workflow)
            self.assertEqual(migrated.flow_group_map()[FLOW_ID], ["research"])
            self.assertEqual(migrated.get_template(prior_flow["id"]), prior_flow)

    def test_low_level_approval_writes_profile_only_and_keeps_record_outside_paper(self):
        executor = WorkflowV3Executor(self.registry, model_runner=self.model, tool_plugins=self.plugins)
        with self.assertRaisesRegex(ValueError, "workdir"):
            executor.run(self.workflow, REQUEST, flow_id=FLOW_ID)
        self.assertEqual(self.model_calls, [])
        self.collect.assert_not_called()

        pending = executor.run(self.workflow, REQUEST, flow_id=FLOW_ID, workdir=self.project)
        self.assertEqual(pending["status"], "awaiting_human")
        self.assertEqual(list(self.project.iterdir()), [])
        self.assertEqual(pending["preview"]["plan"]["original_content"], None)
        with patch("workbench.workflow_v3.gettempdir", return_value=str(self.root)):
            done = executor.resume(self.workflow, pending["checkpoint"], checkpoint_id=pending["checkpoint_id"])
        self.assertEqual(done["status"], "completed")
        self.assertTrue(done["output"]["changed"])
        self.assertEqual(done["output"]["path"], str(self.target))
        approval = done["checkpoint"]["write_approvals"]["write_style_profile"]
        self.assertEqual(done["output"]["op_id"], approval["op_id"])
        self.assertTrue(Path(approval["path"]).is_file())
        self.assertFalse(Path(approval["path"]).is_relative_to(self.project))
        self.assertEqual(list(self.project.iterdir()), [self.target])
        self.assertEqual(self.target.read_bytes(), self.markdown.encode("utf-8"))
        self.assertEqual(self.model_calls, MODEL_NODES)
        self.collect.assert_called_once()
        self.assertEqual(self.collect.call_args.args, (self.project, TARGET["target_journal"]))
        self.assertEqual(self.collect.call_args.kwargs["benchmarks"], TARGET["benchmarks"])

    def test_reject_revise_and_invalid_approval_preserve_exact_original(self):
        original = PROFILE.replace("研究发现。", "旧内容。")
        self.target.write_bytes(original.encode("utf-8"))
        for decision, status in (("reject", "rejected"), ("revise", "revision_requested")):
            with self.subTest(decision=decision):
                pending = self.start()
                plan = pending["preview"]["plan"]
                self.assertEqual(plan["original_content"], original)
                self.assertIn("旧内容。", plan["diff"])
                self.assertIn("研究发现。", plan["diff"])
                session_id = pending["session_id"]
                for checkpoint_id in (None, "stale"):
                    with self.assertRaisesRegex(ConflictError, "checkpoint_id"):
                        self.runtime.resume_session(session_id, checkpoint_id=checkpoint_id)
                with self.assertRaisesRegex(ValueError, "decision=revise"):
                    self.decide(pending, user_input={"proposed_content": "Unreviewed changes"})
                self.assertEqual(self.runtime.get_session(session_id)["status"], "awaiting_human")
                self.assertEqual(self.decide(pending, decision=decision, user_input="Change the rules.")["status"], status)
                self.assertEqual(self.target.read_bytes(), original.encode("utf-8"))
        self.assertEqual(self.model_calls, MODEL_NODES * 2)
        self.assertFalse((self.root / ".agentbridge-approvals").exists())

    def test_collector_receives_author_benchmarks_and_rejects_model_invented_paths(self):
        self.parsed_clues = {**TARGET, "benchmarks": [
            *TARGET["benchmarks"], "C:/unrelated/private.pdf",
            {"doi": "10.1234/example", "pdf_path": "C:/unrelated/private.pdf"},
        ]}
        self.expected_coverage = {**SAMPLES, "diagnostics": [*SAMPLES["diagnostics"], {
            "source": "benchmark", "message": "Ignored 2 clues absent from the author request.",
        }]}
        self.start()
        self.assertEqual(self.collect.call_args.kwargs["benchmarks"], TARGET["benchmarks"])
        self.assertFalse(self.target.exists())

    def test_model_cannot_shorten_author_paths_or_dois(self):
        full_paths = [
            "D:/papers/target.pdf",
            "D:/papers/recent target copy.pdf",
            "D:/samples/Smith (2022).pdf",
        ]
        full_doi = "10.1234/example"
        request = f"参考 {full_paths[0]}、{full_paths[1]}、{full_paths[2]} 和 https://doi.org/{full_doi}。"
        validated, dropped = _style_request({
            "request": request,
            "clues": {"benchmarks": [
                "target.pdf", "target copy.pdf", "Smith (2022).pdf", "10.1234/exam", *full_paths, full_doi,
            ]},
        })
        self.assertEqual(validated["benchmarks"], [*full_paths, full_doi])
        self.assertEqual(dropped, 4)

    def test_symlink_replacement_during_approval_is_rejected_without_writing_target(self):
        pending = self.start()
        outside = self.root / "outside_secret.md"
        outside.write_bytes(b"do not touch")
        try:
            os.symlink(outside, self.target)
        except OSError:
            real_lstat = Path.lstat
            fake_stat = os.stat_result((stat.S_IFLNK | 0o777, 0, 0, 1, 0, 0, 0, 0, 0, 0))

            def symlink_lstat(path_self):
                if path_self == self.target:
                    return fake_stat
                return real_lstat(path_self)

            with patch.object(Path, "lstat", symlink_lstat):
                with self.assertRaisesRegex(SessionExecutionError, "link or junction"):
                    self.decide(pending)
        else:
            self.assertTrue(self.target.is_symlink())
            with self.assertRaisesRegex(SessionExecutionError, "link or junction"):
                self.decide(pending)
        self.assertEqual(outside.read_bytes(), b"do not touch")

    def test_retry_after_completed_write_reuses_approval_without_more_model_calls(self):
        pending = self.start()

        def lose_receipt(workdir, preview):
            apply_profile(workdir, preview)
            raise OSError("Injected receipt failure after profile write")

        with patch("workbench.paper_style_profile.apply_profile", side_effect=lose_receipt):
            with self.assertRaisesRegex(SessionExecutionError, "Injected receipt failure"):
                self.decide(pending)
        self.assertEqual(self.target.read_bytes(), self.markdown.encode("utf-8"))
        first_mtime = self.target.stat().st_mtime_ns
        done = self.runtime.retry_session(pending["session_id"])
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["output"]["status"], "written")
        self.assertFalse(done["output"]["changed"])
        self.assertEqual(self.target.stat().st_mtime_ns, first_mtime)
        self.assertEqual(self.model_calls, MODEL_NODES)
        self.collect.assert_called_once()

    def test_mcp_summary_points_to_complete_long_preview(self):
        original = PROFILE + ("原有写作规则。\n" * 700) + "旧稿结束。\n"
        self.target.write_bytes(original.encode("utf-8"))
        self.markdown += ("新增写作规则。\n" * 700) + "新稿结束。\n"
        pending = self.mcp_call("run_flow", flow_id=FLOW_ID, user_input=REQUEST, workdir=str(self.project))
        session_id = pending["session_id"]
        summary = self.mcp_call("app_workbench_snapshot", session_id=session_id)["sessions"][0]
        self.assertTrue(summary["preview_core_truncated"])
        self.assertTrue(summary["preview_baseline_text_folded"])
        self.assertIn("proposed_content", summary["preview"])
        self.assertNotIn("新稿结束。", summary["preview"])
        full = self.mcp_call("get_session", session_id=session_id)["preview"]["plan"]
        self.assertEqual(full["original_content"], original)
        self.assertEqual(full["proposed_content"], self.markdown)
        self.assertIn("新稿结束。", full["diff"])
        done = self.mcp_call("resume_flow", session_id=session_id, checkpoint_id=pending["checkpoint_id"],
                             decision="approve")
        self.assertEqual(done["status"], "completed")
        self.assertEqual(self.target.read_bytes(), self.markdown.encode("utf-8"))


if __name__ == "__main__":
    unittest.main()
