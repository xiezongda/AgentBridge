"""Exercise MCP approval previews and decisions without provider calls or writes."""

from pathlib import Path
import json
import tempfile
import unittest

from mcp_server import GlobalMCPServer
from workbench.registry_sync import SharedRegistryBridge
from workbench.session_runtime import SessionRuntime
from workbench.storage import WorkbenchStore
from workbench.workflow_v3 import compile_intent_to_v3


class MCPGateBoundaryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        store = WorkbenchStore(root / "workbench.sqlite3")
        self.addCleanup(store.close)
        registry = SharedRegistryBridge(root / "registry.json")
        self.applied = []
        self.preview = {
            "baselines": {
                "parts/intro.md": {"sha256": "1" * 64, "text": "基" * 4100 + "基线原文末尾"},
                "paper_manifest.md": None,
            },
            "section_id": "intro",
            "operation_type": "author_polish",
            "comparisons": [
                {"id": "C1", "before": "原句一", "after": "建议一"},
                {"id": "C2", "before": "原句二", "after": "建议二"},
            ],
            "changes": [{"id": "P1", "before": "磁盘原句", "after": "磁盘修订建议"}],
            "review_notes": ["保留审阅意见"],
            "final_text": "完整定稿末尾",
        }

        def apply_fixture(node, name, payload, capabilities):
            self.applied.append(name)
            return {"applied": True}

        runtime = SessionRuntime(
            store, registry, model_runner=lambda *args: self.preview, tool_runner=apply_fixture,
        )
        self.server = GlobalMCPServer(runtime, registry)
        self.workflow = compile_intent_to_v3({
            "name": "Fixture review",
            "goal": "Review proposed text before applying it.",
            "steps": [
                {"id": "draft", "kind": "model"},
                {"id": "review", "kind": "human_gate", "prompt": "Review this proposal."},
                {"id": "write", "kind": "tool", "tool_name": "apply_fixture",
                 "capability_preset": "workspace_edit"},
            ],
        })

    def call(self, name, *, error=False, **arguments):
        response = self.server.handle_request({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        })
        self.assertIn("result", response, response)
        result = response["result"]
        self.assertEqual(result["isError"], error, result)
        return result["structuredContent"]

    def start(self):
        pending = self.call("run_flow", flow_ref=self.workflow, user_input="Draft for review")
        self.assertEqual(pending["status"], "awaiting_human")
        return pending

    def snapshot(self, pending, *, tool="app_workbench_snapshot"):
        sessions = self.call(tool, session_id=pending["session_id"])["sessions"]
        return next(item for item in sessions if item["session_id"] == pending["session_id"])

    def decide(self, pending, decision="approve", **options):
        return self.call(
            "resume_flow", session_id=pending["session_id"], checkpoint_id=pending["checkpoint_id"],
            decision=decision, **options,
        )

    def test_long_baseline_folds_without_hiding_review_content_or_requiring_digest(self):
        pending = self.start()
        summary = self.snapshot(pending, tool="open_workbench")
        self.assertTrue(summary["preview_baseline_text_folded"])
        self.assertFalse(summary["preview_core_truncated"])
        self.assertFalse(summary["preview_details_truncated"])
        self.assertNotIn("full_preview_sha256", summary)
        compact = json.loads(summary["preview"])
        fields = ("comparisons", "changes", "review_notes", "final_text")
        self.assertEqual(tuple(compact)[:4], fields)
        for key in fields:
            self.assertEqual(compact[key], self.preview[key])
        self.assertEqual(compact["baselines"]["parts/intro.md"], {"sha256": "1" * 64})
        full = self.call("get_session", session_id=pending["session_id"])
        self.assertEqual(full["preview"], self.preview)
        self.assertNotIn("full_preview_sha256", full)
        self.assertEqual(self.decide(pending)["status"], "completed")
        self.assertEqual(self.applied, ["apply_fixture"])

    def test_excess_paper_file_metadata_preserves_core_and_approval(self):
        self.preview["evidence"] = {f"notes/item_{i}.md": f"{i:064x}" for i in range(90)}
        pending = self.start()
        summary = self.snapshot(pending)
        self.assertTrue(summary["preview_details_truncated"])
        self.assertFalse(summary["preview_core_truncated"])
        self.assertIn("建议二", summary["preview"])
        self.assertIn("完整定稿末尾", summary["preview"])
        self.assertEqual(self.decide(pending)["status"], "completed")
        self.assertEqual(self.applied, ["apply_fixture"])

    def test_core_truncation_requires_exact_checkpoint_digest_before_apply(self):
        self.preview["final_text"] = "终" * 4200 + "完整定稿末尾"
        pending = self.start()
        other = self.start()
        summary = self.snapshot(pending)
        self.assertTrue(summary["preview_core_truncated"])
        self.assertTrue(summary["preview_baseline_text_folded"])
        self.assertNotIn("完整定稿末尾", summary["preview"])
        self.assertNotIn("full_preview_sha256", summary)

        for proof in ({}, {"full_preview_sha256": "0" * 64},
                      {"full_preview_sha256": other["full_preview_sha256"]}):
            blocked = self.decide(pending, error=True, **proof)
            self.assertIn("Approval preview is truncated", blocked["error"])
            self.assertEqual(self.snapshot(pending)["checkpoint_id"], pending["checkpoint_id"])
            self.assertEqual(self.applied, [])
        self.assertTrue(self.call("resume_flow", error=True, session_id=pending["session_id"], decision="approve"))
        full = self.call("get_session", session_id=pending["session_id"])
        self.assertEqual(full["preview"], self.preview)
        self.assertEqual(full["full_preview_sha256"], pending["full_preview_sha256"])
        resumed = self.decide(pending, full_preview_sha256=full["full_preview_sha256"])
        self.assertEqual(resumed["status"], "completed")
        self.assertEqual(self.applied, ["apply_fixture"])

    def test_revise_and_reject_remain_available_when_plain_text_preview_overflows(self):
        self.preview = "待审批正文" * 1000
        for decision, status in (("revise", "revision_requested"), ("reject", "rejected")):
            with self.subTest(decision=decision):
                pending = self.start()
                summary = self.snapshot(pending)
                self.assertTrue(summary["preview_core_truncated"])
                self.assertEqual(self.decide(pending, decision)["status"], status)
                self.assertEqual(self.applied, [])
