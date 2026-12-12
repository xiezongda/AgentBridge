"""Exercise the Neon-understand -> Sol/Astra dispatch workflow through SessionRuntime."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from workbench.registry_sync import SharedRegistryBridge
from workbench.session_runtime import SessionRuntime
from workbench.storage import WorkbenchStore
from workbench.workflow_v3 import validate_workflow_v3


FLOW_ID = "neon_understand_dispatch_flow"
SEED_MARKER = "neon_dispatch_catalog_seeded"


class NeonDispatchFlowTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.project = self.directory / "project"
        self.project.mkdir()
        self.template = json.loads((ROOT / "templates" / f"{FLOW_ID}.json").read_text(encoding="utf-8"))
        self.workflow = validate_workflow_v3(self.template["workflow"])
        self.store = self.open_store(self.directory / "workbench.sqlite3")
        self.registry = SharedRegistryBridge(self.directory / "registry.json")
        self.model_outputs = {}
        self.model_launches = []
        self.runtime = SessionRuntime(self.store, self.registry, adapter_registry=self)

    def open_store(self, path):
        store = WorkbenchStore(path)
        self.addCleanup(store.close)
        return store

    def invoke(self, card, prompt, **options):
        self.model_launches.append({"card": card, "prompt": prompt, **options})
        return {"output_text": self.model_outputs[options["node_id"]]}

    def _run_to_gate(self, request, neon_output):
        self.model_launches.clear()
        self.model_outputs["neon_understand"] = neon_output
        pending = self.runtime.start_session(FLOW_ID, request, workdir=self.project)
        self.assertEqual(pending["status"], "awaiting_human")
        self.assertEqual(pending["gate_id"], "gate_confirm_brief")
        self.assertEqual([call["node_id"] for call in self.model_launches], ["neon_understand"])
        self.assertEqual(self.model_launches[0]["card"]["id"], "neon")
        self.assertEqual(self.model_launches[0]["sandbox_mode"], "read-only")
        return pending

    def test_routes_to_sol_after_confirmation_and_skips_astra(self):
        brief = {
            "executor": "sol",
            "reason": "属于日常代码实现与测试任务，适合交给 Sol 落地。",
            "goal": "修复 CLI 参数解析 bug",
            "requirements": ["支持 --verbose 参数"],
            "constraints": ["保持向后兼容"],
            "execution_brief": "修改 cli.py 并补充单元测试",
            "open_questions": [],
        }
        self.model_outputs["sol_execute"] = "Sol 已完成修改并通过测试。"
        pending = self._run_to_gate("帮我给 CLI 加上 --verbose 参数", json.dumps(brief, ensure_ascii=False))
        self.assertEqual(pending["preview"], brief)

        done = self.runtime.resume_session(
            pending["session_id"],
            checkpoint_id=pending["checkpoint_id"],
            decision="approve",
            user_input="顺便更新 README 说明。",
        )
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["output"], "Sol 已完成修改并通过测试。")
        self.assertEqual([call["node_id"] for call in self.model_launches], ["neon_understand", "sol_execute"])
        sol_call = self.model_launches[1]
        self.assertEqual(sol_call["card"]["id"], "sol")
        self.assertEqual(sol_call["effort"], "ultra")
        self.assertEqual(sol_call["sandbox_mode"], "workspace-write")
        payload = json.loads(sol_call["prompt"].split("\n\n", 1)[1])
        self.assertEqual(payload["input"]["request"], "帮我给 CLI 加上 --verbose 参数")
        self.assertEqual(payload["input"]["brief"], brief)
        self.assertEqual(payload["human_feedback"]["gate_confirm_brief"]["user_input"], "顺便更新 README 说明。")

    def test_routes_to_astra_even_when_neon_wraps_json_in_code_fence(self):
        brief = {
            "executor": "astra",
            "reason": "涉及理论推导与科研假设核查，交由 Astra 处理。",
            "goal": "推导热力学相平衡判据",
            "requirements": ["写出完整推导并标注假设边界"],
            "constraints": ["区分已知实验结论与推断"],
            "execution_brief": "整理推导文档并核对量纲一致性",
            "open_questions": [],
        }
        fenced = f"```json\n{json.dumps(brief, ensure_ascii=False)}\n```"
        self.model_outputs["astra_execute"] = "Astra 已完成推导与量纲核查。"
        pending = self._run_to_gate("交给 Astra 帮我推导这个热力学相平衡判据", fenced)
        self.assertEqual(pending["preview"], brief)

        done = self.runtime.resume_session(
            pending["session_id"], checkpoint_id=pending["checkpoint_id"], decision="approve",
        )
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["output"], "Astra 已完成推导与量纲核查。")
        self.assertEqual([call["node_id"] for call in self.model_launches], ["neon_understand", "astra_execute"])
        astra_call = self.model_launches[1]
        self.assertEqual(astra_call["card"]["id"], "astra")
        self.assertEqual(astra_call["effort"], "ultra")
        self.assertEqual(astra_call["sandbox_mode"], "workspace-write")

    def test_invalid_or_unknown_executor_falls_back_to_sol(self):
        self.model_outputs["sol_execute"] = "Sol 兜底执行完成。"
        pending = self._run_to_gate("帮我整理一下脚本", "这里是一段未按 JSON 格式输出的需求总结")
        done = self.runtime.resume_session(
            pending["session_id"], checkpoint_id=pending["checkpoint_id"], decision="approve",
        )
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["output"], "Sol 兜底执行完成。")
        self.assertEqual([call["node_id"] for call in self.model_launches], ["neon_understand", "sol_execute"])

    def test_reject_and_revise_stop_before_any_executor_runs(self):
        brief = json.dumps({"executor": "astra", "goal": "分析数据"}, ensure_ascii=False)
        for decision, expected_status in (("reject", "rejected"), ("revise", "revision_requested")):
            with self.subTest(decision=decision):
                pending = self._run_to_gate("分析一下这份数据", brief)
                result = self.runtime.resume_session(
                    pending["session_id"],
                    checkpoint_id=pending["checkpoint_id"],
                    decision=decision,
                    user_input="改派给 Sol",
                )
                self.assertEqual(result["status"], expected_status)
                self.assertEqual([call["node_id"] for call in self.model_launches], ["neon_understand"])

    def reopen_without_seed_marker(self, store):
        store.close()
        path = self.directory / "workbench.sqlite3"
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("DELETE FROM settings WHERE key = ?", (SEED_MARKER,))
        return self.open_store(path)

    def test_seed_preserves_existing_custom_template_and_subsequent_deletion(self):
        self.store.update_template(FLOW_ID, {"name": "自定义工程派单"}, group_ids=["engineering"])
        original = self.store.get_template(FLOW_ID)
        migrated = self.reopen_without_seed_marker(self.store)
        self.assertEqual(migrated.get_template(FLOW_ID), original)
        self.assertEqual(migrated.flow_group_map()[FLOW_ID], ["engineering"])

        migrated.delete_template(FLOW_ID)
        migrated.close()
        reopened = self.open_store(self.directory / "workbench.sqlite3")
        self.assertIsNone(reopened.get_template(FLOW_ID))
        self.assertNotIn(FLOW_ID, reopened.flow_group_map())

    def test_seed_leaves_flow_ungrouped_if_custom_group_was_deleted(self):
        self.store.delete_template(FLOW_ID)
        self.store.delete_flow_group("custom")
        migrated = self.reopen_without_seed_marker(self.store)
        self.assertIsNotNone(migrated.get_template(FLOW_ID))
        self.assertIsNone(migrated.get_flow_group("custom"))
        self.assertNotIn(FLOW_ID, migrated.flow_group_map())

    def test_seed_fresh_and_existing_database_idempotently(self):
        self.assertEqual(self.store.get_template(FLOW_ID), {**self.template, "workflow": self.workflow})
        self.assertEqual(self.store.flow_group_map()[FLOW_ID], ["custom"])
        self.assertNotIn(FLOW_ID, [flow["id"] for flow in self.store.list_templates()])

        self.store.update_template(FLOW_ID, {"name": "自定义派单流"}, group_ids=[])
        self.store.close()
        reopened = self.open_store(self.directory / "workbench.sqlite3")
        self.assertEqual(reopened.get_template(FLOW_ID)["name"], "自定义派单流")
        self.assertNotIn(FLOW_ID, reopened.flow_group_map())

        reopened.delete_template(FLOW_ID)
        migrated = self.reopen_without_seed_marker(reopened)
        self.assertEqual(migrated.get_template(FLOW_ID), {**self.template, "workflow": self.workflow})
        self.assertEqual(migrated.flow_group_map()[FLOW_ID], ["custom"])


if __name__ == "__main__":
    unittest.main()
