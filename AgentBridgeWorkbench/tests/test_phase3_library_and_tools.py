"""Offline integration tests for the Phase 3 library and local tools."""

from contextlib import closing, contextmanager
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import sqlite3
from subprocess import CompletedProcess, TimeoutExpired, list2cmdline
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.parse import quote

# Isolated unittest discovery adds the tests directory, so add the project source explicitly.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp_server import GlobalMCPServer
from workbench.registry_sync import SharedRegistryBridge
from workbench.server import create_server
from workbench.session_runtime import SessionRuntime
from workbench.storage import ConflictError, WorkbenchStore
from workbench.tool_plugins import ToolPluginRegistry
from workbench.workflow_v3 import validate_workflow_v3


ZOTERO = "zotero_obsidian_live"
RESEARCH = "research_project_flow"
ENGINEERING = "engineering_build_flow"
ENGINEERING_ASTRA_FIRST = "engineering_build_astra_first_flow"
NEON_DISPATCH = "neon_understand_dispatch_flow"
RUN_ID = "a123bc"
INTENT = {
    "name": "Summarize a review", "goal": "Assemble a traceable review summary",
    "steps": [{"id": "review", "kind": "model", "label": "Review", "role": "reviewer"}],
}


def visit(node, _binding, _prompt, context):
    if node["id"] == "plan_topics":
        return {"topics": [{"name": context["user_input"], "keywords": ["evidence"]}]}
    # The audit decision has a deliberately unrelated ID. It cannot authorize a write.
    return {"ok": True, "node": node["id"], "run_id": "f00d123"}


def completed_nodes(session):
    return [event["node_id"] for event in session["trace"] if event["event"] == "completed"]


class Phase3Tests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name).resolve()
        self.db_path = self.directory / "workbench.sqlite3"
        self.store = WorkbenchStore(self.db_path)
        self.addCleanup(self.store.close)
        self.registry = SharedRegistryBridge(self.directory / "registry.json")
        self.registry.load_or_seed()
        self.zotero_dir = self.directory / "zotero cli"
        self.zotero_dir.mkdir()
        (self.zotero_dir / "cli.py").write_text("raise RuntimeError('Injected runner required')\n", encoding="utf-8")
        settings_env = patch.dict(os.environ, {"ZOTERO_INTRO_LIB_DIR": "", "AGENTBRIDGE_ZOTERO_MODE": "demo"})
        settings_env.start()
        self.addCleanup(settings_env.stop)

    def live(self):
        self.store.update_tool_settings({"verification_mode": "demo", "zotero_mode": "live", "zotero_lib_dir": str(self.zotero_dir)})

    @contextmanager
    def server(self, db_path=None):
        server = create_server(db_path or self.db_path, port=0, registry=self.registry, model_runner=visit)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def http(self, port, method, path, payload=None, *, origin=None):
        headers = {"Content-Type": "application/json"}
        if origin is not None:
            headers["Origin"] = origin
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        connection = HTTPConnection("127.0.0.1", port, timeout=8)
        try:
            connection.request(method, path, body, headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def mcp(self, tool_name, /, **arguments):
        mcp = GlobalMCPServer(SessionRuntime(self.store, self.registry, model_runner=visit), self.registry)
        response = mcp.handle_request({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        })
        result = response["result"]
        return result["isError"], json.loads(result["content"][0]["text"])

    def create_group(self, port, name, *, origin=None):
        status, result = self.http(port, "POST", "/api/v3/groups", {"name": name}, origin=origin)
        self.assertEqual(status, 201, result)
        return result["group"]

    def library_records(self, port):
        status, result = self.http(port, "GET", "/api/v3/flows")
        self.assertEqual(status, 200, result)
        return {row["id"]: row for row in result["flows"]}

    def test_01_tools_http_settings_origin_validation_and_persistence(self):
        with self.server() as port:
            status, result = self.http(port, "GET", "/api/tools")
            self.assertEqual(status, 200)
            self.assertEqual(result["settings"], {"verification_mode": "demo", "zotero_mode": "demo", "zotero_lib_dir": ""})
            self.assertEqual({row["name"]: row["side_effect"] for row in result["tools"]}, {
                "zotero_status": "read_only", "zotero_inventory": "read_only", "zotero_recall": "read_only",
                "zotero_extract_preview": "read_only", "zotero_apply": "workspace_edit", "run_verifier": "read_only",
                "paper_style_collect": "read_only", "paper_style_preview": "read_only",
                "paper_style_write": "workspace_edit",
            })
            settings = {"verification_mode": "demo", "zotero_mode": "live", "zotero_lib_dir": str(self.zotero_dir)}
            status, _ = self.http(port, "PUT", "/api/tools/settings", {
                **settings, "padding": "x" * 70000,
            }, origin="https://foreign.invalid")
            self.assertEqual(status, 403)
            for invalid in ({"zotero_mode": "other"}, {"zotero_lib_dir": 17}):
                self.assertEqual(self.http(port, "PUT", "/api/tools/settings", invalid)[0], 400)
            self.assertEqual(self.store.get_tool_settings(), {"verification_mode": "demo", "zotero_mode": "demo", "zotero_lib_dir": ""})
            status, saved = self.http(port, "PUT", "/api/tools/settings", settings, origin=f"http://127.0.0.1:{port}")
            self.assertEqual((status, saved["settings"]), (200, settings))
        with self.server() as port:
            status, fetched = self.http(port, "GET", "/api/tools")
            self.assertEqual((status, fetched["settings"]), (200, settings))

    def test_02_live_cli_commands_topics_and_temporary_file_cleanup(self):
        calls, topic_files = [], []

        def runner(argv, **kwargs):
            calls.append(argv)
            self.assertEqual(Path(kwargs["cwd"]), self.zotero_dir)
            self.assertFalse(kwargs["shell"])
            self.assertIn("--json", argv)
            self.assertEqual(Path(argv[2]), self.zotero_dir / "cli.py")
            if "--topics" in argv:
                topic_file = Path(argv[argv.index("--topics") + 1])
                topic_files.append(topic_file)
                self.assertEqual(json.loads(topic_file.read_text(encoding="utf-8")), {
                    "topics": [{"name": "薄膜", "keywords": ["evidence"]}],
                })
            return CompletedProcess(argv, 0, json.dumps({"run_id": RUN_ID}), "")

        tools = ToolPluginRegistry(self.store, self.registry, subprocess_runner=runner)
        settings = {"verification_mode": "demo", "zotero_mode": "live", "zotero_lib_dir": str(self.zotero_dir)}
        self.assertEqual(tools.update_settings(settings), settings)
        self.assertEqual(self.store.get_tool_settings(), settings)
        capabilities = {"tool_policy": {"local_access": True, "workspace_write": False}}
        topics = {"topics": [{"name": "薄膜", "keywords": ["evidence"]}]}
        for name, payload in (("zotero_status", {}), ("zotero_inventory", {}), ("zotero_recall", topics),
                              ("zotero_extract_preview", topics)):
            result = tools.invoke({"id": name, "config": {}}, name, payload, capabilities)
            self.assertIsInstance(result, dict)
            self.assertEqual(result["run_id"], RUN_ID)
        self.assertEqual([argv[3] for argv in calls], ["status", "inventory", "recall", "extract"])
        extraction = calls[-1]
        self.assertIn("--dry-run", extraction)
        self.assertEqual(extraction[extraction.index("--model-source") + 1], "registry")
        self.assertEqual(Path(extraction[extraction.index("--registry") + 1]), self.registry.path)
        self.assertNotIn("--apply", extraction)
        self.assertEqual(len(topic_files), 2)
        self.assertTrue(all(not file.exists() for file in topic_files))

    def test_03_apply_requires_write_gate_safe_ids_and_exact_match(self):
        calls = []

        def runner(argv, **_kwargs):
            calls.append(argv)
            return CompletedProcess(argv, 0, '{"applied":true}', "")

        tools = ToolPluginRegistry(self.store, self.registry, runner=runner)
        write_gate = ["gate_confirm_extract", "gate_confirm_write"]
        rejected = (
            ("matching ID without write gate", ["gate_confirm_extract"], RUN_ID, RUN_ID),
            ("different safe IDs with write gate", write_gate, "a123BD", RUN_ID),
            ("same unsafe ID with write gate", write_gate, "../a123bc", "../a123bc"),
            ("same empty ID with write gate", write_gate, "", ""),
        )
        for mode in ("demo", "live"):
            if mode == "live":
                self.live()
            for case, gates, requested, approved in rejected:
                with self.subTest(mode=mode, case=case):
                    with self.assertRaises(ValueError):
                        tools.run("zotero_apply", {"run_id": requested, "approved_gates": write_gate},
                                  approved_gates=gates, approved_run_id=approved)
                    self.assertEqual(calls, [])
                    with self.assertRaises(ValueError):
                        tools.invoke({"id": "apply"}, "zotero_apply", {
                            "run_id": requested, "approved_gates": gates, "approved_run_id": approved,
                        }, {"tool_policy": {"workspace_write": True}})
                    self.assertEqual(calls, [])
        receipt = tools.run("zotero_apply", {"run_id": RUN_ID},
                            approved_gates=write_gate, approved_run_id=RUN_ID)
        self.assertTrue(receipt["applied"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][3:], ["apply", "--run-id", RUN_ID, "--json"])
        calls.clear()
        receipt = tools.invoke({"id": "apply"}, "zotero_apply", {
            "run_id": RUN_ID, "approved_gates": write_gate, "approved_run_id": RUN_ID,
        }, {"tool_policy": {"workspace_write": True}})
        self.assertIsInstance(receipt, dict)
        self.assertTrue(receipt["applied"])
        self.assertEqual([argv[3:] for argv in calls], [["apply", "--run-id", RUN_ID, "--json"]])

    def test_04_full_redaction_in_cli_results_exit_errors_and_runner_errors(self):
        self.live()
        text = 'credential-"\\雪\n-private'
        numeric = "58624937"
        escaped = json.dumps(text, ensure_ascii=True)[1:-1]
        for name, secret in (("fixture_text", text), ("fixture_number", numeric)):
            self.registry.upsert_card({
                "id": name, "name": name, "provider": "openai_compat", "model_id": name,
                "api_key": secret, "base_url": "http://127.0.0.1:9/v1",
            })
        echoed = {"raw": text, "escaped": escaped, "number": int(numeric), "nested": [{text: numeric}]}
        tool_results = iter((
            (0, json.dumps(echoed), ""),
            (1, "", f"stderr {text} {escaped} {numeric}"),
            (1, json.dumps({"error": echoed}), ""),
        ))

        def runner(argv, **_kwargs):
            try:
                code, stdout, stderr = next(tool_results)
            except StopIteration:
                raise OSError(f"runner {text} {escaped} {numeric}") from None
            return CompletedProcess(argv, code, stdout, stderr)

        tools = ToolPluginRegistry(self.store, self.registry, runner=runner)
        payload = tools.run("zotero_inventory")
        self.assertEqual(payload, {"raw": "[redacted]", "escaped": "[redacted]", "number": "[redacted]",
                                   "nested": [{"[redacted]": "[redacted]"}]})
        for _ in range(3):
            with self.assertRaises(RuntimeError) as raised:
                tools.run("zotero_status")
            message = str(raised.exception)
            for secret in (text, escaped, numeric):
                self.assertNotIn(secret, message)
            self.assertIn("[redacted]", message)

    def test_05_seeded_flows_validate_and_legacy_catalog_stays_legacy(self):
        expected = {"zotero_v3_gated", ZOTERO, RESEARCH, "research_project_dual_audit_flow",
                    ENGINEERING, ENGINEERING_ASTRA_FIRST, NEON_DISPATCH, "paper_style_profile_flow"}
        flows = SessionRuntime(self.store, self.registry).list_flows()
        self.assertEqual({flow["id"] for flow in flows if flow["format_version"] == 3}, expected)
        self.assertEqual({flow["id"] for flow in self.store.list_templates()}, {
            "blank", "direct_sol", "draft_review", "parallel_synth",
        })
        for flow in flows:
            if flow["id"] in expected:
                self.assertEqual(validate_workflow_v3(flow["workflow"])["format_version"], 3)

    def test_06_live_zotero_binds_write_to_the_persisted_session_preview(self):
        self.live()
        calls = []
        run_ids = iter(("a001", "b002"))

        def runner(argv, **_kwargs):
            command = argv[3]
            calls.append(argv[3:])
            if command == "recall":
                result = {"by_topic": {}, "gaps": []}
            elif command == "extract":
                result = {"run_id": next(run_ids), "verified_count": 1, "excerpts": []}
            else:
                result = {"applied": True, "run_id": argv[argv.index("--run-id") + 1]}
            return CompletedProcess(argv, 0, json.dumps(result), "")

        def open_runtime():
            store = WorkbenchStore(self.db_path)
            self.addCleanup(store.close)
            registry = SharedRegistryBridge(self.registry.path)
            plugins = ToolPluginRegistry(store, registry, runner=runner)
            return SessionRuntime(store, registry, model_runner=visit, tool_plugins=plugins)

        first = open_runtime().start_session(ZOTERO, "First topic")
        second = open_runtime().start_session(ZOTERO, "Second topic")
        self.assertEqual(first["gate_id"], "gate_confirm_extract")
        self.assertEqual(second["gate_id"], "gate_confirm_extract")
        self.assertEqual([argv[0] for argv in calls], ["recall", "recall"])
        first = open_runtime().resume_session(first["session_id"], decision="approve")
        second = self.approve(open_runtime(), second)
        self.assertEqual(first["preview"]["preview"]["run_id"], "a001")
        self.assertEqual(second["preview"]["preview"]["run_id"], "b002")
        self.assertEqual((first["gate_id"], second["gate_id"]), ("gate_confirm_write", "gate_confirm_write"))
        with self.assertRaisesRegex(ConflictError, "checkpoint_id"):
            open_runtime().resume_session(first["session_id"], decision="approve")
        self.assertEqual(open_runtime().get_session(first["session_id"])["gate_id"], "gate_confirm_write")
        with self.assertRaises(ConflictError):
            open_runtime().resume_session(first["session_id"], decision="approve", checkpoint_id=second["checkpoint_id"])
        self.assertEqual([argv[0] for argv in calls], ["recall", "recall", "extract", "extract"])
        result = self.approve(open_runtime(), first, user_input='{"run_id":"b002","approved_run_id":"b002"}')
        self.assertEqual(result["status"], "completed")
        self.assertEqual([argv for argv in calls if argv[0] == "apply"], [["apply", "--run-id", "a001", "--json"]])
        self.assertEqual(open_runtime().get_session(second["session_id"])["status"], "awaiting_human")

    @staticmethod
    def approve(runtime, session, **kwargs):
        return runtime.resume_session(session["session_id"], decision="approve",
                                      checkpoint_id=session["checkpoint_id"], **kwargs)

    def test_07_evidence_rejection_blocks_write(self):
        def model(node, binding, prompt, context):
            if node["id"] == "evidence_review":
                return {"ok": False, "feedback": "Missing source page"}
            return visit(node, binding, prompt, context)

        runtime = SessionRuntime(self.store, self.registry, model_runner=model)
        first = runtime.start_session(ZOTERO, "Thin-film growth")
        result = self.approve(runtime, first)
        self.assertEqual(result["status"], "completed")
        self.assertIn("review_blocked", completed_nodes(result))
        self.assertNotIn("zotero_apply", completed_nodes(result))

    def test_08_research_and_engineering_gates_control_implementation(self):
        runtime = SessionRuntime(self.store, self.registry, model_runner=visit)
        research = runtime.start_session(RESEARCH, "Test an isolated growth hypothesis")
        self.assertEqual(research["gate_id"], "gate_lock_hypothesis")
        self.assertNotIn("implement_simulation", completed_nodes(research))
        research = self.approve(runtime, research)
        self.assertEqual(research["gate_id"], "gate_confirm_release")
        self.assertTrue(research["preview"]["verification"]["offline_demo"])
        self.assertIn("run_independent_verifier", completed_nodes(research))
        self.assertEqual(self.approve(runtime, research)["status"], "completed")

        engineering = runtime.start_session(ENGINEERING, "Build a local data converter")
        self.assertEqual(engineering["gate_id"], "gate_confirm_scope")
        self.assertNotIn("implement_code", completed_nodes(engineering))
        engineering = self.approve(runtime, engineering)
        self.assertEqual(engineering["status"], "completed")
        self.assertIn("run_tests", completed_nodes(engineering))

    def test_09_intent_autosaves_on_http_and_mcp_and_accepts_explicit_preview(self):
        initial_count = len(self.store.list_templates(include_v3=True))
        with self.server() as port:
            status, saved = self.http(port, "POST", "/api/v3/compile-intent", {"intent": INTENT})
            self.assertEqual(status, 200)
            status, preview = self.http(port, "POST", "/api/v3/compile-intent", {
                "intent": INTENT, "save_as_template": False,
            })
            self.assertEqual((status, set(preview)), (200, {"workflow"}))
        failure, mcp_saved = self.mcp("compile_intent_flow", intent=INTENT)
        self.assertFalse(failure)
        failure, mcp_preview = self.mcp("compile_intent_flow", intent=INTENT, save_as_template=False)
        self.assertFalse(failure)
        self.assertEqual(set(mcp_preview), {"workflow"})
        library = {item["id"]: item for item in self.store.list_templates(include_v3=True)}
        self.assertEqual(len(library), initial_count + 2)
        self.assertEqual(library[saved["template_id"]]["workflow"], saved["workflow"])
        self.assertEqual(library[mcp_saved["template_id"]]["workflow"], mcp_saved["workflow"])

    def test_10_project_bindings_persist_and_resolve_shared_role_overrides(self):
        binding = {"project_id": "engineering_fixture", "flow_id": ENGINEERING,
                   "role_overrides": {"coordinator": {"card_id": "astra", "effort": "ultra"}}}
        with self.server() as port:
            self.assertEqual(self.http(port, "GET", "/api/v3/project-flows"), (200, []))
            self.assertEqual(self.http(port, "POST", "/api/v3/project-flows", binding,
                                       origin="https://foreign.invalid")[0], 403)
            status, stored = self.http(port, "POST", "/api/v3/project-flows", binding)
            self.assertIn(status, {200, 201})
            self.assertEqual((stored["project_id"], stored["flow_id"]), (binding["project_id"], ENGINEERING))
            status, result = self.http(port, "POST", "/api/sessions", {
                "project_id": binding["project_id"], "user_input": "Confirm the project scope",
            })
            self.assertEqual((status, result["gate_id"]), (201, "gate_confirm_scope"))
            self.assertEqual(result["active_bindings"]["plan_engineering"]["card_id"], "astra")
        failed, stored = self.mcp("bind_project_flow", project_id="research_fixture", flow_id=RESEARCH,
                                  role_overrides={"scientist": {"card_id": "sol", "effort": "low"}})
        self.assertFalse(failed)
        self.assertEqual(stored["flow_id"], RESEARCH)
        failed, session = self.mcp("run_flow", project_id="research_fixture", input="Confirm hypothesis")
        self.assertFalse(failed)
        self.assertEqual(session["gate_id"], "gate_lock_hypothesis")
        self.assertEqual(session["active_bindings"]["scientific_hypothesis_review"]["effort"], "low")
        failed, _ = self.mcp("bind_project_flow", project_id="research_fixture", flow_id=ENGINEERING,
                             role_overrides={"planner": {"card_id": "sol"}, "scientist": {"card_id": "absent"}})
        self.assertTrue(failed)
        with self.server() as port:
            status, existing = self.http(port, "GET", "/api/v3/project-flows")
        self.assertEqual(status, 200)
        self.assertIsInstance(existing, list)
        self.assertTrue(all(isinstance(row, dict) and isinstance(row.get("updated_at"), str) for row in existing))
        self.assertEqual({row["project_id"]: row["flow_id"] for row in existing}, {
            "engineering_fixture": ENGINEERING, "research_fixture": RESEARCH,
        })
        saved = json.loads(self.registry.path.read_text(encoding="utf-8"))["project_overrides"]
        self.assertEqual(saved["research_fixture"], {"scientist": {"card_id": "sol", "effort": "low"}})

    def test_11_verifier_live_runs_isolated_unittest_in_explicit_directory(self):
        self.store.update_tool_settings({"verification_mode": "live"})
        tests = self.directory / "tests"
        tests.mkdir()
        (tests / "test_fixture.py").write_text(
            "import sys, unittest\n"
            "class Fixture(unittest.TestCase):\n"
            "    def test_isolated(self):\n"
            "        self.assertEqual(sys.flags.isolated, 1)\n"
            "        self.assertTrue(sys.dont_write_bytecode)\n",
            encoding="utf-8",
        )
        tools = ToolPluginRegistry(self.store, self.registry)
        with self.assertRaises(ValueError):
            tools.run("run_verifier", {"workdir": str(self.directory)})
        result = tools.run("run_verifier", workdir=self.directory)
        self.assertTrue(result["passed"], result)
        self.assertFalse(result["offline_demo"])
        self.assertIn("Ran 1 test", result["stderr"])

    def test_12_tool_setting_environment_is_fallback_per_field(self):
        with patch.dict(os.environ, {"AGENTBRIDGE_ZOTERO_MODE": "live", "ZOTERO_INTRO_LIB_DIR": str(self.zotero_dir)}):
            self.assertEqual(self.store.get_tool_settings(), {"verification_mode": "demo", "zotero_mode": "live", "zotero_lib_dir": str(self.zotero_dir)})
            self.store.update_tool_settings({"zotero_mode": "demo"})
            self.assertEqual(self.store.get_tool_settings(), {"verification_mode": "demo", "zotero_mode": "demo", "zotero_lib_dir": str(self.zotero_dir)})
            self.store.update_tool_settings({"zotero_lib_dir": ""})
            self.assertEqual(self.store.get_tool_settings(), {"verification_mode": "demo", "zotero_mode": "demo", "zotero_lib_dir": ""})

    def test_13_research_release_requires_a_passing_verifier_receipt(self):
        self.store.update_tool_settings({"verification_mode": "live"})
        calls = []

        def runner(argv, **_kwargs):
            calls.append(argv)
            return CompletedProcess(argv, 1, "", "One fixture assertion failed")

        registry = ToolPluginRegistry(self.store, self.registry, runner=runner)
        runtime = SessionRuntime(self.store, self.registry, model_runner=visit, tool_plugins=registry)
        pending = runtime.start_session(RESEARCH, "Evaluate a release decision", workdir=self.directory)
        result = self.approve(runtime, pending)
        self.assertEqual(result["status"], "completed")
        self.assertIn("scientific_revision_needed", completed_nodes(result))
        self.assertNotIn("gate_confirm_release", completed_nodes(result))
        self.assertFalse(result["output"]["verification"]["passed"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1:5], ["-I", "-B", "-m", "unittest"])

    def test_14_clone_flow_via_http_and_mcp_creates_independent_editable_copy(self):
        original = self.store.get_template(RESEARCH)
        self.assertIsNotNone(original)
        with self.server() as port:
            self.assertEqual(
                self.http(port, "POST", "/api/v3/clone-flow", {"source_flow_id": RESEARCH},
                          origin="https://foreign.invalid")[0],
                403,
            )
            status, cloned = self.http(port, "POST", "/api/v3/clone-flow", {
                "source_flow_id": RESEARCH,
                "name": "薄膜 KMC 课题专属流",
                "category": "research",
                "description": "基于科研课题流复制定制",
            })
            self.assertEqual(status, 201)
            new_id = cloned["template_id"]
            self.assertNotEqual(new_id, RESEARCH)
            self.assertEqual(cloned["template"]["name"], "薄膜 KMC 课题专属流")
            self.assertEqual(cloned["template"]["category"], "research")
            self.assertEqual(cloned["workflow"]["name"], "薄膜 KMC 课题专属流")
            self.assertEqual(len(cloned["workflow"]["nodes"]), len(original["workflow"]["nodes"]))
            self.assertEqual(len(cloned["workflow"]["edges"]), len(original["workflow"]["edges"]))

            # Edit the cloned workflow and confirm the original flow stays untouched.
            edited_wf = json.loads(json.dumps(cloned["workflow"]))
            edited_wf["name"] = "薄膜 KMC 课题专属流 v2"
            edited_wf["nodes"][0]["label"] = "修改后的研究问题入口"
            put_status, updated = self.http(port, "PUT", f"/api/templates/{new_id}", {
                "name": edited_wf["name"],
                "category": "custom",
                "workflow": edited_wf,
            })
            self.assertEqual(put_status, 200)
            self.assertEqual(updated["name"], "薄膜 KMC 课题专属流 v2")
            self.assertEqual(self.store.get_template(RESEARCH)["name"], original["name"])
            self.assertEqual(
                self.store.get_template(RESEARCH)["workflow"]["nodes"][0]["label"],
                original["workflow"]["nodes"][0]["label"],
            )

            # Default copy names deduplicate automatically.
            s1, copy1 = self.http(port, "POST", "/api/v3/clone-flow", {"source_flow_id": ENGINEERING})
            s2, copy2 = self.http(port, "POST", "/api/v3/clone-flow", {"source_flow_id": ENGINEERING})
            self.assertEqual((s1, s2), (201, 201))
            self.assertNotEqual(copy1["template"]["name"], copy2["template"]["name"])
            self.assertIn("（副本）", copy1["template"]["name"])
            self.assertIn("（副本） 2", copy2["template"]["name"])

        failed, mcp_clone = self.mcp(
            "clone_flow", source_flow_id="zotero_obsidian_live", name="我的文献定制流",
            category="literature", template_id="my_zotero_clone",
        )
        self.assertFalse(failed)
        self.assertEqual(mcp_clone["flow_id"], "my_zotero_clone")
        self.assertEqual(mcp_clone["template"]["category"], "literature")
        failed, missing = self.mcp("clone_flow", source_flow_id="does_not_exist")
        self.assertTrue(failed)
        self.assertIn("Unknown flow", missing["error"])

    def test_15_flow_group_catalog_validation_and_origin(self):
        with self.server() as port:
            groups_path = "/api/v3/groups"
            status, initial = self.http(port, "GET", groups_path)
            self.assertEqual(status, 200)
            self.assertEqual(self.http(port, "GET", groups_path, origin="https://foreign.invalid")[0], 403)
            group = self.create_group(port, "  薄膜动力学  ", origin=f"http://127.0.0.1:{port}")
            self.assertIsInstance(group["id"], str)
            self.assertTrue(group["id"])
            self.assertEqual(group["name"], "薄膜动力学")
            duplicate, _ = self.http(port, "POST", groups_path, {"name": "薄膜动力学"})
            self.assertEqual(duplicate, 409)
            for invalid in ({}, {"name": 1}, {"name": " "}, {"name": "全部"}, {"name": " 未分组 "}):
                with self.subTest(invalid=invalid):
                    self.assertEqual(self.http(port, "POST", groups_path, invalid)[0], 400)

            group_path = f"{groups_path}/{group['id']}"
            mutations = (
                ("POST", groups_path, {"name": "Blocked"}),
                ("POST", f"{group_path}/flows", {"flow_id": RESEARCH}),
                ("DELETE", f"{group_path}/flows/{RESEARCH}", None),
                ("PUT", f"/api/v3/flows/{RESEARCH}/groups", {"group_ids": []}),
                ("DELETE", group_path, None),
            )
            before = self.library_records(port)[RESEARCH]["group_ids"]
            for method, path, data in mutations:
                with self.subTest(method=method, path=path):
                    self.assertEqual(self.http(port, method, path, data, origin="https://foreign.invalid")[0], 403)
            self.assertEqual(self.library_records(port)[RESEARCH]["group_ids"], before)
            status, current = self.http(port, "GET", groups_path)
            self.assertEqual(status, 200)
            self.assertCountEqual(current["groups"], [*initial["groups"], group])

    def test_16_group_membership_add_remove_replace_and_delete(self):
        original = self.store.get_template(RESEARCH)
        with self.server() as port:
            groups_path = "/api/v3/groups"
            first = self.create_group(port, "Growth")
            second = self.create_group(port, "AFM")
            group_path = f"{groups_path}/{first['id']}"
            flow_path = f"/api/v3/flows/{RESEARCH}/groups"
            initial = self.library_records(port)[RESEARCH]["group_ids"]
            for _ in range(2):
                self.assertEqual(self.http(port, "POST", f"{group_path}/flows", {"flow_id": RESEARCH})[0], 200)
            self.assertCountEqual(self.library_records(port)[RESEARCH]["group_ids"], [*initial, first["id"]])
            self.assertEqual(self.http(port, "DELETE", f"{group_path}/flows/{RESEARCH}")[0], 200)
            self.assertEqual(self.library_records(port)[RESEARCH]["group_ids"], initial)
            selected = [first["id"], second["id"]]
            self.assertEqual(self.http(port, "PUT", flow_path, {"group_ids": selected})[0], 200)
            self.assertCountEqual(self.library_records(port)[RESEARCH]["group_ids"], selected)

            invalid_requests = (
                ("POST", f"{group_path}/flows", {}, 400),
                ("POST", f"{group_path}/flows", {"flow_id": None}, 400),
                ("POST", f"{group_path}/flows", {"flow_id": "missing"}, 404),
                ("POST", f"{group_path}/flows", {"flow_id": "direct_sol"}, 400),
                ("POST", f"{groups_path}/missing/flows", {"flow_id": RESEARCH}, 404),
                ("DELETE", f"{group_path}/flows/missing", None, 404),
                ("DELETE", f"{groups_path}/missing/flows/{RESEARCH}", None, 404),
                ("PUT", "/api/v3/flows/missing/groups", {"group_ids": []}, 404),
                ("PUT", flow_path, {}, 400),
                ("PUT", flow_path, {"group_ids": None}, 400),
                ("PUT", flow_path, {"group_ids": "invalid"}, 400),
                ("PUT", flow_path, {"group_ids": [first["id"], 1]}, 400),
                ("PUT", flow_path, {"group_ids": [first["id"], "missing"]}, 404),
            )
            for method, path, data, expected in invalid_requests:
                with self.subTest(method=method, path=path, data=data):
                    status, result = self.http(port, method, path, data)
                    self.assertEqual(status, expected, result)
            self.assertCountEqual(self.library_records(port)[RESEARCH]["group_ids"], selected)

            self.assertEqual(self.http(port, "DELETE", group_path)[0], 200)
            self.assertEqual(self.http(port, "DELETE", group_path)[0], 404)
            flow = self.library_records(port)[RESEARCH]
            self.assertEqual(flow["group_ids"], [second["id"]])
            self.assertEqual(flow["workflow"], original["workflow"])
            self.assertEqual(self.http(port, "PUT", flow_path, {"group_ids": []})[0], 200)
            self.assertEqual(self.library_records(port)[RESEARCH]["group_ids"], [])

        with self.server() as port:
            self.assertEqual(self.library_records(port)[RESEARCH]["group_ids"], [])
            status, current = self.http(port, "GET", groups_path)
            self.assertEqual(status, 200)
            self.assertIn(second, current["groups"])
            self.assertNotIn(first, current["groups"])

    def test_17_clone_uses_inherited_explicit_or_empty_memberships(self):
        with self.server() as port:
            first = self.create_group(port, "KMC")
            second = self.create_group(port, "AFM")
            selected = [first["id"], second["id"]]
            status, _ = self.http(port, "PUT", f"/api/v3/flows/{RESEARCH}/groups", {"group_ids": selected})
            self.assertEqual(status, 200)
            for options, membership in (
                ({}, selected),
                ({"category": second["id"]}, [second["id"]]),
                ({"group_ids": [first["id"]]}, [first["id"]]),
                ({"group_ids": []}, []),
            ):
                with self.subTest(options=options):
                    status, cloned = self.http(port, "POST", "/api/v3/clone-flow", {
                        "source_flow_id": RESEARCH, **options,
                    })
                    self.assertEqual(status, 201, cloned)
                    self.assertCountEqual(cloned["template"]["group_ids"], membership)
                    records = self.library_records(port)
                    self.assertCountEqual(records[cloned["flow_id"]]["group_ids"], membership)
                    self.assertCountEqual(records[RESEARCH]["group_ids"], selected)

            status, result = self.http(port, "POST", "/api/v3/clone-flow", {
                "source_flow_id": RESEARCH, "template_id": "invalid_membership_clone",
                "group_ids": [first["id"], "missing"],
            })
            self.assertEqual(status, 404, result)
            self.assertNotIn("invalid_membership_clone", self.library_records(port))
            status, result = self.http(port, "POST", "/api/v3/clone-flow", {
                "source_flow_id": RESEARCH, "group_ids": None,
            })
            self.assertEqual(status, 400, result)

            status, cloned = self.http(port, "POST", "/api/v3/clone-flow", {
                "source_flow_id": "direct_sol", "category": "research",
            })
            self.assertEqual(status, 201, cloned)
            self.assertEqual(cloned["template"]["category"], "research")
            legacy = self.library_records(port)[cloned["flow_id"]]
            self.assertEqual(legacy["format_version"], 2)
            self.assertEqual(legacy["group_ids"], [])

    def test_18_editor_saves_memberships_and_flow_deletion_cascades(self):
        original = self.store.get_template(RESEARCH)
        flow_id = "editor/薄膜 fixtures"
        encoded = quote(flow_id, safe="")
        template_path = f"/api/templates/{encoded}"
        flow_path = f"/api/v3/flows/{encoded}/groups"
        template = {"id": flow_id, "name": "Editor fixture", "workflow": original["workflow"]}
        with self.server() as port:
            group = self.create_group(port, "Editor group")
            group_path = f"/api/v3/groups/{group['id']}/flows"
            groups = {"group_ids": [group["id"]]}
            foreign = "https://foreign.invalid"
            self.assertEqual(self.http(port, "POST", "/api/templates", {
                **template, "category": group["id"],
            }, origin=foreign)[0], 403)
            status, created = self.http(port, "POST", "/api/templates", {**template, **groups})
            self.assertEqual(status, 201, created)
            self.assertEqual(created["group_ids"], groups["group_ids"])

            status, updated = self.http(port, "PUT", template_path, {"name": "Edited fixture"})
            self.assertEqual(status, 200, updated)
            self.assertEqual(updated["group_ids"], groups["group_ids"])
            self.assertEqual(self.http(port, "PUT", template_path, {"group_ids": []}, origin=foreign)[0], 403)
            for invalid, expected in ((["missing"], 404), (None, 400)):
                status, result = self.http(port, "PUT", template_path, {
                    "name": "Rejected fixture", "group_ids": invalid,
                })
                self.assertEqual(status, expected, result)
            status, saved = self.http(port, "GET", template_path)
            self.assertEqual(status, 200, saved)
            self.assertEqual(saved["name"], "Edited fixture")
            self.assertEqual(saved["group_ids"], groups["group_ids"])

            self.assertEqual(self.http(port, "DELETE", f"{group_path}/{encoded}"), (200, {"group_ids": []}))
            self.assertEqual(self.http(port, "POST", group_path, {"flow_id": flow_id}), (200, groups))
            self.assertEqual(self.http(port, "PUT", flow_path, {"group_ids": []}), (200, {"group_ids": []}))
            self.assertEqual(self.http(port, "PUT", flow_path, groups), (200, groups))

            status, _ = self.http(port, "DELETE", template_path)
            self.assertEqual(status, 200)
            category = self.create_group(port, "Template category")
            status, recreated = self.http(port, "POST", "/api/templates", {**template, "category": category["id"]})
            self.assertEqual(status, 201, recreated)
            self.assertEqual(recreated["group_ids"], [category["id"]])
            self.assertEqual(self.library_records(port)[flow_id]["group_ids"], [category["id"]])
            status, catalog = self.http(port, "GET", "/api/v3/groups")
            self.assertEqual(status, 200)
            self.assertIn(group, catalog["groups"])

    def test_name_only_patch_renames_v3_template_without_changing_its_workflow_or_groups(self):
        path = f"/api/templates/{RESEARCH}"
        with self.server() as port:
            status, original = self.http(port, "GET", path)
            self.assertEqual(status, 200, original)
            self.assertTrue(original["group_ids"])
            other_name = self.store.get_template(ENGINEERING)["name"]

            for name, expected_status in (("  ", 400), (f" {other_name} ", 409)):
                status, result = self.http(port, "PATCH", path, {"name": name})
                self.assertEqual(status, expected_status, result)
            self.assertEqual(self.http(port, "GET", path), (200, original))

            expected = {
                **original,
                "name": "Renamed research flow",
                "workflow": {**original["workflow"], "name": "Renamed research flow"},
            }
            self.assertEqual(
                self.http(port, "PATCH", path, {"name": "  Renamed research flow  "}), (200, expected),
            )
            self.assertEqual(self.http(port, "GET", path), (200, expected))
            self.assertEqual(self.library_records(port)[RESEARCH]["name"], expected["name"])

            self.store.create_template({"name": expected["name"], "workflow": original["workflow"]})
            self.assertEqual(self.http(port, "PATCH", path, {"name": expected["name"]}), (200, expected))

    def test_19_migration_groups_legacy_v3_categories_once(self):
        old_path = self.directory / "pre-groups.sqlite3"
        research = self.store.get_template(RESEARCH)
        engineering = self.store.get_template(ENGINEERING)
        engineering.pop("category", None)
        custom = {**research, "id": "old_uncategorized", "workflow": dict(research["workflow"])}
        custom.pop("category", None)
        custom["workflow"].pop("category", None)
        gated = self.store.get_template("zotero_v3_gated")
        v2 = {**self.store.get_template("direct_sol"), "category": "research"}
        with closing(sqlite3.connect(old_path)) as connection, connection:
            connection.execute("CREATE TABLE settings (key TEXT PRIMARY KEY)")
            connection.executemany("INSERT INTO settings VALUES (?)", [(marker,) for marker in (
                "default_catalog_seeded", "v3_catalog_seeded", "phase3_catalog_seeded", "zotero_figures_catalog_seeded",
            )])
            connection.execute("CREATE TABLE templates (id TEXT PRIMARY KEY, record TEXT NOT NULL)")
            for template in (research, engineering, custom, gated, v2):
                template.pop("group_ids", None)
                connection.execute("INSERT INTO templates VALUES (?, ?)", (template["id"], json.dumps(template)))

        with self.server(old_path) as port:
            status, catalog = self.http(port, "GET", "/api/v3/groups")
            self.assertEqual(status, 200, catalog)
            groups = {row["name"]: row["id"] for row in catalog["groups"]}
            self.assertEqual(set(groups), {"文献素材", "科研课题", "工程构建", "自定义"})
            records = self.library_records(port)
            self.assertEqual({key: value["group_ids"] for key, value in records.items()}, {
                RESEARCH: [groups["科研课题"]],
                "research_project_dual_audit_flow": [groups["科研课题"]],
                ENGINEERING: [groups["工程构建"]],
                ENGINEERING_ASTRA_FIRST: [groups["工程构建"]],
                "paper_style_profile_flow": [groups["科研课题"]],
                NEON_DISPATCH: [groups["自定义"]],
                "old_uncategorized": [groups["自定义"]], "zotero_v3_gated": [groups["文献素材"]], "direct_sol": [],
            })
            self.assertEqual(records[RESEARCH]["workflow"], research["workflow"])
            self.assertEqual(self.http(port, "DELETE", f"/api/v3/groups/{groups['科研课题']}")[0], 200)
            self.assertEqual(self.http(port, "PUT", f"/api/v3/flows/{ENGINEERING}/groups", {"group_ids": []})[0], 200)

        with self.server(old_path) as port:
            status, catalog = self.http(port, "GET", "/api/v3/groups")
            self.assertEqual(status, 200, catalog)
            self.assertEqual({row["name"] for row in catalog["groups"]}, {"文献素材", "工程构建", "自定义"})
            records = self.library_records(port)
            self.assertEqual(records[RESEARCH]["group_ids"], [])
            self.assertEqual(records[ENGINEERING]["group_ids"], [])

    def test_20_astra_hardening_cross_origin_v3_delete_and_secret_group_name(self):
        self.store.create_model_card({
            "id": "secret_guard_card", "name": "Secret Guard", "provider": "openai_compat",
            "model_id": "test-model", "base_url": "http://127.0.0.1:9", "api_key": "sk-group-secret-9999",
        })
        with self.server() as port:
            status, created = self.http(port, "POST", "/api/v3/clone-flow", {
                "source_flow_id": RESEARCH, "name": "Protected Clone",
            })
            self.assertEqual(status, 201)
            flow_id = created["template_id"]
            # Cross-origin DELETE of a V3 template must be blocked with 403 and preserve template + groups.
            del_status, _ = self.http(
                port, "DELETE", f"/api/templates/{flow_id}", origin="https://foreign.invalid",
            )
            self.assertEqual(del_status, 403)
            self.assertIsNotNone(self.store.get_template(flow_id))
            self.assertTrue(self.store.flow_group_map().get(flow_id))
            # Group names containing registered secrets must be rejected before persistence.
            bad_status, _ = self.http(port, "POST", "/api/v3/groups", {"name": "team sk-group-secret-9999"})
            self.assertEqual(bad_status, 400)
            self.assertNotIn(
                "sk-group-secret-9999",
                json.dumps(self.store.list_flow_groups(), ensure_ascii=False),
            )

    def test_21_usage_telemetry_persistence_aggregation_mcp_and_agy_empty_guard(self):
        from workbench.adapters import AdapterRegistry, parse_agy_stdout
        from workbench.telemetry import sanitize_error_text, summarize_trace_usage

        with self.assertRaises(ValueError):
            parse_agy_stdout(json.dumps({"status": "SUCCESS", "response": "   "}))
        fallback_parsed = parse_agy_stdout(json.dumps({"status": "SUCCESS", "response": "   ", "text": "有效正文"}))
        self.assertEqual(fallback_parsed["output_text"], "有效正文")
        self.assertNotIn("live-secret-token", sanitize_error_text("HTTP 401 Authorization: Bearer live-secret-token"))
        skip_summary = summarize_trace_usage([
            {"node_id": "a", "type": "model", "event": "completed", "usage": {"input_tokens": 100, "output_tokens": 20}},
            {"node_id": "b", "type": "model", "event": "skipped"},
        ])
        self.assertEqual((skip_summary["calls"], skip_summary["failed"]), (1, 0))

        def fake_cli(argv, **_kwargs):
            if "--output-format" in argv:
                payload = {
                    "status": "SUCCESS",
                    "response": "规划方案正文",
                    "usage": {"input_tokens": 14000, "output_tokens": 320, "thinking_tokens": 120, "cache_read_tokens": 0, "total_tokens": 14320},
                }
                return (0, json.dumps(payload, ensure_ascii=False), "")
            events = [
                {"type": "thread.started", "thread_id": "thr_1"},
                {"type": "item.completed", "item": {"type": "agent_message", "phase": "final", "text": "执行完成"}},
                {"type": "turn.completed", "usage": {"input_tokens": 20000, "cached_input_tokens": 16000, "output_tokens": 800, "reasoning_output_tokens": 250}},
            ]
            return (0, "\n".join(json.dumps(e, ensure_ascii=False) for e in events), "")

        adapter = AdapterRegistry(process_runner=fake_cli)
        runtime = SessionRuntime(self.store, self.registry, adapter_registry=adapter)
        paused = runtime.start_session(ENGINEERING, "实现节点级监控", workdir=self.directory)
        self.assertEqual(paused["status"], "awaiting_human")
        self.assertEqual(paused["usage_summary"]["total_tokens"], 14320)
        self.assertEqual(paused["usage_summary"]["calls"], 1)

        completed = runtime.resume_session(
            paused["session_id"], decision="approve", checkpoint_id=paused["checkpoint_id"],
            model_overrides={"implement_code": {"card_id": "sol", "effort": "ultra"}},
        )
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["usage_summary"]["calls"], 3)
        self.assertGreater(completed["usage_summary"]["cached_input_tokens"], 0)

        with self.server() as port:
            self.assertEqual(self.http(port, "GET", "/api/v3/metrics", origin="https://foreign.invalid")[0], 403)
            self.assertEqual(self.http(port, "DELETE", "/api/v3/metrics", origin="https://foreign.invalid")[0], 403)
            status, report = self.http(port, "GET", f"/api/v3/metrics?session_id={paused['session_id']}")
            self.assertEqual(status, 200)
            self.assertEqual(report["totals"]["calls"], 3)
            self.assertEqual(report["totals"]["input_tokens"], 54000)
            self.assertEqual(report["totals"]["cached_input_tokens"], 32000)
            self.assertEqual(report["totals"]["uncached_input_tokens"], 22000)
            self.assertEqual(report["totals"]["output_tokens"], 1920)
            self.assertEqual(report["totals"]["reasoning_tokens"], 620)
            self.assertEqual(len(report["by_node"]), 3)
            self.assertEqual(len(report["recent_sessions"]), 1)

        failed, mcp_report = self.mcp("get_usage_metrics", session_id=paused["session_id"], limit=50)
        self.assertFalse(failed)
        self.assertEqual(mcp_report["totals"]["calls"], 3)
        self.assertEqual(mcp_report["totals"]["total_tokens"], report["totals"]["total_tokens"])

        with self.server() as port:
            blank_del_status, _ = self.http(port, "DELETE", "/api/v3/metrics?session_id=")
            self.assertEqual(blank_del_status, 400)
            _, still_present = self.http(port, "GET", f"/api/v3/metrics?session_id={paused['session_id']}")
            self.assertEqual(still_present["totals"]["calls"], 3)
            del_status, _ = self.http(port, "DELETE", f"/api/v3/metrics?session_id={paused['session_id']}")
            self.assertEqual(del_status, 200)
            _, after = self.http(port, "GET", f"/api/v3/metrics?session_id={paused['session_id']}")
            self.assertEqual(after["totals"]["calls"], 0)

    def test_22_mcp_app_resources_entrypoints_and_launcher_helpers(self):
        import subprocess
        import launch_workbench_app

        def rpc(request_id, method, params=None):
            return {"id": request_id, "jsonrpc": "2.0", "method": method, "params": params or {}}

        requests = [
            rpc(1, "initialize", {"protocolVersion": "2024-11-05"}),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            rpc(2, "resources/list"),
            rpc(3, "resources/read", {"uri": "ui://agentbridge/workbench.html"}),
            rpc(4, "resources/read", {"uri": "ui://agentbridge/missing.html"}),
            rpc(5, "tools/list"),
            rpc(6, "tools/call", {"name": "open_workbench", "arguments": {}}),
            rpc(7, "tools/call", {"name": "app_clear_usage_metrics", "arguments": {"session_id": ""}}),
        ]
        reply = subprocess.run(
            [
                sys.executable, "-I", "-B", str(ROOT / "mcp_server.py"),
                "--db", str(self.db_path),
                "--registry", str(self.directory / "registry.json"),
            ],
            input="".join(json.dumps(item) + "\n" for item in requests),
            capture_output=True, text=True, encoding="utf-8", timeout=20,
        )
        self.assertEqual(reply.returncode, 0, reply.stderr)
        responses = [json.loads(line) for line in reply.stdout.splitlines()]
        self.assertEqual(len(responses), 7)

        init_result = responses[0]["result"]
        self.assertIn("resources", init_result["capabilities"])

        resources = responses[1]["result"]["resources"]
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]["uri"], "ui://agentbridge/workbench.html")
        self.assertEqual(resources[0]["mimeType"], "text/html;profile=mcp-app")

        contents = responses[2]["result"]["contents"]
        self.assertEqual(len(contents), 1)
        self.assertEqual(contents[0]["mimeType"], "text/html;profile=mcp-app")
        html = contents[0]["text"]
        self.assertLess(len(html.encode("utf-8")), 10 * 1024 * 1024)
        self.assertIn("ui/initialize", html)
        self.assertIn("2026-01-26", html)
        self.assertIn("app_workbench_snapshot", html)

        self.assertIn("error", responses[3])
        self.assertEqual(responses[3]["error"]["code"], -32602)

        tools = {tool["name"]: tool for tool in responses[4]["result"]["tools"]}
        self.assertEqual(len(tools), 19)
        self.assertTrue({"list_threads", "get_thread", "manage_thread", "continue_session"} <= tools.keys())
        open_meta = tools["open_workbench"]["_meta"]
        self.assertEqual(open_meta["ui"]["resourceUri"], "ui://agentbridge/workbench.html")
        entrypoint_types = {entry["type"] for entry in open_meta["com.google.antigravity/ui"]["entrypoints"]}
        self.assertEqual(entrypoint_types, {"aux_pane", "global"})
        self.assertEqual(tools["get_usage_metrics"]["_meta"]["ui"]["resourceUri"], "ui://agentbridge/workbench.html")
        self.assertEqual(tools["app_workbench_snapshot"]["_meta"]["ui"]["visibility"], ["app"])
        self.assertEqual(tools["app_clear_usage_metrics"]["_meta"]["ui"]["visibility"], ["app"])

        open_result = responses[5]["result"]
        self.assertFalse(open_result["isError"])
        snapshot = open_result["structuredContent"]
        self.assertEqual(snapshot["view"], "monitor")
        for key in ("metrics", "models", "flows", "groups", "sessions"):
            self.assertIn(key, snapshot)
        self.assertLess(len(open_result["content"][0]["text"].encode("utf-8")), 1024 * 1024)

        blank_clear = responses[6]["result"]
        self.assertTrue(blank_clear["isError"])

        with self.server() as port:
            self.assertTrue(launch_workbench_app.is_server_ready("127.0.0.1", port))
            cmd = launch_workbench_app.build_browser_command(
                "msedge.exe",
                launch_workbench_app.base_url("127.0.0.1", port),
                Path(self.directory) / "profile",
            )
            self.assertIn(f"--app=http://127.0.0.1:{port}/", cmd)
            self.assertIn("--disable-background-mode", cmd)

        forbidden = ("C:\\Users\\Administrator", "D:\\AI\\", "D:\\Anaconda")
        for rel in (
            "launch_workbench_app.py",
            "start_workbench_app.cmd",
            "启动AgentBridge画布.vbs",
            "mcp_app/workbench_app.html",
        ):
            text = (ROOT / rel).read_text(encoding="utf-8")
            for marker in forbidden:
                self.assertNotIn(marker, text, f"Hardcoded path {marker} leaked into {rel}")

    def test_23_agy_plan_nodes_are_text_only_and_retry_after_denied_commands(self):
        from workbench.adapters import (
            AGY_TEXT_ONLY_NOTE, AGY_TEXT_ONLY_RETRY_NOTE, AdapterRegistry, AgyDeniedActionsError,
            build_agy_command, parse_agy_stdout,
        )

        denied_payload = json.dumps({
            "status": "SUCCESS", "response": "",
            "usage": {"input_tokens": 23000, "output_tokens": 400, "total_tokens": 23400},
            "denied_actions": [{"action": "command", "display_name": "Bash"}],
        })
        with self.assertRaises(AgyDeniedActionsError) as caught:
            parse_agy_stdout(denied_payload)
        self.assertIn("Bash", str(caught.exception))
        self.assertEqual(caught.exception.usage["input_tokens"], 23000)

        long_prompt = "规划" * 20000
        argv = build_agy_command("agy", "claude", long_prompt, 60, prompt_note=AGY_TEXT_ONLY_NOTE)
        self.assertTrue(argv[-1].endswith(AGY_TEXT_ONLY_NOTE))
        self.assertIn("[context truncated]", argv[-1])
        self.assertIn("--sandbox", argv)
        self.assertNotIn("--disable-slash-commands", argv)

        slash_argv = build_agy_command("agy", "claude", "/goal hijack", 60, agy_mode="plan")
        self.assertFalse(slash_argv[-1].lstrip().startswith("/"))
        edit_argv = build_agy_command("agy", "claude", "edit", 60, agy_mode="accept-edits")
        self.assertIn("--disable-slash-commands", edit_argv)
        self.assertNotIn("--sandbox", edit_argv)
        with self.assertRaises(ValueError):
            parse_agy_stdout(json.dumps({"status": "ERROR", "response": "", "error": "quota reached"}))

        card = {"id": "claude_opus", "provider": "agy_cli", "model_id": "claude", "executable": "agy", "agy_mode": "plan"}
        calls = []

        def flaky(argv, **_kwargs):
            calls.append(argv[-1])
            if len(calls) == 1:
                return (0, denied_payload, "")
            return (0, json.dumps({
                "status": "SUCCESS", "response": "改造方案正文",
                "usage": {"input_tokens": 24000, "output_tokens": 900, "total_tokens": 24900},
            }, ensure_ascii=False), "")

        result = AdapterRegistry(process_runner=flaky).invoke(
            card, "请给出方案", effort="high", timeout_s=60, sandbox_mode="read-only",
        )
        self.assertEqual(result["output_text"], "改造方案正文")
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0].endswith(AGY_TEXT_ONLY_NOTE))
        self.assertTrue(calls[1].endswith(AGY_TEXT_ONLY_RETRY_NOTE))
        self.assertEqual(result["usage"]["input_tokens"], 47000)
        self.assertEqual(result["retried_after_denied_actions"], ["Bash"])

        always_denied = []

        def stubborn(argv, **_kwargs):
            always_denied.append(argv[-1])
            return (0, denied_payload, "")

        with self.assertRaises(AgyDeniedActionsError) as repeated:
            AdapterRegistry(process_runner=stubborn).invoke(
                card, "请给出方案", effort="high", timeout_s=60, sandbox_mode="read-only",
            )
        self.assertEqual(len(always_denied), 2)
        self.assertEqual(repeated.exception.usage["input_tokens"], 46000)

        edit_calls = []

        def editor(argv, **_kwargs):
            edit_calls.append(argv[-1])
            return (0, denied_payload, "")

        with self.assertRaises(AgyDeniedActionsError):
            AdapterRegistry(process_runner=editor).invoke(
                {**card, "agy_mode": "accept-edits"}, "改代码", effort="high", timeout_s=60, sandbox_mode="read-only",
            )
        self.assertEqual(edit_calls, ["改代码"])

    def test_24_live_streaming_telemetry_timeout_usage_v2_and_token_compaction(self):
        import subprocess
        from workbench.adapters import AdapterRegistry, parse_codex_stdout
        from workbench.executor import WorkflowExecutor
        from workbench.telemetry import summarize_metrics
        from workbench.workflow_v3 import WorkflowV3Executor

        # 1. Upsert in-place for running -> live update -> completed leaves 1 row
        self.store.record_node_metric({
            "id": "live_row_1", "session_id": "s_live", "flow_id": ENGINEERING, "flow_name": "工程流",
            "node_id": "implement_code", "node_label": "实施代码改动", "node_type": "model",
            "role": "executor", "card_id": "sol", "model_id": "gpt-6.2-sol", "provider": "codex_cli",
            "effort": "ultra", "status": "running", "input_tokens": 5000, "total_tokens": 5000, "latency_ms": 1200,
        })
        mid_summary = summarize_metrics(self.store.list_node_metrics(session_id="s_live"))
        self.assertEqual(mid_summary["totals"]["running"], 1)
        self.assertEqual(len(mid_summary["active_runs"]), 1)

        self.store.record_node_metric({
            "id": "live_row_1", "session_id": "s_live", "flow_id": ENGINEERING, "flow_name": "工程流",
            "node_id": "implement_code", "node_label": "实施代码改动", "node_type": "model",
            "role": "executor", "card_id": "sol", "model_id": "gpt-6.2-sol", "provider": "codex_cli",
            "effort": "ultra", "status": "completed", "input_tokens": 12000, "cached_input_tokens": 8000,
            "uncached_input_tokens": 4000, "output_tokens": 900, "total_tokens": 12900, "latency_ms": 4800,
        })
        final_rows = self.store.list_node_metrics(session_id="s_live")
        self.assertEqual(len(final_rows), 1)
        final_summary = summarize_metrics(final_rows)
        self.assertEqual((final_summary["totals"]["running"], final_summary["totals"]["completed"]), (0, 1))
        self.assertEqual(final_summary["totals"]["total_tokens"], 12900)
        self.assertEqual(final_summary["active_runs"], [])

        # 2. Multi-turn Codex JSONL sums usage and TimeoutExpired recovers partial usage
        two_turns = "\n".join(json.dumps(ev) for ev in (
            {"type": "thread.started", "thread_id": "t1"},
            {"type": "turn.completed", "usage": {"input_tokens": 1000, "cached_input_tokens": 500, "output_tokens": 100}},
            {"type": "item.completed", "item": {"type": "agent_message", "phase": "final", "text": "完成"}},
            {"type": "turn.completed", "usage": {"input_tokens": 2000, "cached_input_tokens": 1500, "output_tokens": 200}},
        ))
        parsed = parse_codex_stdout(two_turns)
        self.assertEqual((parsed["usage"]["input_tokens"], parsed["usage"]["output_tokens"]), (3000, 300))

        seen_timeouts = []

        def codex_only_timeout(argv, *, timeout=None, **_kwargs):
            if "--output-format" in argv:
                return (0, json.dumps({"status": "SUCCESS", "response": "精简方案", "usage": {"input_tokens": 500, "output_tokens": 50}}), "")
            seen_timeouts.append(timeout)
            raise subprocess.TimeoutExpired(argv, timeout or 900, output=two_turns)

        rt2 = SessionRuntime(self.store, self.registry, adapter_registry=AdapterRegistry(process_runner=codex_only_timeout))
        gate = rt2.start_session(ENGINEERING, "测试编码节点超时恢复", workdir=self.directory)
        self.assertEqual(gate["status"], "awaiting_human")
        with self.assertRaises(RuntimeError):
            rt2.resume_session(gate["session_id"], decision="approve", checkpoint_id=gate["checkpoint_id"])
        self.assertEqual(len(seen_timeouts), 1)
        card_timeout = self.store.get_model_card("sol")["timeout_s"]
        self.assertLessEqual(seen_timeouts[0], card_timeout)
        self.assertAlmostEqual(seen_timeouts[0], card_timeout, delta=5)
        metrics = self.store.list_node_metrics(session_id=gate["session_id"])
        impl_row = next(r for r in metrics if r["node_id"] == "implement_code")
        self.assertEqual(impl_row["status"], "failed")
        self.assertEqual(impl_row["total_tokens"], 3300)

        # 3. Context compaction trims oversized fields cleanly
        compacted = WorkflowV3Executor._compact_payload({"a": "X" * 8000, "b": "Y" * 8000}, 6000)
        self.assertLess(len(compacted["a"]), 4000)
        self.assertIn("omitted", compacted["a"])
        fb = WorkflowV3Executor._compact_feedback({"g1": {"decision": "approve", "user_input": "  ok  ", "extra": "drop"}})
        self.assertEqual(fb, {"g1": {"decision": "approve", "user_input": "ok"}})

        # 4. Legacy v2 WorkflowExecutor also records node_metrics
        convo = self.store.create_conversation({"title": "V2监控测试", "template_id": "direct_sol"})

        def fake_v2_cli(argv, **_kwargs):
            return (0, two_turns, "")

        v2_exec = WorkflowExecutor(self.store, AdapterRegistry(process_runner=fake_v2_cli))
        turn = v2_exec.run_turn(convo["id"], "测试 v2 监控记录")
        self.assertEqual(turn["status"], "completed")
        v2_metrics = self.store.list_node_metrics(session_id=convo["id"])
        self.assertEqual(len(v2_metrics), 1)
        self.assertEqual((v2_metrics[0]["status"], v2_metrics[0]["total_tokens"]), ("completed", 3300))

    def test_25_retry_failed_node_agy_session_reuse_and_quota_429(self):
        from workbench.adapters import AdapterRegistry, AgyQuotaExceededError, parse_agy_stdout

        # 1. Friendly 429 quota error parsing (both stderr exit-code and JSON ERROR payload)
        with self.assertRaises(AgyQuotaExceededError) as q1:
            parse_agy_stdout(json.dumps({
                "status": "ERROR", "response": "",
                "error": "RESOURCE_EXHAUSTED (code 429): Third-party quota reached. Resets in 2h15m.",
            }))
        self.assertIn("配额已用尽", str(q1.exception))
        self.assertIn("2h15m", str(q1.exception))
        self.assertIn("从失败节点重试", str(q1.exception))

        quota_calls = []

        def quota_cli(argv, **_kwargs):
            quota_calls.append(argv)
            return (1, "", "error: Third-party quota reached. Please switch to Gemini models. Resets in 4h51m24s.")

        agy_card = {"id": "claude_opus", "provider": "agy_cli", "model_id": "claude", "executable": "agy", "agy_mode": "plan"}
        with self.assertRaises(AgyQuotaExceededError) as q2:
            AdapterRegistry(process_runner=quota_cli).invoke(
                agy_card, "测试", effort="high", timeout_s=60, sandbox_mode="read-only",
                resume_conversation_id="conv-prev",
            )
        self.assertEqual(len(quota_calls), 1)
        self.assertIn("4h51m24s", str(q2.exception))

        # 2. Same-session agy_cli --resume cache reuse + fallback on stale conversation ID
        agy_argvs = []

        def reuse_cli(argv, **_kwargs):
            agy_argvs.append(list(argv))
            if "--resume" in argv and len(agy_argvs) == 3:
                return (1, "", "conversation not found")
            return (0, json.dumps({
                "conversation_id": "conv-warm-1", "status": "SUCCESS", "response": f"step-{len(agy_argvs)}",
                "usage": {"input_tokens": 1000, "cache_read_tokens": 800 if "--resume" in argv else 0, "output_tokens": 50},
            }), "")

        two_agy_flow = {
            "format_version": 3, "name": "双只读复用测试", "goal": "验证 agy 会话复用",
            "nodes": [
                {"id": "inp", "type": "user_input", "label": "输入", "config": {}},
                {"id": "step1", "type": "model", "label": "步1", "config": {
                    "role": "planner", "card_id": "neon", "effort_override": "high",
                    "capability_preset": "read_only", "system_prompt": "第一步",
                }},
                {"id": "step2", "type": "model", "label": "步2", "config": {
                    "role": "coordinator", "card_id": "neon", "effort_override": "high",
                    "capability_preset": "read_only", "system_prompt": "第二步",
                }},
                {"id": "step3", "type": "model", "label": "步3", "config": {
                    "role": "reviewer", "card_id": "neon", "effort_override": "high",
                    "capability_preset": "read_only", "system_prompt": "第三步",
                }},
                {"id": "out", "type": "final_output", "label": "输出", "config": {}},
            ],
            "edges": [
                {"source": "inp", "target": "step1"}, {"source": "step1", "target": "step2"},
                {"source": "step2", "target": "step3"}, {"source": "step3", "target": "out"},
            ],
        }
        rt_reuse = SessionRuntime(self.store, self.registry, adapter_registry=AdapterRegistry(process_runner=reuse_cli))
        done_reuse = rt_reuse.start_session(two_agy_flow, "测试缓存复用", workdir=self.directory)
        self.assertEqual(done_reuse["status"], "completed")
        self.assertNotIn("--resume", agy_argvs[0])
        self.assertIn("--resume", agy_argvs[1])
        self.assertEqual(agy_argvs[1][agy_argvs[1].index("--resume") + 1], "conv-warm-1")
        # step3 tried --resume (failed as stale), then automatically fell back without --resume!
        self.assertIn("--resume", agy_argvs[2])
        self.assertNotIn("--resume", agy_argvs[3])

        # 3. Failed-node checkpoint preservation + retry without re-running completed nodes (HTTP + MCP)
        call_log = []

        def flaky_flow_cli(argv, *, input=None, **_kwargs):
            if "--output-format" in argv:
                call_log.append(("plan", argv))
                return (0, json.dumps({"status": "SUCCESS", "response": "已完成规划", "usage": {"input_tokens": 500, "output_tokens": 100}}), "")
            if "review" in (input or "").lower() or len([x for x in call_log if x[0] == "impl"]) >= 2:
                call_log.append(("review", argv))
                return (0, "\n".join(json.dumps(e) for e in (
                    {"type": "item.completed", "item": {"type": "agent_message", "phase": "final", "text": "审查通过"}},
                    {"type": "turn.completed", "usage": {"input_tokens": 400, "output_tokens": 40}},
                )), "")
            call_log.append(("impl", argv, input))
            if len([x for x in call_log if x[0] == "impl"]) == 1:
                return (1, "", "simulated executor failure")
            return (0, "\n".join(json.dumps(e) for e in (
                {"type": "item.completed", "item": {"type": "agent_message", "phase": "final", "text": "重试实施成功"}},
                {"type": "turn.completed", "usage": {"input_tokens": 800, "output_tokens": 80}},
            )), "")

        rt_retry = SessionRuntime(self.store, self.registry, adapter_registry=AdapterRegistry(process_runner=flaky_flow_cli))
        paused = rt_retry.start_session(ENGINEERING, "测试失败断点续跑", workdir=self.directory)
        self.assertEqual(paused["status"], "awaiting_human")
        with self.assertRaises(RuntimeError):
            rt_retry.resume_session(paused["session_id"], decision="approve", checkpoint_id=paused["checkpoint_id"])

        failed_view = rt_retry.get_session(paused["session_id"])
        self.assertEqual(failed_view["status"], "failed")
        self.assertTrue(failed_view["can_retry"])
        self.assertEqual(failed_view["failed_node"]["node_id"], "implement_code")
        self.assertEqual(len([x for x in call_log if x[0] == "plan"]), 1)

        # Retry from failed node with model/effort override and retry_note -> plan is NOT re-run!
        retried = rt_retry.retry_session(
            paused["session_id"],
            model_overrides={"implement_code": {"card_id": "sol", "effort": "high"}},
            user_input="改用 high 继续",
        )
        self.assertEqual(retried["status"], "completed")
        self.assertFalse(retried["can_retry"])
        self.assertEqual(len([x for x in call_log if x[0] == "plan"]), 1)
        impl_calls = [x for x in call_log if x[0] == "impl"]
        self.assertEqual(len(impl_calls), 2)
        self.assertIn("model_reasoning_effort=high", impl_calls[1][1])
        self.assertIn("改用 high 继续", impl_calls[1][2])

        # Verify HTTP /api/sessions/<id>/retry same-origin protection and 409 on non-failed session
        with self.server() as port:
            self.assertEqual(
                self.http(port, "POST", f"/api/sessions/{paused['session_id']}/retry", {}, origin="https://foreign.invalid")[0],
                403,
            )
            self.assertEqual(
                self.http(port, "POST", f"/api/sessions/{paused['session_id']}/retry", {})[0],
                409,
            )

    def test_26_agy_resume_retries_only_transient_failures_in_the_same_conversation(self):
        from workbench.adapters import (
            AdapterRegistry, AgyQuotaExceededError, AgyServiceUnavailableError, AgyTemporaryRateLimitError,
        )

        card = {"id": "neon", "provider": "agy_cli", "executable": "agy", "model_id": "neon"}
        quota = json.dumps({
            "status": "ERROR", "error": {
                "status": "RESOURCE_EXHAUSTED", "code": 429, "message": "Provider limit. Resets in 2h15m.",
            },
        })
        for response, error_type, detail in (
            ((1, "", "HTTP 503 Service Unavailable"), AgyServiceUnavailableError, "503"),
            ((1, "", "HTTP 429"), AgyTemporaryRateLimitError, "429"),
            ((0, "HTTP 503 Service Unavailable", ""), AgyServiceUnavailableError, "503"),
            ((0, "HTTP 429", ""), AgyTemporaryRateLimitError, "429"),
            ((0, quota, ""), AgyQuotaExceededError, "2h15m"),
            ((0, '{"error":"conversation expired', ""), ValueError, "Invalid AGY JSON output"),
            ((1, "", "HTTP 404 Model not found"), RuntimeError, "Model not found"),
            ((1, "", "Authentication token expired"), RuntimeError, "token expired"),
            ((1, "", "Invalid session token"), RuntimeError, "Invalid session token"),
        ):
            with self.subTest(response=response):
                calls = []

                def run(argv, **_options):
                    calls.append(argv)
                    return response

                with patch("workbench.adapters.time.sleep"), self.assertRaisesRegex(error_type, detail):
                    AdapterRegistry(process_runner=run).invoke(
                        card, "Continue", effort="high", timeout_s=60, sandbox_mode="read-only",
                        resume_conversation_id="old-conversation",
                    )
                retryable = error_type in (AgyServiceUnavailableError, AgyTemporaryRateLimitError)
                self.assertEqual(len(calls), 2 if retryable else 1)
                for argv in calls:
                    self.assertEqual(argv[argv.index("--resume") + 1], "old-conversation")

    def test_27_agy_stale_resume_falls_back_once_with_remaining_timeout(self):
        from workbench.adapters import AGY_TEXT_ONLY_NOTE, AdapterRegistry, AgyServiceUnavailableError

        card = {"id": "neon", "provider": "agy_cli", "executable": "agy", "model_id": "neon"}
        expired = json.dumps({"status": "ERROR", "error": {
            "code": "CONVERSATION_EXPIRED", "message": "Start a new chat.",
        }})
        success = json.dumps({"status": "SUCCESS", "response": "fresh response", "conversation_id": "new"})
        for stale_result, fresh_result, elapsed in (
            ((1, "", "conversation not found"), (0, success, ""), 5.5),
            ((0, expired, ""), (1, "", "HTTP 503 Service Unavailable"), 5.5),
            ((0, expired, ""), None, 60),
        ):
            with self.subTest(stale_result=stale_result, elapsed=elapsed):
                calls = []
                responses = iter((stale_result, fresh_result))
                now = 100.0

                def run(argv, *, timeout, **_options):
                    nonlocal now
                    calls.append((argv, timeout))
                    now += elapsed
                    return next(responses)

                adapter = AdapterRegistry(process_runner=run)
                options = {
                    "effort": "high", "timeout_s": 60, "sandbox_mode": "read-only",
                    "resume_conversation_id": "stale-conversation",
                }
                with patch("workbench.adapters.time.monotonic", side_effect=lambda: now):
                    if fresh_result is None:
                        with self.assertRaises(TimeoutExpired):
                            adapter.invoke(card, "Continue", **options)
                    elif fresh_result[0] == 0:
                        result = adapter.invoke(card, "Continue", **options)
                        self.assertEqual((result["output_text"], result["session_id"]), ("fresh response", "new"))
                    else:
                        with self.assertRaisesRegex(AgyServiceUnavailableError, "503"):
                            adapter.invoke(card, "Continue", **options)

                self.assertEqual(len(calls), 1 if fresh_result is None else 2)
                resume_argv, first_timeout = calls[0]
                self.assertEqual(resume_argv[resume_argv.index("--resume") + 1], "stale-conversation")
                self.assertEqual(first_timeout, 60)
                if fresh_result is not None:
                    fresh_argv, remaining_timeout = calls[1]
                    self.assertNotIn("--resume", fresh_argv)
                    self.assertEqual(remaining_timeout, 54.5)
                    self.assertEqual(fresh_argv[fresh_argv.index("--print-timeout") + 1], "54s")
                    self.assertEqual(resume_argv[-1], fresh_argv[-1])
                    self.assertTrue(fresh_argv[-1].endswith(AGY_TEXT_ONLY_NOTE))

    def test_28_v3_cli_prompt_compaction_preserves_json_approval_and_retry(self):
        from workbench.adapters import AGY_TEXT_ONLY_NOTE, AGY_TEXT_ONLY_RETRY_NOTE, AdapterRegistry

        instructions = "Respect the approval scope. Summarize the findings."
        approval_text = 'Approve the "read-only" scope 🔒.'
        retry_note = 'Retry with the original approval and verify C:\\examples.'
        for card_id, budget, repetitions in (("sol", 2000, 1000), ("neon", 2000, 1000), ("neon", 16000, 4000)):
            with self.subTest(card=card_id, budget=budget):
                system_prompt = instructions
                approval = approval_text
                if card_id == "sol":
                    system_prompt = f"    {instructions}"
                    approval = {"scope": approval_text, "paths": ["docs"]}
                flow = {
                    "format_version": 3, "name": "Compact CLI inputs",
                    "schedule": {"max_context_chars": budget},
                    "nodes": [
                        {"id": "in", "type": "user_input"},
                        {"id": "approval", "type": "human_gate", "config": {"prompt": "Approve the scope?"}},
                        {"id": "review", "type": "model", "config": {
                            "card_id": card_id, "role": "reviewer", "system_prompt": system_prompt,
                            "requires_gates": ["approval"],
                        }},
                        {"id": "out", "type": "final_output"},
                    ],
                    "edges": [
                        {"source": "in", "target": "approval"}, {"source": "approval", "target": "review"},
                        {"source": "review", "target": "out"},
                    ],
                }
                large_text = '😀"\\\n' * repetitions
                prior_input = {"label": "previous request", "details": {"entries": [{"text": large_text}]}}
                current_input = {"label": "current request", "details": {"entries": [{"text": large_text}]}}
                is_agy = card_id == "neon"
                if is_agy:
                    success = json.dumps({"status": "SUCCESS", "response": '{"result":"done"}'})
                else:
                    success = json.dumps({"type": "item.completed", "item": {
                        "type": "agent_message", "phase": "final", "text": '{"result":"done"}',
                    }})
                transient = (1, "", "simulated runner failure")
                replies = [(0, success, "")]
                if is_agy:
                    denied = json.dumps({"status": "SUCCESS", "response": "", "denied_actions": ["Bash"]})
                    replies.append((0, denied, ""))
                replies.extend((transient, (0, success, "")))
                responses = iter(replies)
                received = []

                def run(argv, *, input, **_options):
                    if is_agy:
                        self.assertIsNone(input)
                        prompt = argv[argv.index("--print") + 1]
                        windows_chars = len(list2cmdline(argv).encode("utf-16-le")) // 2
                        self.assertLess(windows_chars, 15000)
                    else:
                        self.assertEqual(argv[-1], "-")
                        prompt = input
                    received.append(prompt)
                    return next(responses)

                runtime = SessionRuntime(self.store, self.registry, adapter_registry=AdapterRegistry(process_runner=run))
                first = runtime.start_session(flow, prior_input, workdir=self.directory)
                session_id = first["session_id"]
                first_done = runtime.resume_session(session_id, checkpoint_id=first["checkpoint_id"], user_input=approval)
                self.assertEqual(first_done["status"], "completed")
                pending = runtime.resume_session(session_id, user_input=current_input)
                self.assertEqual(pending["status"], "awaiting_human")
                with self.assertRaisesRegex(RuntimeError, "simulated runner failure"):
                    runtime.resume_session(session_id, checkpoint_id=pending["checkpoint_id"], user_input=approval)
                done = runtime.retry_session(session_id, user_input=retry_note)
                self.assertEqual(done["status"], "completed")
                self.assertEqual(len(received), len(replies))

                notes = [AGY_TEXT_ONLY_NOTE] * len(received) if is_agy else [""] * len(received)
                if is_agy:
                    notes[2] += AGY_TEXT_ONLY_RETRY_NOTE
                for index, (prompt, note) in enumerate(zip(received, notes)):
                    self.assertLessEqual(len(prompt), budget)
                    self.assertTrue(prompt.startswith(system_prompt + "\n\n"))
                    model_input, json_end = json.JSONDecoder().raw_decode(prompt[len(system_prompt) + 2:])
                    self.assertEqual(prompt[len(system_prompt) + 2 + json_end:], note)
                    self.assertEqual(model_input["human_feedback"]["approval"], {
                        "decision": "approve", "user_input": approval,
                    })
                    expected_label = "previous request" if index == 0 else "current request"
                    self.assertEqual(model_input["input"]["label"], expected_label)
                    excerpt = model_input["input"]["details"]["entries"][0]["text"]
                    self.assertLess(len(excerpt), len(large_text))
                    self.assertTrue(excerpt.startswith(large_text[:8]))
                    self.assertTrue(excerpt.endswith(large_text[-8:]))
                    if index > 0:
                        self.assertEqual(model_input["history"][-1]["user_message"]["label"], "previous request")
                    if index == len(received) - 1:
                        self.assertEqual(model_input["retry_note"], retry_note)

                overflow = runtime.resume_session(session_id, user_input={"label": "too much required feedback"})
                with self.assertRaisesRegex(RuntimeError, "(?i)required instructions"):
                    runtime.resume_session(
                        session_id, checkpoint_id=overflow["checkpoint_id"], user_input="A" * budget,
                    )
                self.assertEqual(len(received), len(replies))

    def test_29_astra_audit_fixes_stderr_json_shared_retry_cap_and_converted_v2_budget(self):
        from workbench.adapters import (
            AGY_TEXT_ONLY_NOTE, AdapterRegistry, AgyDeniedActionsError,
        )
        from workbench.workflow_v3 import convert_v2_to_v3

        card = {"id": "neon", "provider": "agy_cli", "model_id": "gemini", "executable": "agy", "agy_mode": "plan"}
        opts = {"effort": "high", "timeout_s": 60, "sandbox_mode": "read-only", "resume_conversation_id": "conv-1"}

        # 1a. Truncated JSON in stderr must be treated as malformed JSON (1 launch, no rebuild)
        stderr_json_calls = []

        def stderr_trunc(argv, **_kwargs):
            stderr_json_calls.append(list(argv))
            return (1, "", '{"error":"conversation expired')

        with self.assertRaisesRegex(ValueError, "Invalid AGY JSON output"):
            AdapterRegistry(process_runner=stderr_trunc).invoke(card, "hi", **opts)
        self.assertEqual(len(stderr_json_calls), 1)
        self.assertIn("--resume", stderr_json_calls[0])

        # 1b. Non-conversation parameter error must NOT trigger rebuild (1 launch)
        param_err_calls = []

        def param_err(argv, **_kwargs):
            param_err_calls.append(list(argv))
            return (1, "", "Invalid session timeout value: 0")

        with self.assertRaisesRegex(RuntimeError, "Invalid session timeout value: 0"):
            AdapterRegistry(process_runner=param_err).invoke(card, "hi", **opts)
        self.assertEqual(len(param_err_calls), 1)

        # 1c. Explicit "Conversation does not exist." triggers exactly 1 rebuild without --resume
        missing_conv_calls = []

        def missing_conv(argv, **_kwargs):
            missing_conv_calls.append(list(argv))
            if len(missing_conv_calls) == 1:
                return (1, "", "Conversation does not exist.")
            return (0, json.dumps({"status": "SUCCESS", "response": "rebuilt ok", "conversation_id": "conv-2"}), "")

        res = AdapterRegistry(process_runner=missing_conv).invoke(card, "hi", **opts)
        self.assertEqual(res["output_text"], "rebuilt ok")
        self.assertEqual(len(missing_conv_calls), 2)
        self.assertIn("--resume", missing_conv_calls[0])
        self.assertNotIn("--resume", missing_conv_calls[1])

        # 2. Shared 2-launch cap: conversation rebuild + denied actions must NOT launch a 3rd time
        cap_calls = []

        def rebuild_then_denied(argv, **_kwargs):
            cap_calls.append(list(argv))
            if len(cap_calls) == 1:
                return (1, "", "Conversation does not exist.")
            return (0, json.dumps({"status": "SUCCESS", "response": "", "denied_actions": ["Bash"]}), "")

        with self.assertRaises(AgyDeniedActionsError):
            AdapterRegistry(process_runner=rebuild_then_denied).invoke(card, "hi", **opts)
        self.assertEqual(len(cap_calls), 2)

        # Reverse order: denied actions on attempt 1 + stale conversation on attempt 2 -> still max 2 launches
        rev_calls = []

        def denied_then_stale(argv, **_kwargs):
            rev_calls.append(list(argv))
            if len(rev_calls) == 1:
                return (0, json.dumps({"status": "SUCCESS", "response": "", "denied_actions": ["Bash"]}), "")
            return (1, "", "Conversation does not exist.")

        with self.assertRaises(Exception):
            AdapterRegistry(process_runner=denied_then_stale).invoke(card, "hi", **opts)
        self.assertEqual(len(rev_calls), 2)

        # 3. Converted V2->V3 workflow preserves retry_note, respects budget, and rejects oversized required prompt with 0 launches
        base_v2 = self.store.get_template("direct_sol")["workflow"]
        for card_id in ("sol", "neon"):
            with self.subTest(converted_card=card_id):
                converted = convert_v2_to_v3(base_v2, name=f"Converted {card_id}")
                converted["schedule"] = {**converted.get("schedule", {}), "max_context_chars": 2000}
                model_node = next(n for n in converted["nodes"] if n["type"] == "model")
                model_node["config"]["card_id"] = card_id
                model_node["config"]["system_prompt"] = "Keep concise."
                seen_prompts = []

                def conv_runner(argv, *, input=None, **_kwargs):
                    prompt = argv[argv.index("--print") + 1] if card_id == "neon" else input
                    seen_prompts.append(prompt)
                    if len(seen_prompts) == 1:
                        return (1, "", "transient failure")
                    if card_id == "neon":
                        return (0, json.dumps({"status": "SUCCESS", "response": "ok"}), "")
                    return (0, json.dumps({"type": "item.completed", "item": {"type": "agent_message", "phase": "final", "text": "ok"}}), "")

                rt = SessionRuntime(self.store, self.registry, adapter_registry=AdapterRegistry(process_runner=conv_runner))
                with self.assertRaises(RuntimeError):
                    rt.start_session(converted, "X" * 3500, workdir=self.directory)
                sid = self.store.list_v3_sessions()[0]["session_id"]
                done = rt.retry_session(sid, user_input="RETRY_MARKER_42")
                self.assertEqual(done["status"], "completed")
                self.assertEqual(len(seen_prompts), 2)
                self.assertIn("RETRY_MARKER_42", seen_prompts[1])
                self.assertLessEqual(len(seen_prompts[1]), 2000)

                # Oversized required system_prompt -> fails before launching CLI (0 new calls)
                huge = json.loads(json.dumps(converted))
                huge_node = next(n for n in huge["nodes"] if n["type"] == "model")
                huge_node["config"]["system_prompt"] = "S" * 3400
                before_count = len(seen_prompts)
                with self.assertRaisesRegex(RuntimeError, "(?i)required instructions"):
                    rt.start_session(huge, "short", workdir=self.directory)
                self.assertEqual(len(seen_prompts), before_count)
