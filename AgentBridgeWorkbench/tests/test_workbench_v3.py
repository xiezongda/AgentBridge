"""Offline integration and compatibility tests for Workbench V3."""

from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, redirect_stdout, redirect_stderr
from copy import deepcopy
from hashlib import sha256
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
from queue import Queue
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from mcp_server import GlobalMCPServer
from run_flow import run_cli
from scripts import paper_revision_tx
from scripts.register_paper_flow import TEMPLATE_PATH
from workbench.adapters import AdapterRegistry
from workbench.models import DEFAULT_TEMPLATES, normalize_workflow
from workbench.registry_sync import SharedRegistryBridge
from workbench.server import create_server
from workbench.session_runtime import SessionRuntime
from workbench.storage import WorkbenchStore
from workbench.workflow_v3 import CAPABILITY_PRESETS, compile_intent_to_v3, convert_v2_to_v3, validate_workflow_v3


ROOT = Path(__file__).resolve().parents[1]
TEXT_SECRET = 'fixture-"\\雪\n-end'
NUMBER_SECRET = "731942507"
ESCAPED_SECRET = json.dumps(TEXT_SECRET, ensure_ascii=True)[1:-1]


def intent():
    return {
        "name": "Review and apply",
        "goal": "Preview a sample change and apply it after human approval.",
        "steps": [
            {"id": "plan", "kind": "model", "label": "Plan", "role": "planner"},
            {"id": "approval", "kind": "human_gate", "label": "Approve", "prompt": "Apply?"},
            {"id": "review", "kind": "model", "label": "Review", "role": "reviewer"},
            {"id": "write", "kind": "tool", "label": "Apply", "tool_name": "apply_fixture",
             "capability_preset": "workspace_edit", "requires_gates": ["approval"]},
        ],
    }


@contextmanager
def listening(server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def http_json(base, path, method="GET", payload=None):
    body = json.dumps(payload).encode() if payload is not None else None
    request = Request(base + path, method=method, data=body, headers={"Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=10) as response:
            return response.status, json.load(response)
    except HTTPError as response:
        with response:
            return response.code, json.load(response)


def fake_codex(argv, **kwargs):
    event = {"type": "item.completed", "item": {"type": "agent_message", "text": "legacy response"}}
    return 0, json.dumps(event), ""


CROSS_PROCESS_SCRIPT = r"""
import json
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from workbench.registry_sync import SharedRegistryBridge
from workbench.session_runtime import SessionRuntime
from workbench.storage import WorkbenchStore

root = Path(sys.argv[2])
call = json.loads(sys.argv[3])
store = WorkbenchStore(root / "workbench.sqlite3")

def record(event):
    target = root / f"{call['case']}.jsonl"
    with target.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(event) + "\n")

def model(node, resolved, prompt, context):
    record(["model", node["id"], resolved["card_id"], resolved["effort"]])
    return {"output_text": node["id"]}

def tool(node, name, payload, capabilities):
    record(["tool", name])
    return {"applied": True}

runtime = SessionRuntime(store, SharedRegistryBridge(root / "registry.json"),
                         model_runner=model, tool_runner=tool)
try:
    if call["action"] == "start":
        value = runtime.start_session("fixture", "Preview candidate")
    else:
        value = runtime.resume_session(
            call["session_id"], decision=call["decision"], checkpoint_id=call["checkpoint_id"],
            model_overrides=call.get("model_overrides"),
        )
except ValueError as exc:
    value = {"error": str(exc)}
finally:
    store.close()
print(json.dumps(value))
"""


class WorkbenchV3Tests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.db_path = self.directory / "workbench.sqlite3"
        self.registry_path = self.directory / "registry.json"
        self.registry = SharedRegistryBridge(self.registry_path)
        self.registry.load_or_seed()
        for card_id, secret in (("text_fixture", TEXT_SECRET), ("numeric_fixture", NUMBER_SECRET)):
            self.registry.upsert_card({
                "id": card_id, "name": card_id, "provider": "openai_compat", "model_id": card_id,
                "api_key": secret, "base_url": "http://127.0.0.1:9/v1", "default_effort": "high",
            })

    def store(self):
        store = WorkbenchStore(self.db_path)
        self.addCleanup(store.close)
        return store

    def subprocess(self, *arguments, input_text=None):
        environment = {k: v for k, v in os.environ.items() if k.upper() != "PYTHONPATH"}
        environment["PYTHONSAFEPATH"] = "1"
        return subprocess.run(
            [sys.executable, "-I", "-B", *map(str, arguments)], cwd=self.directory,
            env=environment, input=input_text, capture_output=True, text=True, encoding="utf-8",
            timeout=25,
        )

    def clean(self, value):
        serialized = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        for secret in (TEXT_SECRET, ESCAPED_SECRET, json.dumps(TEXT_SECRET, ensure_ascii=False)[1:-1],
                       NUMBER_SECRET):
            self.assertNotIn(secret, serialized)

    def test_legacy_template_catalog_and_v3_discovery(self):
        def process(argv, **kwargs):
            if argv[1] == "exec":
                return fake_codex(argv, **kwargs)
            return 0, json.dumps({"result": "legacy response"}), ""

        store = self.store()
        legacy_v1 = store.get_template("direct_sol")["workflow"]
        store.create_template({
            "id": "legacy_v1", "name": "Legacy V1", "workflow": {**legacy_v1, "format_version": 1},
        })
        adapter = AdapterRegistry(process_runner=process)
        expected_legacy = {"blank", "direct_sol", "draft_review", "parallel_synth", "legacy_v1"}
        with listening(create_server(port=0, store=store, registry=self.registry,
                                     adapter_registry=adapter)) as base:
            status, compiled = http_json(base, "/api/v3/compile-intent", "POST", {
                "intent": intent(), "save_as_template": True,
            })
            self.assertEqual(status, 200)
            compiled_id = compiled["template_id"]
            expected_v3 = {"zotero_v3_gated", "zotero_obsidian_live", "research_project_flow",
                           "research_project_dual_audit_flow",
                           "engineering_build_flow", "engineering_build_astra_first_flow",
                           "paper_style_profile_flow", "neon_understand_dispatch_flow", compiled_id}
            status, legacy = http_json(base, "/api/templates")
            self.assertEqual(status, 200)
            self.assertEqual(legacy["templates"], store.list_templates())
            self.assertEqual({item["id"] for item in legacy["templates"]}, expected_legacy)

            for template in legacy["templates"]:
                template_id = template["id"]
                with self.subTest(template=template_id):
                    status, conversation = http_json(base, "/api/conversations", "POST", {
                        "title": f"Test {template_id}", "template_id": template_id,
                    })
                    self.assertEqual(status, 201)
                    workflow = conversation["workflow"]
                    status, editable = http_json(base, "/api/workflows/validate", "POST", {
                        "workflow": workflow, "require_executable": False,
                    })
                    self.assertEqual(status, 200)
                    self.assertTrue(editable["valid"], editable["errors"])
                    status, executable = http_json(base, "/api/workflows/validate", "POST", {
                        "workflow": workflow, "require_executable": True,
                    })
                    self.assertEqual(status, 200)
                    if template_id == "blank":
                        self.assertFalse(executable["valid"])
                        self.assertEqual(executable["errors"], ["Workflow has no path from user_input to final_output"])
                        continue
                    self.assertTrue(executable["valid"], executable["errors"])
                    status, turn = http_json(base, f"/api/conversations/{conversation['id']}/messages",
                                             "POST", {"message": "Run the discovered legacy template"})
                    self.assertEqual(status, 200)
                    self.assertEqual(turn["status"], "completed")
                    self.assertEqual(turn["final_response"], "legacy response")
                    self.assertGreater(turn["total_model_calls"], 0)

            for template_id in expected_v3:
                with self.subTest(rejected_template=template_id):
                    status, rejected = http_json(base, "/api/conversations", "POST", {
                        "template_id": template_id,
                    })
                    self.assertEqual(status, 400)
                    self.assertIn("/api/sessions", rejected["error"])
            status, rejected = http_json(base, "/api/conversations", "POST", {
                "workflow": compiled["workflow"],
            })
            self.assertEqual(status, 400)
            self.assertIn("/api/sessions", rejected["error"])
            self.assertEqual(len(store.list_conversations()), len(expected_legacy))

            flow_versions = {
                "blank": 2, "direct_sol": 2, "draft_review": 2, "parallel_synth": 2, "legacy_v1": 1,
                **{template_id: 3 for template_id in expected_v3},
            }
            status, reopened = http_json(base, f"/api/templates/{compiled_id}")
            self.assertEqual(status, 200)
            self.assertEqual(reopened["workflow"], compiled["workflow"])
            for route, key in (("/api/templates?include_v3=1", "templates"), ("/api/v3/flows", "flows")):
                status, catalog = http_json(base, route)
                self.assertEqual(status, 200)
                self.assertEqual({item["id"]: item["format_version"] for item in catalog[key]}, flow_versions)
            runtime = SessionRuntime(store, self.registry, model_runner=lambda *_: {"draft": "ready"})
            self.assertEqual({item["id"]: item["format_version"] for item in runtime.list_flows()}, flow_versions)
            by_name = runtime.start_session(reopened["name"], "Find the saved V3 template by name")
            self.assertEqual((by_name["flow_id"], by_name["status"]), (compiled_id, "awaiting_human"))

        cli = self.subprocess(ROOT / "run_flow.py", "--db", self.db_path, "--registry", self.registry_path,
                              "--list-templates")
        self.assertEqual(cli.returncode, 0, cli.stderr)
        self.assertEqual({item["id"] for item in json.loads(cli.stdout)}, expected_legacy)
        messages = (
            {"id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/call", "params": {"name": "list_flows", "arguments": {}}},
        )
        mcp = self.subprocess(ROOT / "mcp_server.py", "--db", self.db_path, "--registry", self.registry_path,
                              input_text="".join(json.dumps({"jsonrpc": "2.0", **msg}) + "\n" for msg in messages))
        self.assertEqual(mcp.returncode, 0, mcp.stderr)
        _, reply = [json.loads(line) for line in mcp.stdout.splitlines()]
        flows = json.loads(reply["result"]["content"][0]["text"])["flows"]
        self.assertEqual({item["id"]: item["format_version"] for item in flows}, flow_versions)

    def test_registry_round_trip_partial_updates_and_explicit_profiles(self):
        keys = {"schema_version", "cards", "bindings", "profiles", "active_profile", "project_overrides"}
        raw = json.loads(self.registry_path.read_text(encoding="utf-8"))
        self.assertEqual(set(raw), keys)
        self.assertEqual(raw["schema_version"], 1)
        self.registry.save_profile("fixture_profile", {"reviewer": {"card_id": "astra", "effort": "ultra"}})
        self.registry.bind_role("reviewer", "sol", effort="medium")
        self.assertEqual(self.registry.resolve_role("reviewer")["card_id"], "sol")
        self.assertEqual(self.registry.resolve_role("reviewer", profile="fixture_profile")["card_id"], "astra")
        self.registry.activate_profile("fixture_profile")
        self.registry.bind_role("reviewer", "sol", effort="low", project_id="fixture_project")
        self.assertEqual(self.registry.resolve_role("reviewer", project_id="fixture_project")["effort"], "low")
        for data in ({}, {"api_key": None}, {"api_key": ""}, {"api_key": "[redacted]"}):
            self.registry.upsert_card({"id": "text_fixture", "name": "Updated", **data})
            raw = json.loads(self.registry_path.read_text(encoding="utf-8"))
            self.assertEqual(next(c for c in raw["cards"] if c["id"] == "text_fixture")["api_key"], TEXT_SECRET)
        store = self.store()
        store.create_model_card({
            "id": "local_fixture", "name": "SQLite fixture", "model_id": "local-fixture", "provider": "codex_cli",
            "executable": "codex-fixture", "effort": "medium",
        })
        self.registry.sync_with_workbench_store(store)
        cards = {card["id"]: card for card in self.registry.snapshot()["cards"]}
        self.assertEqual(cards["local_fixture"]["executable"], "codex-fixture")
        self.assertEqual(cards["local_fixture"]["default_effort"], "medium")
        self.assertIsNotNone(store.get_model_card("text_fixture"))
        self.assertTrue(cards["text_fixture"]["has_api_key"])
        self.assertNotIn("api_key", cards["text_fixture"])
        replacement = self.registry_path.read_bytes()
        with patch("workbench.registry_sync.os.replace", side_effect=OSError("fixture")):
            with self.assertRaises(OSError):
                self.registry.bind_role("reviewer", "neon")
        self.assertEqual(self.registry_path.read_bytes(), replacement)
        self.clean(self.registry.redact_secrets({
            "raw": TEXT_SECRET, "escaped": ESCAPED_SECRET, "number": int(NUMBER_SECRET),
            "nested_json": f'{{"numeric": {NUMBER_SECRET}.0}}',
        }))

    def test_validation_and_explicit_conversion(self):
        self.assertEqual(set(CAPABILITY_PRESETS), {"read_only", "workspace_edit", "local_tool_access"})
        flow = compile_intent_to_v3(intent())
        self.assertEqual(flow["format_version"], 3)
        self.assertEqual(validate_workflow_v3(flow)["format_version"], 3)

        def config(workflow, node_id):
            return next(node["config"] for node in workflow["nodes"] if node["id"] == node_id)

        for widen in ({"sandbox_mode": "workspace-write"}, {"agy_mode": "auto"},
                      {"enable_plugins_and_skills": True}, {"codex_trust": True},
                      {"extra_cli_config": ["approval_policy=never"]}):
            invalid = deepcopy(flow)
            config(invalid, "plan")["expert_overrides"] = widen
            with self.subTest(widen=widen), self.assertRaises(ValueError):
                validate_workflow_v3(invalid)
        invalid = deepcopy(flow)
        config(invalid, "write")["requires_gates"] = ["plan"]
        with self.assertRaises(ValueError):
            validate_workflow_v3(invalid)
        invalid = deepcopy(flow)
        invalid["edges"].append({"source": "write", "target": "plan"})
        with self.assertRaises(ValueError):
            validate_workflow_v3(invalid)
        original = self.store().get_template("draft_review")["workflow"]
        pristine = deepcopy(original)
        converted = convert_v2_to_v3(original, name="Converted")
        self.assertEqual(original, pristine)
        self.assertEqual(converted["name"], "Converted")
        self.assertEqual(len(original["edges"]), len(converted["edges"]))

    def test_sqlite_upgrade_and_legacy_executor_and_cli(self):
        templates = DEFAULT_TEMPLATES.values() if isinstance(DEFAULT_TEMPLATES, dict) else DEFAULT_TEMPLATES
        workflow = next(item["workflow"] for item in templates if item["id"] == "direct_sol")
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("""CREATE TABLE conversations (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, workflow TEXT NOT NULL,
                workflow_version INTEGER NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            )""")
            conn.execute("INSERT INTO conversations VALUES (?, ?, ?, 7, 'old', 'old')",
                         ("previous", "Previous", json.dumps(normalize_workflow(workflow))))
        store = self.store()
        self.assertEqual(store.get_conversation("previous")["workflow_version"], 7)
        adapter = AdapterRegistry(process_runner=fake_codex)
        runtime = SessionRuntime(store, self.registry, adapter_registry=adapter)
        result = runtime.start_session("direct_sol", "Legacy v2")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["format_version"], 2)
        self.assertIn("legacy response", json.dumps(result))
        bundle = store.export_workflow({"conversation_id": "previous"})
        self.assertEqual(bundle["format_version"], 2)
        self.assertEqual(store.import_workflow({"bundle": bundle})["unmapped_nodes"], [])
        bundle_path = self.directory / "bundle.json"
        bundle_path.write_text(json.dumps(bundle), encoding="utf-8")
        prompt = self.directory / "prompt.txt"
        prompt.write_text("CLI V2", encoding="utf-8")
        cli = ["--db", str(self.db_path), "--registry", str(self.registry_path)]
        variants = [
            ["--list-templates"], ["--list-models"], ["--template", "direct_sol", "--prompt", "Test"],
            ["--bundle", str(bundle_path), "--map", "sol=sol", "--workdir", str(self.directory),
             "--prompt-file", str(prompt), "--save-title", "Saved legacy", "--json"],
            ["--conversation-id", "previous", "--prompt", "Follow up", "--json"],
        ]
        for variant in variants:
            output, errors = io.StringIO(), io.StringIO()
            with self.subTest(variant=variant), redirect_stdout(output), redirect_stderr(errors):
                self.assertEqual(run_cli(cli + variant, adapter_registry=adapter), 0, errors.getvalue())
                self.assertTrue(output.getvalue())
        self.assertEqual(store.get_conversation("previous")["workflow_version"], 7)
        self.assertEqual(len(store.list_turns("previous")), 1)

    def test_convert_custom_card_id_and_compile_safe_cli_arguments(self):
        store = self.store()
        store.create_model_card({
            "id": "9-custom-model", "name": "Custom", "provider": "codex_cli",
            "model_id": "custom-fixture", "executable": "codex-fixture", "effort": "medium",
        })
        self.registry.sync_with_workbench_store(store)
        legacy = store.get_template("direct_sol")["workflow"]
        node = next(node for node in legacy["nodes"] if node["type"] == "model")
        node["config"]["model_card_id"] = "9-custom-model"
        converted = convert_v2_to_v3(legacy)
        calls = []

        def process(argv, **kwargs):
            calls.append(argv)
            return fake_codex(argv, **kwargs)

        runtime = SessionRuntime(store, self.registry, adapter_registry=AdapterRegistry(process_runner=process))
        executed = runtime.start_session(converted, "Run the converted graph")
        self.assertEqual(executed["status"], "completed")
        self.assertEqual(executed["output"], "legacy response")
        self.assertEqual(executed["active_bindings"][node["id"]]["card_id"], "9-custom-model")
        self.assertEqual(len(calls), 1)
        argv = calls[0]
        self.assertEqual(argv[argv.index("-s") + 1], "read-only")
        self.assertEqual(argv[argv.index("-m") + 1], "custom-fixture")
        self.assertIn("model_reasoning_effort=medium", argv)
        self.assertNotIn("--trust", argv)

    def test_gate_is_single_use_across_processes_and_applies_live_override(self):
        store = self.store()
        store.create_template({"id": "fixture", "name": "Fixture", "workflow": compile_intent_to_v3(intent())})
        self.registry.bind_role("planner", "neon", effort="high")
        self.registry.bind_role("reviewer", "sol", effort="medium")

        def invoke(case, action, **fields):
            call = {"case": case, "action": action, **fields}
            execution = self.subprocess("-c", CROSS_PROCESS_SCRIPT, ROOT, self.directory, json.dumps(call))
            self.assertEqual(execution.returncode, 0, execution.stderr)
            return json.loads(execution.stdout)

        for decision, status in (("reject", "rejected"), ("revise", "revision_requested"),
                                 ("approve", "completed")):
            with self.subTest(decision=decision):
                state = invoke(decision, "start")
                self.assertEqual(state["status"], "awaiting_human")
                selector = {"session_id": state["session_id"], "checkpoint_id": state["checkpoint_id"]}
                self.assertIn("error", invoke(decision, "resume", **(selector | {
                    "decision": "approve", "checkpoint_id": "stale-fixture-checkpoint",
                })))
                path = self.directory / f"{decision}.jsonl"
                self.assertEqual([json.loads(line) for line in path.read_text().splitlines()],
                                 [["model", "plan", "neon", "high"]])
                resumed = invoke(decision, "resume", **selector, decision=decision,
                                 model_overrides={"reviewer": {"card_id": "astra", "effort": "ultra"}})
                self.assertEqual(resumed["status"], status)
                self.assertIn("error", invoke(decision, "resume", **selector, decision="approve"))
                expected = [["model", "plan", "neon", "high"]]
                if decision == "approve":
                    expected.extend([["model", "review", "astra", "ultra"], ["tool", "apply_fixture"]])
                    self.assertEqual(resumed["active_bindings"]["review"]["effort"], "ultra")
                self.assertEqual([json.loads(line) for line in path.read_text().splitlines()], expected)

        racing = invoke("racing", "start")
        with ThreadPoolExecutor(max_workers=2) as workers:
            attempts = [workers.submit(invoke, "racing", "resume", session_id=racing["session_id"],
                                       checkpoint_id=racing["checkpoint_id"], decision="approve")
                        for _ in range(2)]
        results = [attempt.result() for attempt in attempts]
        self.assertEqual(sum(result.get("status") == "completed" for result in results), 1)
        self.assertEqual(sum("error" in result for result in results), 1)
        events = [json.loads(line) for line in (self.directory / "racing.jsonl").read_text().splitlines()]
        self.assertEqual(events.count(["tool", "apply_fixture"]), 1)

    def test_router_branch_without_gate_approval_never_invokes_write(self):
        nodes = [
            ("input", "user_input", {}),
            ("route", "router", {"field": "approved_path", "field_type": "boolean",
                                 "routes": {"true": "gate", "false": "preview"}}),
            ("gate", "human_gate", {"prompt": "Apply the write?"}),
            ("preview", "context", {"text": "preview only"}),
            ("write", "tool", {"tool_name": "write_fixture", "capability_preset": "workspace_edit",
                               "requires_gates": ["gate"]}),
            ("output", "final_output", {}),
        ]
        edges = [("input", "route"), ("route", "gate"), ("route", "preview"),
                 ("gate", "write"), ("preview", "write"), ("preview", "output"), ("write", "output")]
        workflow = validate_workflow_v3({
            "format_version": 3, "nodes": [{"id": node, "type": kind, "config": config}
                                           for node, kind, config in nodes],
            "edges": [{"source": source, "target": target} for source, target in edges],
        })
        calls = []

        def tool(node, name, payload, capabilities):
            calls.append(name)
            return {"receipt": "applied"}

        runtime = SessionRuntime(self.store(), self.registry, tool_runner=tool)
        preview = runtime.start_session(workflow, '{"approved_path": false}')
        self.assertEqual(preview["status"], "completed")
        self.assertEqual(preview["output"], "preview only")
        self.assertEqual(calls, [])
        pending = runtime.start_session(workflow, '{"approved_path": true}')
        self.assertEqual(pending["gate_id"], "gate")
        approved = runtime.resume_session(pending["session_id"], checkpoint_id=pending["checkpoint_id"])
        self.assertEqual(approved["output"], {"receipt": "applied"})
        self.assertEqual(calls, ["write_fixture"])

    def test_http_resume_rejects_top_level_drafts_before_paper_write(self):
        template = json.loads(TEMPLATE_PATH.read_text(encoding="utf-8"))
        source = self.directory / "source.md"
        part = self.directory / "parts" / "intro.md"
        part.parent.mkdir()
        baseline, displayed, new_draft = "Original section.\n", "Displayed section.\n", "New author draft.\n"
        source.write_bytes(baseline.encode())
        part.write_bytes(baseline.encode())
        proposal = {
            "status": "ready", "operation_type": "direct_apply", "section_id": "intro", "sequence": 1,
            "mode": "section_merge", "final_text": displayed, "evidence": {},
            "source": {"path": source.name, "sha256": sha256(source.read_bytes()).hexdigest()},
            "baselines": {"paper_manifest.md": None, "revisions/changelog.md": None,
                          "parts/intro.md": {"sha256": sha256(part.read_bytes()).hexdigest(), "text": baseline}},
        }
        calls = []

        def respond(node, _resolved, _prompt, context):
            node_id = node["id"]
            calls.append(node_id)
            if node_id == "sol_intake":
                value = {"mode": "direct_apply", "section_id": "intro"}
            elif node_id == "sol_prepare_direct":
                value = proposal
            else:
                self.assertEqual(node_id, "sol_apply_write")
                approval = context["write_approval"]
                args = (Path(approval["path"]).parent, approval["op_id"])
                value = {**paper_revision_tx.apply(*args), "verification": paper_revision_tx.verify(*args)}
            return json.dumps(value)

        def start(base):
            status, pending = http_json(base, "/api/sessions", "POST", {
                "flow_ref": template, "workdir": str(self.directory), "user_input": {
                    "mode": "direct_apply", "section_id": "intro", "author_draft_verbatim": displayed,
                },
            })
            self.assertEqual((status, pending["status"]), (201, "awaiting_human"))
            self.assertEqual(pending["preview"]["final_text"], displayed)
            return "/api/sessions/" + pending["session_id"], pending["checkpoint_id"]

        with listening(create_server(self.db_path, port=0, registry=self.registry, model_runner=respond)) as base:
            endpoint, checkpoint = start(base)
            for field, value in {"author_draft_verbatim": new_draft, "author_draft_path": "new.md",
                                 "final_text": new_draft, "decisions": [], "user_input_typo": new_draft}.items():
                with self.subTest(field=field):
                    status, response = http_json(base, endpoint + "/resume", "POST", {
                        "decision": "approve", "checkpoint_id": checkpoint, field: value,
                    })
                    self.assertEqual(status, 400)
                    for term in (field, 'decision="revise"', "user_input"):
                        self.assertIn(term, response["error"])
            pending = http_json(base, endpoint)[1]
            self.assertEqual((pending["checkpoint_id"], pending["preview"]["final_text"]), (checkpoint, displayed))
            self.assertNotIn("sol_apply_write", calls)
            self.assertFalse((self.directory / ".agentbridge-approvals").exists())
            self.assertEqual(part.read_bytes(), baseline.encode())

            status, revised = http_json(base, endpoint + "/resume", "POST", {
                "decision": "revise", "checkpoint_id": checkpoint, "user_input": {
                    "mode": "author_polish", "author_draft_verbatim": new_draft,
                },
            })
            self.assertEqual((status, revised["status"]), (200, "revision_requested"))
            self.assertNotIn("sol_apply_write", calls)
            self.assertEqual(part.read_bytes(), baseline.encode())

            endpoint, checkpoint = start(base)
            status, approved = http_json(base, endpoint + "/resume", "POST", {
                "decision": "approve", "checkpoint_id": checkpoint, "user_input": "", "model_overrides": {},
            })
            self.assertEqual((status, approved["status"]), (200, "completed"))
            self.assertEqual(calls.count("sol_apply_write"), 1)
            self.assertEqual(part.read_bytes(), displayed.encode())

    def test_http_real_adapter_echo_redacted_in_response_and_sqlite(self):
        requests = []

        class FakeProvider(BaseHTTPRequestHandler):
            def do_POST(self):
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, self.headers.get("Authorization"), data["model"]))
                body = json.dumps({
                    "choices": [{"message": {"content": json.dumps({
                        "raw": TEXT_SECRET, "escaped": ESCAPED_SECRET, "numeric": int(NUMBER_SECRET),
                    })}}],
                }).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        with listening(ThreadingHTTPServer(("127.0.0.1", 0), FakeProvider)) as provider:
            self.registry.upsert_card({"id": "text_fixture", "base_url": provider + "/v1",
                                       "api_key": "authorization-for-local-test"})
            # Keep the original text credential registered on another card.
            self.registry.upsert_card({
                "id": "mask_fixture", "name": "Redaction fixture", "provider": "openai_compat",
                "model_id": "unused", "base_url": provider + "/v1", "api_key": TEXT_SECRET,
            })
            self.registry.bind_role("planner", "text_fixture")
            with listening(create_server(self.db_path, port=0, registry=self.registry)) as base:
                status, compiled = http_json(base, "/api/v3/compile-intent", "POST", {
                    "intent": intent(), "save_as_template": True,
                })
                self.assertEqual(status, 200)
                status, reopened = http_json(base, "/api/templates/" + compiled["template_id"])
                self.assertEqual(status, 200)
                self.assertEqual(reopened["workflow"], compiled["workflow"])
                status, result = http_json(base, "/api/sessions", "POST", {
                    "flow_id": compiled["template_id"], "user_input": f"{ESCAPED_SECRET} {NUMBER_SECRET}",
                })
                self.assertEqual(status, 201)
                self.assertEqual(result["status"], "awaiting_human")
                self.clean(result)
                self.assertEqual(set(result["preview"]), {"raw", "escaped", "numeric"})
                endpoint = "/api/sessions/" + result["session_id"]
                self.clean(http_json(base, endpoint)[1])
                self.assertEqual(http_json(base, endpoint + "/resume", "POST", {
                    "checkpoint_id": "stale", "decision": "approve",
                })[0], 409)
                legacy = self.store().get_template("direct_sol")["workflow"]
                self.assertEqual(http_json(base, "/api/v3/convert-v2", "POST", {"workflow": legacy})[0], 200)
        self.assertEqual(requests, [("/v1/chat/completions", "Bearer authorization-for-local-test", "text_fixture")])
        with closing(sqlite3.connect(self.db_path)) as conn:
            self.clean(conn.execute("SELECT * FROM v3_sessions").fetchall())

    def test_transport_errors_and_cross_origin_writes(self):
        with listening(create_server(self.db_path, port=0, registry=self.registry)) as base:
            connection = HTTPConnection(base.removeprefix("http://"), timeout=10)
            try:
                connection.request(f"METHOD{NUMBER_SECRET}", "/api/registry")
                with connection.getresponse() as response:
                    self.assertEqual(response.status, 501)
                    self.clean(response.reason + response.read().decode())
            finally:
                connection.close()
            connection = HTTPConnection(base.removeprefix("http://"), timeout=10)
            try:
                connection.request(
                    "PUT", "/api/registry/binding",
                    body=json.dumps({"role": "reviewer", "card_id": "neon"}),
                    headers={"Content-Type": "application/json", "Origin": "http://different-origin.invalid"},
                )
                with connection.getresponse() as response:
                    self.assertEqual(response.status, 403)
            finally:
                connection.close()
            self.assertNotEqual(self.registry.resolve_role("reviewer")["card_id"], "neon")
        for script in ("run_flow.py", "mcp_server.py"):
            rejected = self.subprocess(ROOT / script, "--registry", self.registry_path, f"--{NUMBER_SECRET}")
            self.assertEqual(rejected.returncode, 2)
            self.clean(rejected.stderr)

    def test_isolated_cli_stdio_mcp_and_secret_echoes(self):
        cli = (ROOT / "run_flow.py", "--db", self.db_path, "--registry", self.registry_path)
        registration = self.subprocess(*cli, "--mcp-config")
        self.assertEqual(registration.returncode, 0, registration.stderr)
        self.assertIn("mcpServers", json.loads(registration.stdout))
        first = self.subprocess(*cli, "--v3-start", "zotero_v3_gated", "--prompt", ESCAPED_SECRET,
                                "--model-override", "planner=sol:medium", "--json")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.clean(first.stdout)
        paused = json.loads(first.stdout)
        self.assertEqual(paused["active_bindings"]["plan_topics"]["card_id"], "sol")
        self.assertEqual(paused["status"], "awaiting_human")
        second = self.subprocess(*cli, "--v3-resume", paused["session_id"], "--checkpoint-id",
                                 paused["checkpoint_id"], "--decision", "approve",
                                 "--model-override", "evidence_review=astra:ultra")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(json.loads(second.stdout)["active_bindings"]["evidence_review"]["effort"], "ultra")
        self.registry.save_profile("test_mcp", {"reviewer": {"card_id": "sol", "effort": "medium"}})

        def rpc(request_id, method, params=None):
            return {"id": request_id, "jsonrpc": "2.0", "method": method, "params": params or {}}

        def call(request_id, tool_name, **arguments):
            return rpc(request_id, "tools/call", {"name": tool_name, "arguments": arguments})

        mcp = (ROOT / "mcp_server.py", "--db", self.db_path, "--registry", self.registry_path)
        second_gate = json.loads(second.stdout)["checkpoint_id"]
        requests = [
            rpc(1, "initialize", {"protocolVersion": "2024-11-05"}),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            rpc(2, "tools/list"), call(3, "list_models"), call(4, "activate_model_profile", name="test_mcp"),
            call(5, "switch_model_binding", role="reviewer", card_id="astra", effort="ultra"),
            call(6, "compile_intent_flow", template_id="mcp_flow", save_as_template=True, intent=intent()),
            call(7, "list_flows"), call(8, "run_flow", flow_id="zotero_v3_gated", input="MCP fixture"),
            call(9, "resume_flow", session_id=paused["session_id"], checkpoint_id=second_gate, decision="reject"),
            call(10, "get_session", session_id=paused["session_id"]),
            call(11, "get_session", session_id=f"{ESCAPED_SECRET} {NUMBER_SECRET}"),
            rpc(int(NUMBER_SECRET), "unsupported"),
        ]
        reply = self.subprocess(*mcp, input_text="".join(json.dumps(req) + "\n" for req in requests))
        self.assertEqual(reply.returncode, 0, reply.stderr)
        self.clean(reply.stdout + reply.stderr)
        responses = [json.loads(line) for line in reply.stdout.splitlines()]
        self.assertEqual(len(responses), 12)
        self.assertEqual(responses[0]["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(len(responses[1]["result"]["tools"]), 19)

        def result(index):
            return json.loads(responses[index]["result"]["content"][0]["text"])

        self.assertEqual(result(3)["active_profile"], "test_mcp")
        self.assertEqual(result(4)["bindings"]["reviewer"]["card_id"], "astra")
        self.assertIn("mcp_flow", {flow["id"] for flow in result(6)["flows"]})
        self.assertEqual(result(7)["status"], "awaiting_human")
        self.assertEqual(result(8)["status"], "rejected")
        self.assertEqual(result(9)["status"], "rejected")
        self.assertTrue(responses[10]["result"]["isError"])

    def test_mcp_stdio_queries_complete_while_workflow_requests_are_pending(self):
        with closing(self.store()) as store:
            runtime = SessionRuntime(store, self.registry)
            thread_id = store.create_thread("Concurrent reads")["thread_id"]
            pending = runtime.start_session("zotero_v3_gated", "Pending for status query")
            server = GlobalMCPServer(runtime, self.registry)
            incoming, outgoing = Queue(), Queue()
            entered, release = threading.Event(), threading.Event()
            invoke = server._invoke

            class Output:
                def write(self, line):
                    outgoing.put(json.loads(line))

                def flush(self):
                    pass

            def blocked(name, args):
                if name in {"run_flow", "resume_flow"}:
                    entered.set()
                    if not release.wait(10):
                        raise RuntimeError("The test did not release the workflow")
                return invoke(name, args)

            def send(request_id, name, **arguments):
                incoming.put(json.dumps({"id": request_id, "jsonrpc": "2.0", "method": "tools/call",
                                         "params": {"name": name, "arguments": arguments}}))

            with patch.object(server, "_invoke", side_effect=blocked):
                worker = threading.Thread(target=server.serve_stdio, args=(iter(incoming.get, None), Output()), daemon=True)
                worker.start()
                try:
                    cases = (
                        ("run_flow", {"flow_id": "zotero_v3_gated", "input": "New turn"}, "awaiting_human"),
                        ("resume_flow", {"session_id": pending["session_id"], "checkpoint_id": pending["checkpoint_id"],
                                         "decision": "reject"}, "rejected"),
                    )
                    for index, (name, arguments, result_status) in enumerate(cases):
                        entered.clear()
                        release.clear()
                        request_id = index * 4
                        send(request_id, name, **arguments)
                        self.assertTrue(entered.wait(2))
                        send(request_id + 1, "get_thread", thread_id=thread_id)
                        send(request_id + 2, "get_session", session_id=pending["session_id"])
                        send(request_id + 3, "open_workbench")
                        for query_id in range(request_id + 1, request_id + 4):
                            query = outgoing.get(timeout=2)
                            self.assertEqual(query["id"], query_id)
                            self.assertFalse(query["result"]["isError"])
                        self.assertTrue(outgoing.empty())
                        release.set()
                        completed = outgoing.get(timeout=3)
                        self.assertEqual(completed["id"], request_id)
                        self.assertEqual(completed["result"]["structuredContent"]["status"], result_status)
                finally:
                    release.set()
                    incoming.put(None)
                    worker.join(timeout=5)
            self.assertFalse(worker.is_alive())

    def test_frontend_api_persists_binding_and_offline_dist_is_reproducible(self):
        frontend = ROOT / "frontend"
        with listening(create_server(self.db_path, port=0, registry=self.registry)) as base:
            script = """
import { api } from './src/api.js';
const base = process.argv[1];
const fetchAbsolute = globalThis.fetch;
globalThis.fetch = (path, options) => fetchAbsolute(base + path, options);
await api.bindRegistryRole({role:'reviewer', card_id:'astra', effort:'ultra', project_id:'ui_test'});
const binding = (await api.registry()).project_overrides.ui_test.reviewer;
const legacyIds = (await api.templates()).map((item) => item.id);
const v3Ids = (await api.templates({includeV3:true})).filter((item) => item.format_version === 3).map((item) => item.id);
console.log(JSON.stringify({binding, legacyIds, v3Ids}));
"""
            invocation = subprocess.run(
                ["node", "--input-type=module", "-e", script, base], cwd=frontend, capture_output=True,
                text=True, encoding="utf-8", timeout=20,
            )
            self.assertEqual(invocation.returncode, 0, invocation.stderr)
            result = json.loads(invocation.stdout)
            self.assertEqual(result["binding"], {"card_id": "astra", "effort": "ultra"})
            self.assertIn("direct_sol", result["legacyIds"])
            self.assertNotIn("zotero_v3_gated", result["legacyIds"])
            self.assertIn("zotero_v3_gated", result["v3Ids"])
        disk = json.loads(self.registry_path.read_text(encoding="utf-8"))
        self.assertEqual(disk["project_overrides"]["ui_test"]["reviewer"]["card_id"], "astra")
        shipped = frontend / "dist"
        if os.environ.get("AGENTBRIDGE_TEST_PREBUILT_DIST") == "1":
            # A release check may have just built dist. Verify its local entry points without rebuilding.
            index = (shipped / "index.html").read_text(encoding="utf-8")
            entry_points = re.findall(r'(?:src|href)="(/assets/[^"]+)"', index)
            self.assertTrue(any(path.endswith(".js") for path in entry_points))
            self.assertTrue(any(path.endswith(".css") for path in entry_points))
            for path in entry_points:
                self.assertGreater((shipped / path.lstrip("/")).stat().st_size, 0, path)
            return
        output = self.directory / "isolated-dist"
        built = subprocess.run(["node", "node_modules/vite/bin/vite.js", "build", "--outDir", str(output)],
                               cwd=frontend, capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        assets = {file.relative_to(output): file.read_bytes() for file in output.rglob("*") if file.is_file()}
        self.assertEqual(set(assets), {file.relative_to(shipped) for file in shipped.rglob("*") if file.is_file()})
        for relative, contents in assets.items():
            self.assertTrue(contents == (shipped / relative).read_bytes(), f"Dist mismatch: {relative}")

    def test_backend_stdlib_imports_and_portable_paths(self):
        patterns = re.compile(r"[a-z]:[/\\]AI[/\\]|[a-z]:[/\\]Users[/\\]Administrator", re.IGNORECASE)
        modules = list((ROOT / "workbench").glob("*.py")) + [
            ROOT / name for name in ("mcp_server.py", "run_workbench.py", "run_flow.py")
        ]
        # The optional local watcher shares the importers with the standalone CLI.
        history_scripts = {"history_watch", "history_sync", "history_store", "history_sources", "history_codex",
                           "history_antigravity", "audit_antigravity_transcripts"}
        modules.extend(ROOT / "scripts" / (name + ".py") for name in history_scripts)
        for path in modules:
            source = path.read_text(encoding="utf-8")
            self.assertIsNone(patterns.search(source), path.name)
            for node in ast.walk(ast.parse(source)):
                imports = []
                if isinstance(node, ast.Import):
                    imports = [entry.name for entry in node.names]
                elif isinstance(node, ast.ImportFrom) and not node.level:
                    imports = [node.module]
                for name in imports:
                    if name in {"scripts", "scripts.history_watch", "scripts.history_sync", "scripts.history_store"}:
                        if name == "scripts":
                            self.assertTrue(all(alias.name in history_scripts for alias in node.names))
                        continue
                    if path.parent.name == "scripts" and name in history_scripts:
                        continue  # Standalone invocation of the same local modules.
                    self.assertIn(name.split(".")[0], sys.stdlib_module_names | {"workbench"})
        for path in (ROOT / "frontend" / "src").glob("*"):
            self.assertIsNone(patterns.search(path.read_text(encoding="utf-8")), path.name)


if __name__ == "__main__":
    unittest.main()
