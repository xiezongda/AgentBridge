"""Cross-client handoffs use fixture prompts, never a real model or personal data."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp_server import GlobalMCPServer, TOOLS
from run_flow import run_cli
from test_shared_threads import CaptureAdapter, flow, model
from workbench import delegation
from workbench.registry_sync import SharedRegistryBridge
from workbench.session_runtime import SessionRuntime
from workbench.storage import ConflictError, WorkbenchStore
from workbench.workflow_requests import submit


class ReuseTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / "测试 项目"
        self.path.mkdir()
        self.enterContext(patch("workbench.workspace_guard._home", return_value=self.root / "state"))
        self.enterContext(patch.dict(os.environ, AGENTBRIDGE_REUSE_MAX_FILES="32"))
        self.db = self.root / "local.sqlite3"
        self.store = WorkbenchStore(self.db)
        self.addCleanup(self.store.close)
        self.registry = SharedRegistryBridge(self.root / "registry.json")
        self.registry.load_or_seed()
        self.capture = CaptureAdapter("P1: inspect src/layout.py before delivery.")
        self.runtime = SessionRuntime(self.store, self.registry, adapter_registry=self.capture)
        self.a = flow(model("audit"))
        self.b = flow(model("check"))
        self.data = {"workdir": str(self.path), "user_input": "check the controls", "harness": "Antigravity"}
        (self.path / "src").mkdir()
        self.file = self.path / "src/layout.py"
        self.file.write_text("never load the file body", encoding="utf-8")

    def start(self, workflow=None, **kwargs):
        return self.runtime.start_session(workflow or self.a, **{**self.data, **kwargs})

    def payload(self, index=-1):
        return json.loads(self.capture.prompts[index][1].split("\n\n", 1)[1])

    def test_new_jobs_do_not_infer_a_task_even_from_identical_project_flow_and_input(self):
        a = self.start(project_id="plot")
        b = self.start(project_id="plot")
        self.assertNotIn("context_reuse", b)
        self.assertNotIn("continuation_context", self.payload())
        self.assertNotEqual(a["session_id"], b["session_id"])
        self.assertEqual(len(self.capture.prompts), 2)

    def test_same_session_switches_client_and_model_and_rechecks_non_git_paths(self):
        secret = "never load the file body"
        first = self.start()
        self.file.write_text("new content", encoding="utf-8")
        self.capture.output = "fixed"
        second = self.runtime.continue_session(first["session_id"], user_input="verify only", harness="Other host",
                                               model_overrides={"audit": {"card_id": "neon"}})
        self.assertEqual(second["turn"], 2)
        self.assertIn("P1:", self.payload()["continuation_context"][0])
        self.assertNotIn(secret, str(self.payload()))
        self.assertNotIn("new content", str(self.payload()))
        self.assertEqual(second["active_bindings"]["audit"]["provider"], "agy_cli")
        self.assertEqual(second["context_reuse"]["files"]["changed"], ["src/layout.py"])
        self.assertEqual(second["context_reuse"]["harness"], "Antigravity")
        self.assertEqual(second["context_reuse"]["nodes"], [{"node_id": "audit", "entries": 2}])
        self.assertEqual(len(self.capture.prompts), 2)

    def test_mcp_link_crosses_flows_and_any_harness_without_raw_prompt_or_permission(self):
        mcp = GlobalMCPServer(self.runtime, self.registry)
        self.assertIn("reuse_from", TOOLS["run_flow"]["inputSchema"]["properties"])

        def run(data):
            reply = mcp.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                        "params": {"name": "run_flow", "arguments": data}})["result"]
            self.assertFalse(reply["isError"], reply)
            return json.loads(reply["content"][0]["text"])

        first = run({**self.data, "flow_ref": self.a, "user_input": "first-private-prompt"})
        self.capture.output = "retested"
        self.file.unlink()
        second = run({**self.data, "flow_ref": self.b, "reuse_from": first["reuse_ref"],
                      "harness": "Another IDE", "user_input": "review this fix"})
        self.assertEqual(second["context_reuse"]["kind"], "linked")
        self.assertEqual(second["context_reuse"]["files"]["removed"], ["src/layout.py"])
        self.assertIn("P1:", str(self.payload()))
        self.assertEqual(self.payload()["input"], "review this fix")
        self.assertNotIn("first-private-prompt", str(self.payload()))
        self.assertNotIn("human_feedback", self.payload())
        self.assertNotIn("write_approval", self.payload())
        self.assertIn("reference_scope", self.payload())
        self.assertEqual(second["harness"], "Another IDE")
        self.assertNotIn("thread_id", second)
        self.assertFalse(self.store.list_threads())
        self.assertEqual(len(self.capture.prompts), 2)

    def test_provider_neutral_and_no_extra_model_calls(self):
        for name in ("openai_compat", "ollama"):
            self.registry.upsert_card({"id": name, "name": name, "provider": name, "model_id": "fixture",
                                       "base_url": "http://127.0.0.1:9/v1"})
        source = self.start()
        for card in ("neon", "sol", "openai_compat", "ollama"):
            with self.subTest(card=card):
                result = self.start(self.b, harness="Third party", reuse_from=source["reuse_ref"],
                                    model_overrides={"check": {"card_id": card}})
                self.assertIn("P1:", self.payload()["continuation_context"][0])
                self.assertEqual(result["context_reuse"]["nodes"][0]["node_id"], "check")
        self.assertEqual(len(self.capture.prompts), 5)

    def test_preflight_does_not_launch_and_stale_references_never_fall_back(self):
        source = self.start()
        data = {**self.data, "flow_ref": self.b, "reuse_from": source["reuse_ref"]}
        reply = submit(self.runtime, "start", data, preview=True)
        self.assertIn("P1:", reply["thread_context"][0])
        self.assertEqual(reply["context_reuse"]["files"]["stable"], ["src/layout.py"])
        self.assertEqual(len(self.store.list_v3_sessions()), 1)
        self.runtime.continue_session(source["session_id"], user_input="a newer turn")
        for preview in (True, False):
            with self.assertRaisesRegex(ConflictError, "来源"):
                submit(self.runtime, "start", data, preview=preview)
        self.assertEqual(len(self.capture.prompts), 2)
        self.assertEqual(len(self.store.list_v3_sessions()), 1)

    def test_other_project_other_directory_missing_or_forged_scope(self):
        source = self.start(project_id="chart")
        ref = source["reuse_ref"]
        for changes in ({"workdir": self.root}, {"project_id": "other"}, {"workdir": None}):
            with self.assertRaises(ConflictError):
                self.start(**{"project_id": "chart", "reuse_from": ref, **changes})
        for wrong in ({}, {"session_id":ref["session_id"],"revision":True}, {**ref, "checkpoint": "old"}):
            with self.assertRaises(ValueError):
                self.start(reuse_from=wrong)
        with self.assertRaises(ValueError):
            submit(self.runtime, "retry", {"session_id": source["session_id"], "reuse_from": ref})
        with self.assertRaises(ValueError):
            self.start(reuse_from=ref, thread_id=self.store.create_thread()["thread_id"])
        self.assertEqual(len(self.capture.prompts), 1)

    def test_excludes_pending_gates_and_reuses_only_after_approval(self):
        pending = self.start(flow(model("before"), {"id": "approval", "kind": "human_gate", "prompt": "Approve?"}))
        self.assertNotIn("reuse_ref", pending)
        with self.assertRaises(ConflictError):
            self.start(reuse_from={key:pending[key] for key in ("session_id", "revision")})
        accepted = self.runtime.resume_session(pending["session_id"], decision="approve", checkpoint_id=pending["checkpoint_id"])
        self.assertEqual(accepted["status"],"completed")
        self.assertNotIn(pending["checkpoint_id"], str(accepted["reuse_ref"]))

    def test_same_thread_and_cleared_thread(self):
        tid = self.store.create_thread(workdir=str(self.path))["thread_id"]
        a = self.start(thread_id=tid)
        self.assertNotIn("reuse_ref", a)
        linked = self.start(self.b, thread_id=tid, harness="Codex")
        self.assertEqual(linked["context_reuse"]["kind"], "thread")
        self.assertIn("P1:", self.payload()["thread_context"][0])
        self.assertEqual(str(self.payload()).count("P1:"), 1)
        self.store.clear_thread_entries(tid)
        self.assertNotIn("context_reuse", self.start(thread_id=tid))
        self.assertNotIn("thread_context", self.payload())

    def test_security_and_budget_favor_current_request_and_respect_opt_out(self):
        self.registry.upsert_card({"id": "fixture", "name": "Fixture", "provider": "openai_compat", "model_id": "model",
                                   "api_key": "secret-of-this-fixture", "base_url": "http://127.0.0.1:9/v1"})
        self.capture.output = ("secret-of-this-fixture\n" + "old detail " * 800 + "\nP0: fix the footer")
        source = self.start()
        ref = source["reuse_ref"]
        self.capture.output = "next"
        self.start(reuse_from=ref)
        self.assertIn("P0: fix the footer", str(self.payload()))
        self.assertNotIn("secret-of-this-fixture", str(self.payload()))
        self.assertLess(len(str(self.payload())), 2400)
        prompt = "x" * 550 + "preserve this requirement"
        result = self.start(flow(model("short"), max_context_chars=640), reuse_from=ref, user_input=prompt)
        self.assertEqual(self.payload(), {"input": prompt})
        self.assertEqual(result["context_reuse"]["nodes"], [{"node_id": "short", "entries": 0}])
        disabled = flow({**model("new"), "include_thread_context": False})
        result = self.start(disabled, reuse_from=ref)
        self.assertNotIn("continuation_context", self.payload())
        self.assertFalse(result["context_reuse"]["nodes"])

    def test_path_handles_only_local_regular_files_and_reports_budget(self):
        private = self.root / "private.py"
        private.write_text("private", encoding="utf-8")
        self.assertIsNone(delegation._path(self.path, str(private)))
        for name in ("../private.py", ".git/config", "auth.json", "C:relative.py", "//server/secrets.py"):
            self.assertIsNone(delegation._path(self.path, name))
        self.capture.output = "src/layout.py src/deleted.py ../private.py"
        with patch.dict(os.environ, AGENTBRIDGE_REUSE_MAX_FILES="1"):
            source = self.start()
        linked = self.start(reuse_from=source["reuse_ref"])
        self.assertTrue(linked["context_reuse"]["files_limited"])
        self.assertEqual(linked["context_reuse"]["files"], {"stable":["src/layout.py"]})

    def test_three_client_review_fix_review_keeps_only_one_copy_of_findings(self):
        first = self.start()

        def fix(_node):
            self.file.write_text("replaced during the fix", encoding="utf-8")
            return "Adjusted layout and spacing"

        self.capture.output = fix
        second = self.start(self.b, user_input="apply the fix", harness="Tool X", reuse_from=first["reuse_ref"])
        self.capture.output = "reviewed"
        reviewed = self.start(harness="Another IDE", reuse_from=second["reuse_ref"], user_input="review changes")
        self.assertEqual(reviewed["context_reuse"]["files"], {"during": ["src/layout.py"]})
        self.assertEqual(str(self.payload()).count("P1: inspect"), 1)
        self.assertIn("Adjusted layout", str(self.payload()))
        self.assertNotIn("replaced during the fix", str(self.payload()))
        self.assertEqual(len(self.capture.prompts), 3)
        self.runtime.continue_session(reviewed["session_id"], user_input="only check the legend")
        self.assertEqual(str(self.payload()).count("Adjusted layout"), 1)
        self.assertNotIn("P1: inspect", str(self.payload()))

    def test_reviewer_keeps_high_priority_findings_after_long_review_and_short_fix(self):
        reports = [
            "Opening report " + ("details " * 900) + "\n" + ("\n".join(f"P2 issue {i}" for i in range(100)))
            + "\nP0: fix legend.py before delivery",
            "First finding " + ("detail " * 800) + " P0: fix legend.py before release " + ("pass " * 700),
            json.dumps({"summary": "first draft", "issues": [{"level": "P0", "text": "fix legend.py"}]}),
        ]
        for report in reports:
            with self.subTest(size=len(report)):
                self.capture.output = report
                first = self.start()
                self.capture.output = "fixed margin"
                second = self.start(self.b, reuse_from=first["reuse_ref"])
                self.assertIn("P0", str(self.payload()))
                self.capture.output = "review complete"
                third = self.start(reuse_from=second["reuse_ref"])
                packet = self.payload()["continuation_context"]
                self.assertIn("P0", str(packet))
                self.assertIn("fix legend.py", str(packet))
                self.assertEqual(len(packet), third["context_reuse"]["nodes"][0]["entries"])
                self.assertLessEqual(len(json.dumps(packet, ensure_ascii=False)), 2400)
                self.assertNotIn("details " * 100, str(packet))

    def test_same_session_and_thread_reuse_priority_findings_without_new_project(self):
        for shared in (True, False):
            with self.subTest(shared=shared):
                self.capture.output = "review " * 1000 + "\nP0: register missing title"
                data = {"workdir": str(self.path) if shared else None}
                if shared:
                    data["thread_id"] = self.store.create_thread(workdir=str(self.path))["thread_id"]
                first = self.start(**data)
                self.capture.output = "added title"
                for _ in range(2):
                    if shared:
                        current = self.start(self.b, **data)
                    else:
                        current = self.runtime.continue_session(first["session_id"], user_input="verify")
                    self.assertIn("P0: register missing title", str(self.payload()))
                    self.assertEqual(current["context_reuse"]["kind"], "thread" if shared else "turn")

    def test_old_session_without_file_stamps_is_a_hint_not_a_change_detection(self):
        source = self.start()
        old = self.store.get_v3_session(source["session_id"])
        old["metadata"].pop("task_files")
        saved = self.store.update_v3_session(old, expected_revision=old["revision"])
        linked = self.start(reuse_from=delegation.reference(saved))
        self.assertEqual(linked["context_reuse"]["files"], {"unknown": ["src/layout.py"]})
        with patch.dict(os.environ, AGENTBRIDGE_REUSE_MAX_FILES="0"):
            new = self.start(reuse_from=delegation.reference(saved))
            self.assertFalse(new["context_reuse"]["files"])
            self.assertFalse(new["context_reuse"]["files_limited"])
            self.assertNotIn("task_files", self.store.get_v3_session(new["session_id"])["metadata"])

    def test_reject_unavailable_history_even_on_an_indirect_link(self):
        source = self.start()
        record = self.store.get_v3_session(source["session_id"])
        record["metadata"]["reuse_sources"] = [{"cid": "codex:absent", "line": 1, "snapshot": "old"}]
        saved = self.store.update_v3_session(record, expected_revision=record["revision"])
        with patch("workbench.history_links.history_path", return_value=self.root / "missing"):
            with self.assertRaisesRegex(ConflictError, "已归档"):
                self.start(reuse_from=delegation.reference(saved))
        self.assertEqual(len(self.capture.prompts), 1)

    def test_structured_output_excludes_old_authorizations_messages_and_trace(self):
        self.capture.output = json.dumps({
            "result": "useful outcome", "checkpoint_id": "gate_private",
            "messages": [{"text": "never_replay"}], "write_approval": {"files": ["private.md"]},
            "details": {"decision": "old_approval"}, "trace": [{"text": "trace_private"}],
        })
        first = self.start()
        self.capture.output = "done"
        result = self.start(reuse_from=first["reuse_ref"])
        self.assertIn("useful outcome", str(self.payload()))
        self.assertFalse(result["context_reuse"]["files"])
        for secret in ("gate_private", "never_replay", "private.md", "old_approval", "trace_private"):
            self.assertNotIn(secret, str(self.payload()))

    def test_multiple_nodes_get_only_the_context_they_enable(self):
        source = self.start()
        self.capture.output = "next"
        target = flow({**model("one"), "include_thread_context": False},
                      {**model("two"), "include_thread_context": True}, model("three"))
        result = self.start(target, reuse_from=source["reuse_ref"])
        self.assertEqual([row["node_id"] for row in result["context_reuse"]["nodes"]], ["two"])
        self.assertEqual(["P1: inspect" in prompt for _, prompt in self.capture.prompts[1:]], [False, True, False])

    def test_file_candidates_with_spaces_multiple_paths_punctuation_and_links(self):
        note = self.path / "src/图 1.py"
        note.write_text("hidden", encoding="utf-8")
        self.capture.output = 'src/layout.py src/missing.py. "src/图 1.py" https://test.org/source/skip.py'
        first = self.start()
        linked = self.start(reuse_from=first["reuse_ref"])
        self.assertEqual(linked["context_reuse"]["files"], {
            "stable": ["src/layout.py", "src/图 1.py"], "missing": ["src/missing.py"],
        })

    def test_worker_claim_is_atomic_with_linked_source_revision(self):
        source = self.start()
        original = self.store.create_v3_session

        def race(record):
            old = self.store.get_v3_session(source["session_id"])
            self.store.update_v3_session(old, expected_revision=old["revision"])
            return original(record)

        with patch.object(self.store, "create_v3_session", side_effect=race):
            with self.assertRaisesRegex(ConflictError, "来源已变化"):
                self.start(reuse_from=source["reuse_ref"])
        self.assertEqual(len(self.store.list_v3_sessions()), 1)
        self.assertEqual(len(self.capture.prompts), 1)

    def test_no_explicit_workdir_can_continue_but_has_no_cross_flow_pointer(self):
        source = self.start(workdir=None)
        self.assertNotIn("reuse_ref", source)
        result = self.runtime.continue_session(source["session_id"], user_input="check")
        self.assertIn("P1: inspect", str(self.payload()))
        self.assertEqual(result["context_reuse"]["nodes"], [{"node_id": "audit", "entries": 1}])
        self.assertFalse(result["context_reuse"]["files"])

    def test_optional_budget_is_identical_for_custom_and_converted_runners(self):
        from workbench.workflow_v3 import convert_v2_to_v3
        source = self.start()
        contexts = []

        def runner(_node, _resolved, _system, context):
            contexts.append(context)
            return "checked"

        runtime = SessionRuntime(self.store, self.registry, model_runner=runner)
        converted = convert_v2_to_v3(self.store.get_template("direct_sol")["workflow"])
        converted.setdefault("schedule", {})["max_context_chars"] = 200
        for node in converted["nodes"]:
            if node["type"] == "model":
                node["config"]["system_prompt"] = "instruction"
        result = runtime.start_session(converted, **self.data, reuse_from=source["reuse_ref"])
        self.assertFalse(contexts[0].get("continuation_context"))
        self.assertEqual(result["context_reuse"]["nodes"][0]["entries"], 0)
        self.assertEqual(len(self.capture.prompts), 1)

    def test_opt_in_compact_receipt_preserves_full_output_and_never_shortens_a_gate(self):
        agent = GlobalMCPServer(self.runtime, self.registry)

        def call(name, **args):
            response = agent.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                             "params": {"name": name, "arguments": args}})["result"]
            self.assertFalse(response["isError"], response)
            return json.loads(response["content"][0]["text"])

        self.capture.output = "keep in full " * 600
        first = call("run_flow", **self.data, flow_ref=self.a, compact_result=True)
        full = call("get_session", session_id=first["session_id"])
        self.assertEqual(full["output"], first["output"])
        self.assertEqual(self.capture.output, first["output"])
        self.assertEqual(first["reuse_ref"], full["reuse_ref"])
        self.assertIn("history", first["omitted_fields"])
        self.assertLess(len(json.dumps(first)), len(json.dumps(full)))
        for key in ("workflow_snapshot", "history", "trace"):
            self.assertNotIn(key, first)
            self.assertIn(key, full)
        self.assertEqual(call("get_session", session_id=first["session_id"], compact_result=True), first)
        second = call("continue_session", session_id=first["session_id"], user_input="next", compact_result=True)
        self.assertEqual(second["turn"], 2)
        self.assertNotIn("history", second)
        gate = flow({"kind": "human_gate", "prompt": "Check result?"}, model("after"))
        pending = call("run_flow", **self.data, flow_ref=gate, reuse_from=second["reuse_ref"], compact_result=True)
        self.assertEqual(pending["status"], "awaiting_human")
        self.assertNotIn("omitted_fields", pending)
        self.assertTrue(pending["checkpoint_id"])
        self.assertIn("workflow_snapshot", pending)
        self.assertEqual(len(self.capture.prompts), 2)

    def test_cli_can_link_to_mcp_style_source(self):
        self.store.create_template({"id": "test_link", "name": "Test link", "workflow": self.b})
        source = self.start()
        ref = source["reuse_ref"]
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = run_cli(["--db", str(self.db), "--registry", str(self.registry.path),
                              "--workdir", str(self.path), "--v3-start", "test_link",
                              "--prompt", "validate", "--json", "--compact-result", "--reuse-from",
                              f"{ref['session_id']}:{ref['revision']}"], adapter_registry=self.capture)
        self.assertEqual(status, 0, err.getvalue())
        self.assertEqual(json.loads(out.getvalue())["context_reuse"]["kind"], "linked")
        self.assertNotIn("history", json.loads(out.getvalue()))
        self.assertIn("P1:", str(self.payload()))


if __name__ == "__main__":
    unittest.main()
