import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from test_workbench_v3 import http_json, listening
from workbench.models import DEFAULT_TEMPLATES
from workbench.registry_sync import SharedRegistryBridge
from workbench.server import create_server
from workbench.session_runtime import SessionRuntime
from workbench.storage import WorkbenchStore
from workbench.workflow_v3 import (
    CURATED_V3_TEMPLATES, ZOTERO_V3_TEMPLATE, convert_v2_to_v3, validate_workflow_v3,
)


def flow(*configs, schedule=None):
    ids = ["input", *(f"model{i}" for i in range(len(configs))), "output"]
    return {
        "format_version": 3,
        "nodes": [
            {"id": "input", "type": "user_input"},
            *({"id": key, "type": "model", "config": config} for key, config in zip(ids[1:-1], configs)),
            {"id": "output", "type": "final_output"},
        ],
        "edges": [{"source": a, "target": b} for a, b in zip(ids, ids[1:])],
        **({"schedule": schedule} if schedule is not None else {}),
    }


class WorkflowSettingsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.store = WorkbenchStore(root / "workbench.sqlite3")
        self.addCleanup(self.store.close)
        self.registry = SharedRegistryBridge(root / "registry.json")
        self.calls = []
        self.adapter = SimpleNamespace(invoke=self.invoke)

    def invoke(self, card, prompt, **options):
        self.calls.append((card["id"], options))
        return {"output_text": "fixture response"}

    def runtime(self):
        return SessionRuntime(self.store, self.registry, adapter_registry=self.adapter)

    def test_model_library_api_publishes_changes_before_next_v3_call(self):
        with listening(create_server(store=self.store, port=0, registry=self.registry,
                                     adapter_registry=self.adapter)) as base:
            status, _ = http_json(base, "/api/models/sol", method="PATCH", payload={
                "timeout_s": 1500, "effort": "ultra",
            })
            self.assertEqual(status, 200)
            card = next(c for c in self.registry.snapshot()["cards"] if c["id"] == "sol")
            self.assertEqual((card["timeout_s"], card["default_effort"]), (1500, "ultra"))
            status, run = http_json(base, "/api/sessions", method="POST", payload={
                "flow_ref": flow({"card_id": "sol"}), "user_input": "verify",
            })
            self.assertLess(status, 300)
            self.assertEqual(run["status"], "completed")
            self.assertGreater(self.calls[-1][1]["timeout_s"], 1499)
            self.assertEqual(self.calls[-1][1]["effort"], "ultra")
            status, card = http_json(base, "/api/models", method="POST", payload={
                "id": "fixture", "name": "Fixture", "provider": "codex_cli", "model_id": "fixture",
                "timeout_s": 300, "effort": "medium",
            })
            self.assertEqual(status, 201)
            self.assertEqual(self.registry.resolve_role(None, card_override=card["id"])["timeout_s"], 300)
            with patch.object(self.registry, "publish_workbench_card", side_effect=ValueError("fixture")):
                status, _ = http_json(base, "/api/models/sol", method="PATCH", payload={"timeout_s": 42})
            self.assertEqual(status, 400)
            self.assertEqual(self.store.get_model_card("sol")["timeout_s"], 1500)

    def test_v2_and_converted_v3_use_card_defaults_and_node_override(self):
        self.store.update_model_card("sol", {"timeout_s": 1500, "effort": "ultra"})
        self.registry.bind_role("sol", "sol", effort="low")
        legacy = self.store.get_template("direct_sol")["workflow"]
        converted = convert_v2_to_v3(legacy)
        self.assertNotIn("role", converted["nodes"][1]["config"])
        for workflow in (legacy, converted):
            with self.subTest(version=workflow.get("format_version")):
                runtime = self.runtime()
                self.assertEqual(runtime.start_session(workflow, "test")["status"], "completed")
                self.assertGreater(self.calls[-1][1]["timeout_s"], 1499)
                self.assertEqual(self.calls[-1][1]["effort"], "ultra")
                workflow["nodes"][1]["config"].update(timeout_s_override=91, effort_override="low")
                self.assertEqual(runtime.start_session(workflow, "test")["status"], "completed")
                self.assertAlmostEqual(self.calls[-1][1]["timeout_s"], 91, delta=1)
                self.assertEqual(self.calls[-1][1]["effort"], "low")

    def test_effort_uses_selected_role_binding_even_with_another_card(self):
        self.store.update_model_card("sol", {"effort": "xhigh"})
        self.registry.bind_role("reviewer", "astra", effort="high")
        self.registry.save_profile("test", {"reviewer": {"card_id": "astra", "effort": "medium"}})
        self.registry.activate_profile("test")
        self.registry.bind_role("reviewer", "astra", effort="low", project_id="p")
        runtime = self.runtime()
        for project, config, override, expected, source in (
            (None, {"role": "reviewer"}, None, "medium", "profile"),
            ("p", {"role": "reviewer"}, None, "low", "project_override"),
            ("p", {"role": "reviewer", "effort_override": "ultra"}, None, "ultra", "node_override"),
            ("p", {"role": "reviewer", "effort_override": "ultra"}, "minimal", "minimal", "run_override"),
            ("p", {"role": "reviewer", "effort_override": ""}, None, "low", "project_override"),
            ("p", {}, None, "xhigh", "model_card"),
        ):
            with self.subTest(config=config, override=override):
                record = runtime.start_session(flow({"card_id": "sol", **config}), "case", project_id=project,
                                               model_overrides={"model0": {"effort": override}} if override else None)
                self.assertEqual(record["status"], "completed")
                self.assertEqual(self.calls[-1][0], "sol")
                self.assertEqual(self.calls[-1][1]["effort"], expected)
                self.assertEqual(record["active_bindings"]["model0"]["effort_source"], source)
                if override:
                    runtime.continue_session(record["session_id"], user_input="next turn")
                    self.assertEqual(self.calls[-1][1]["effort"], "ultra")
        self.registry.bind_role("reviewer", "astra", project_id="p")
        runtime.start_session(flow({"role": "reviewer", "card_id": "sol"}), "case", project_id="p")
        self.assertEqual(self.calls[-1][1]["effort"], "xhigh")
        self.assertEqual(self.registry.resolve_role("reviewer", card_override="sol")["effort"], "medium")
        self.registry.save_profile("empty", {})
        self.registry.activate_profile("empty")
        self.assertEqual(self.registry.resolve_role("reviewer", card_override="sol")["effort"], "high")

    def test_round_deadline_caps_later_calls_without_raising_short_cards(self):
        self.store.update_model_card("sol", {"timeout_s": 300})
        self.store.update_model_card("astra", {"timeout_s": 1500})
        now = 100.0

        def invoke(card, prompt, **options):
            nonlocal now
            self.invoke(card, prompt, **options)
            now += 170
            return {"output_text": "ok"}

        runtime = SessionRuntime(self.store, self.registry, adapter_registry=SimpleNamespace(invoke=invoke))
        with patch("workbench.workflow_v3.time.monotonic", side_effect=lambda: now):
            run = runtime.start_session(
                flow({"card_id": "sol", "capability_preset": "workspace_edit"}, {"card_id": "astra"},
                     schedule={"turn_timeout_s": 400}),
                "test",
            )
        self.assertEqual(run["status"], "completed")
        self.assertEqual([call[1]["timeout_s"] for call in self.calls], [300, 230])

    def test_round_timeout_persistence_and_seed_templates(self):
        for invalid in (0, -1, 123.5, True):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "turn_timeout_s"):
                validate_workflow_v3(flow({"card_id": "sol"}, schedule={"turn_timeout_s": invalid}))
        original = flow({"card_id": "sol"}, schedule={"turn_timeout_s": 3600})
        template = self.store.create_template({"name": "Turn limit", "workflow": original})
        self.assertEqual(self.store.get_template(template["id"])["workflow"]["schedule"]["turn_timeout_s"], 3600)
        self.store.update_template(template["id"], {"workflow": flow({"card_id": "sol"}, schedule={})})
        self.assertNotIn("turn_timeout_s", self.store.get_template(template["id"])["workflow"]["schedule"])
        templates = [*DEFAULT_TEMPLATES, ZOTERO_V3_TEMPLATE, *CURATED_V3_TEMPLATES]
        for item in templates:
            self.assertNotIn("timeout_s_override", json.dumps(item))

    def test_retry_without_effort_override_reresolves_node_effort_and_mcp_snapshot_sources(self):
        from mcp_server import GlobalMCPServer

        attempts = []

        def flaky(card, prompt, **options):
            attempts.append((card["id"], options["effort"]))
            if len(attempts) == 1:
                raise RuntimeError("transient failure")
            return {"output_text": "recovered"}

        runtime = SessionRuntime(self.store, self.registry, adapter_registry=SimpleNamespace(invoke=flaky))
        wf = flow({"card_id": "sol", "effort_override": "high"})
        with self.assertRaisesRegex(RuntimeError, "transient failure"):
            runtime.start_session({"id": "retry_effort_flow", "workflow": wf}, "first",
                                  model_overrides={"model0": {"effort": "minimal"}})
        self.assertEqual(attempts, [("sol", "minimal")])
        failed = next(s for s in runtime.list_sessions() if s["flow_id"] == "retry_effort_flow")
        retried = runtime.retry_session(failed["session_id"])
        self.assertEqual(retried["status"], "completed")
        self.assertEqual(attempts, [("sol", "minimal"), ("sol", "high")])
        self.assertEqual(retried["active_bindings"]["model0"]["effort_source"], "node_override")

        # Verify MCP snapshot resolves role fallback to model_card accurately.
        self.store.update_model_card("sol", {"effort": "xhigh"})
        self.registry.upsert_card({
            "id": "sol", "name": "Sol", "provider": "codex_cli", "model_id": "gpt-6.2-sol",
            "default_effort": "xhigh", "timeout_s": 1500,
        })
        self.registry.bind_role("reviewer", "sol")
        self.store.create_template({
            "id": "mcp_source_check", "name": "MCP Source",
            "workflow": flow({"role": "reviewer"}, {"card_id": "sol", "effort_override": "high"}),
        })
        mcp = GlobalMCPServer(runtime, self.registry)
        snap = mcp._workbench_snapshot(tab="flows")
        entry = next(f for f in snap["flows"] if f["id"] == "mcp_source_check")
        self.assertEqual(entry["model_nodes"][0]["resolved_effort"], "xhigh")
        self.assertEqual(entry["model_nodes"][0]["effort_source"], "model_card")
        self.assertEqual(entry["model_nodes"][1]["resolved_effort"], "high")
        self.assertEqual(entry["model_nodes"][1]["effort_source"], "node_override")
