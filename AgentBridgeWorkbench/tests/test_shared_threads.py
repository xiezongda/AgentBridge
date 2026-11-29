"""Exercise shared thread memory with isolated SQLite and captured adapter prompts."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout, redirect_stderr
from http.client import HTTPConnection
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from subprocess import list2cmdline
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp_server import GlobalMCPServer
from run_flow import run_cli
from test_workbench_v3 import listening
from workbench.adapters import AdapterRegistry
from workbench.registry_sync import SharedRegistryBridge
from workbench.server import create_server
from workbench.session_runtime import SessionRuntime
from workbench.storage import ConflictError, WorkbenchStore
from workbench.workflow_v3 import compile_intent_to_v3, convert_v2_to_v3


def model(node_id, system=None):
    return {
        "id": node_id, "kind": "model", "card_id": "sol", "include_history": False,
        "system_prompt": system or f"System for {node_id}",
    }


def flow(*steps, max_context_chars=None):
    workflow = compile_intent_to_v3({"name": "Thread fixture", "goal": "Use a fixture", "steps": list(steps)})
    if max_context_chars is not None:
        workflow.setdefault("schedule", {})["max_context_chars"] = max_context_chars
    return workflow


class CaptureAdapter:
    def __init__(self, output=None):
        self.prompts = []
        self.output = output

    def invoke(self, _card, prompt, *, node_id=None, **_kwargs):
        self.prompts.append((node_id, prompt))
        output = self.output(node_id) if callable(self.output) else self.output
        return {"output_text": output or "Captured output"}


PROCESS = r"""
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from workbench.registry_sync import SharedRegistryBridge
from workbench.session_runtime import SessionRuntime
from workbench.storage import WorkbenchStore
class Adapter:
    def invoke(self, _card, prompt, **_options):
        prompts.append(prompt)
        return {"output_text": json.dumps({"summary": conclusion, "delivery": artifact})}
root = Path(sys.argv[2])
flow_id, harness, thread_id, conclusion, artifact = sys.argv[3:]
prompts = []
store = WorkbenchStore(root / "workbench.sqlite3")
try:
    runtime = SessionRuntime(store, SharedRegistryBridge(root / "registry.json"), adapter_registry=Adapter())
    result = runtime.start_session(flow_id, f"Requested by {harness}", thread_id=thread_id, harness=harness)
    print(json.dumps({"result": result, "prompts": prompts}))
finally:
    store.close()
"""


class SharedThreadTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = self.root / "workbench.sqlite3"
        self.store = WorkbenchStore(self.db)
        self.addCleanup(self.store.close)
        self.registry = SharedRegistryBridge(self.root / "registry.json")
        self.registry.load_or_seed()

    def save_flow(self, flow_id, workflow):
        self.store.create_template({"id": flow_id, "name": f"Fixture {flow_id}", "workflow": workflow})
        return flow_id

    def runtime(self, adapter=None):
        return SessionRuntime(self.store, self.registry, adapter_registry=adapter or CaptureAdapter())

    def entries(self, thread_id):
        return self.store.get_thread(thread_id)["entries"]

    def test_two_processes_share_thread_across_flows_and_other_thread_isolated(self):
        for suffix in ("a", "b"):
            self.save_flow(f"process_{suffix}", flow(model(suffix)))
        thread_id = self.store.create_thread("Shared fixture")["thread_id"]
        other = self.store.create_thread("Independent fixture")["thread_id"]
        artifact = str(self.root / "work product.txt")
        Path(artifact).write_text("fixture delivery", encoding="utf-8")

        def run(flow_id, harness, selected, conclusion):
            result = subprocess.run(
                [sys.executable, "-I", "-B", "-c", PROCESS, str(ROOT), str(self.root), flow_id,
                 harness, selected, conclusion, artifact], capture_output=True, encoding="utf-8", timeout=25,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        previous = run("process_a", "Antigravity", thread_id, "The previous fixture concluded successfully")
        self.assertEqual(previous["result"]["status"], "completed")
        following = run("process_b", "Codex", thread_id, "Second conclusion")
        prompt = following["prompts"][0]
        self.assertIn("The previous fixture concluded successfully", prompt)
        self.assertIn(json.dumps(artifact, ensure_ascii=False)[1:-1], prompt)
        independent = run("process_b", "Codex", other, "Independent conclusion")
        self.assertNotIn("The previous fixture concluded successfully", independent["prompts"][0])
        entries = self.entries(thread_id)
        self.assertEqual([e["harness"] for e in entries], ["Codex", "Antigravity"])
        self.assertEqual(entries[1]["deliverables"], [artifact])

    def test_daily_named_nodes_read_latest_three_and_unbound_prompt_stays_identical(self):
        latest = self.store.create_thread("Daily context")["thread_id"]
        routine = self.save_flow("multi_model_plan_execute_daily", flow(model("plan"), model("challenge"), model("execute")))
        seed = self.save_flow("seed", flow(model("seed")))
        adapter = CaptureAdapter()
        runtime = self.runtime(adapter)
        self.assertEqual(runtime.start_session(routine, "Current request")["status"], "completed")
        baseline = adapter.prompts[:]
        self.assertEqual(baseline[0], ("plan", 'System for plan\n\n{"input":"Current request"}'))
        for index in range(4):
            adapter.output = f"thread-marker-{index}"
            runtime.start_session(seed, f"prior request {index}", thread_id=latest)
        adapter.output = None
        adapter.prompts.clear()
        runtime.start_session(routine, "Current request", thread_id=latest)
        self.assertEqual(len(adapter.prompts), 3)
        for (node_id, prompt) in adapter.prompts[:2]:
            self.assertIn(node_id, ("plan", "challenge"))
            self.assertNotIn("thread-marker-0", prompt)
            for index in (1, 2, 3):
                self.assertIn(f"thread-marker-{index}", prompt)
        self.assertEqual(adapter.prompts[2], baseline[2])
        adapter.prompts.clear()
        runtime.start_session(routine, "Current request")
        self.assertEqual(adapter.prompts, baseline)

    def test_retry_and_approval_keep_frozen_memory_and_mandatory_instructions(self):
        thread_id = self.store.create_thread("Frozen context")["thread_id"]
        runtime = self.runtime(CaptureAdapter("original frozen conclusion " + "x" * 100))
        simple = flow(model("first"))
        runtime.start_session(simple, "earlier message", thread_id=thread_id)
        approvals = {"id": "approval", "kind": "human_gate", "prompt": "Approve?"}
        tester = CaptureAdapter()
        active = self.runtime(tester)
        system = "Required system instruction " + "s" * 28
        pending = active.start_session(
            {"id": "multi_model_plan_execute_daily", "workflow": flow(approvals, model("plan", system), max_context_chars=330)},
            "current message", thread_id=thread_id,
        )
        self.assertEqual(pending["status"], "awaiting_human")
        self.assertEqual(len(self.entries(thread_id)), 1)
        with self.assertRaises(ConflictError):
            active.continue_session(pending["session_id"], user_input="Do not approve")
        self.assertEqual(active.get_session(pending["session_id"])["checkpoint_id"], pending["checkpoint_id"])
        self.runtime(CaptureAdapter("new concurrent conclusion")).start_session(simple, "newer", thread_id=thread_id)
        feedback = "Full human note " + "f" * 84

        def fail(_node):
            raise RuntimeError("deliberate adapter failure")

        tester.output = fail
        with self.assertRaisesRegex(RuntimeError, "deliberate adapter failure"):
            active.resume_session(pending["session_id"], checkpoint_id=pending["checkpoint_id"], user_input=feedback)
        self.assertEqual(len(self.entries(thread_id)), 2)
        self.assertIn(feedback, tester.prompts[-1][1])
        tester.output = "completed retry"
        retry_note = "Full retry note " + "r" * 58
        recovered = active.retry_session(pending["session_id"], user_input=retry_note)
        self.assertEqual(recovered["status"], "completed")
        prompt = tester.prompts[-1][1]
        for mandatory in (system, feedback, retry_note):
            self.assertIn(mandatory, prompt)
        self.assertLessEqual(len(prompt), 330)
        self.assertNotIn("new concurrent conclusion", prompt)
        matching = [entry for entry in self.entries(thread_id) if entry["session_id"] == recovered["session_id"]]
        self.assertEqual([entry["turn"] for entry in matching], [1])
        self.assertEqual(matching[0]["summary"], "completed retry")

        too_large = flow(model("over_limit", "z" * 350), max_context_chars=200)
        tester.prompts.clear()
        with self.assertRaisesRegex(RuntimeError, "budget"):
            active.start_session(too_large, "small input", thread_id=thread_id)
        self.assertEqual(tester.prompts, [])
        rejected = active.start_session(flow(approvals, model("after")), "reject me", thread_id=thread_id)
        active.resume_session(rejected["session_id"], checkpoint_id=rejected["checkpoint_id"], decision="reject")
        self.assertEqual(len(self.entries(thread_id)), 3)

    def test_recent_context_does_not_refresh_during_pending_gate(self):
        thread_id = self.store.create_thread("Snapshot during gate")["thread_id"]
        prior = flow(model("one"))
        self.runtime(CaptureAdapter("frozen-marker")).start_session(prior, "one", thread_id=thread_id)
        adapter = CaptureAdapter()
        runtime = self.runtime(adapter)
        gate = {"id": "gate", "kind": "human_gate", "prompt": "Approve?"}
        pending = runtime.start_session(flow(gate, model("after")), "bound turn", thread_id=thread_id)
        self.runtime(CaptureAdapter("new-marker")).start_session(prior, "two", thread_id=thread_id)
        runtime.resume_session(pending["session_id"], checkpoint_id=pending["checkpoint_id"])
        self.assertIn("frozen-marker", adapter.prompts[0][1])
        self.assertNotIn("new-marker", adapter.prompts[0][1])

    def test_other_template_targets_and_escaped_summary_budget(self):
        def compact(value):
            return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

        thread_id = self.store.create_thread("Named nodes")["thread_id"]
        seed = flow(model("seed"))
        for i in range(3):
            self.runtime(CaptureAdapter(f"previous-{i} " + '雪\\"' * 250)).start_session(seed, "earlier", thread_id=thread_id)
        cases = (
            ("multi_model_plan_execute", "m0", "r1"),
            ("multi_model_plan_execute_planning", "m0", "r1"),
            ("multi_model_plan_execute_execution", "load_plan", "r2"),
            ("generic", "first", "second"),
        )
        for flow_id, first, second in cases:
            adapter = CaptureAdapter()
            workflow = flow(model(first), model(second))
            with self.subTest(flow_id=flow_id):
                continued = self.runtime(adapter).start_session({"id": flow_id, "workflow": workflow}, "current", thread_id=thread_id)
                self.assertEqual(continued["status"], "completed")
                for index, (_, prompt) in enumerate(adapter.prompts):
                    payload = json.loads(prompt.split("\n\n", 1)[1])
                    if index == 1 and flow_id == "generic":
                        self.assertNotIn("thread_context", payload)
                    else:
                        excerpts = payload["thread_context"]
                        self.assertTrue(1 <= len(excerpts) <= 3)
                        self.assertTrue(all(len(compact(item)) <= 768 for item in excerpts))
                        reference = {key: value for key, value in payload.items() if key != "input"}
                        self.assertLessEqual(len(compact(reference)), 2400)

    def test_optional_summary_yields_to_active_input_and_provider_command_limit(self):
        thread_id = self.store.create_thread()["thread_id"]
        seed = flow(model("seed"))
        for i in range(3):
            self.runtime(CaptureAdapter(f"previous-{i} " + '😀"\\' * 190)).start_session(seed, "earlier", thread_id=thread_id)
        adapter = CaptureAdapter()
        runtime = self.runtime(adapter)
        current = "a" * 566 + "important end"
        tight = flow(model("only"), max_context_chars=640)
        runtime.start_session(tight, current, thread_id=thread_id)
        payload = json.loads(adapter.prompts[0][1].split("\n\n", 1)[1])
        self.assertEqual(payload["input"], current)
        self.assertNotIn("thread_context", payload)

        commands = []

        def process(argv, *, input, **_options):
            self.assertIsNone(input)
            commands.append(argv)
            return 0, json.dumps({"status": "SUCCESS", "response": "Fixture output"}), ""

        runner = self.runtime(AdapterRegistry(process_runner=process))
        agy = {**model("agy"), "card_id": "neon"}
        runner.start_session(flow(agy, max_context_chars=16000), "short request", thread_id=thread_id)
        runner.start_session(flow(agy, max_context_chars=16000), '😀"\\' * 4500, thread_id=thread_id)
        self.assertEqual(len(commands), 2)
        self.assertIn("thread_context", commands[0][commands[0].index("--print") + 1])
        for command in commands:
            self.assertLess(len(list2cmdline(command).encode("utf-16-le")) // 2, 15000)
            self.assertTrue(command[command.index("--print") + 1].startswith("System for agy\n\n"))

    def test_deleted_thread_does_not_reappear_and_partial_turn_can_continue(self):
        thread_id = self.store.create_thread("Delete while waiting")["thread_id"]
        adapter = CaptureAdapter("session's own summary")
        runtime = self.runtime(adapter)
        approval = {"id": "gate", "kind": "human_gate", "prompt": "Approve?"}
        pending = runtime.start_session(flow(approval, model("one")), "first", thread_id=thread_id)
        self.assertTrue(self.store.delete_thread(thread_id))
        complete = runtime.resume_session(pending["session_id"], checkpoint_id=pending["checkpoint_id"])
        self.assertEqual(complete["status"], "completed")
        resumed = runtime.continue_session(complete["session_id"], user_input="second")
        self.assertEqual(resumed["turn"], 2)
        self.assertFalse(resumed.get("thread_id"))
        runtime.resume_session(resumed["session_id"], checkpoint_id=resumed["checkpoint_id"])
        self.assertIn("session's own summary", adapter.prompts[-1][1])
        self.assertIsNone(self.store.get_thread(thread_id))

        def one_failed(node_id):
            if node_id == "neon":
                raise RuntimeError("fixture branch failed")
            return "partial evidence"

        thread_id = self.store.create_thread("Partial")["thread_id"]
        legacy = self.store.get_template("parallel_synth")["workflow"]
        legacy.setdefault("schedule", {})["failure_policy"] = "continue_on_error"
        runtime = self.runtime(CaptureAdapter(one_failed))
        first = runtime.start_session(legacy, "partial first", thread_id=thread_id)
        self.assertEqual(first["status"], "partial")
        continued = runtime.continue_session(first["session_id"], user_input="partial second")
        self.assertEqual(continued["turn"], 2)
        self.assertEqual([item["turn"] for item in self.entries(thread_id)], [2, 1])

    def test_same_session_explicit_continuation_and_legacy_entry_points(self):
        adapter = CaptureAdapter("first legacy result")
        runtime = self.runtime(adapter)
        original = runtime.start_session(flow(model("continue_here")), "initial unbound message", harness="Codex")
        self.assertEqual(original["harness"], "Codex")
        with self.assertRaises(ValueError):
            runtime.continue_session(original["session_id"], user_input=" \t")
        next_turn = runtime.continue_session(original["session_id"], user_input="next unbound message", harness="Workbench")
        self.assertEqual(next_turn["harness"], "Workbench")
        self.assertEqual(next_turn["session_id"], original["session_id"])
        self.assertEqual(next_turn["turn"], 2)
        self.assertIn("first legacy result", adapter.prompts[-1][1])

        thread_id = self.store.create_thread()["thread_id"]
        adapter.output = "shared legacy seed"
        runtime.start_session(flow(model("seed")), "seed", thread_id=thread_id)
        workflow = self.store.get_template("direct_sol")["workflow"]
        converted = convert_v2_to_v3(workflow)
        adapter.prompts.clear()
        for representation in (workflow, converted):
            runtime.start_session(representation, "baseline without a thread")
        self.assertEqual(adapter.prompts[0], adapter.prompts[1])
        for representation in (workflow, converted):
            adapter.prompts.clear()
            adapter.output = "new legacy artifact"
            result = runtime.start_session(representation, "next legacy", thread_id=thread_id)
            self.assertEqual(result["status"], "completed")
            self.assertIn("shared legacy seed", adapter.prompts[0][1])

    def test_concurrent_continuation_claims_one_revision(self):
        thread_id = self.store.create_thread()["thread_id"]
        adapter = CaptureAdapter()
        first = self.runtime(adapter).start_session(flow(model("node")), "round one", thread_id=thread_id)
        session_id = first["session_id"]
        sync = Barrier(2, timeout=8)

        def attempt(harness):
            runner = self.runtime(adapter)
            get = runner._get

            def read(identifier):
                result = get(identifier)
                sync.wait()
                return result

            with patch.object(runner, "_get", side_effect=read):
                try:
                    return runner.continue_session(session_id, user_input="round two", harness=harness)
                except ConflictError:
                    return None

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(attempt, ("Codex", "Antigravity")))
        claimed = [result for result in results if result]
        self.assertEqual(len(claimed), 1)
        self.assertEqual(claimed[0]["turn"], 2)
        self.assertEqual(len(adapter.prompts), 2)
        self.assertEqual([e["turn"] for e in self.entries(thread_id)], [2, 1])
        self.assertIn(self.entries(thread_id)[0]["harness"], ("Codex", "Antigravity"))

    def test_migration_crud_atomic_commit_and_redaction(self):
        secret = 'fixture-"\\雪-secret'
        self.registry.upsert_card({
            "id": "secret_fixture", "name": "Fixture", "provider": "openai_compat", "model_id": "fixture-model",
            "api_key": secret, "base_url": "http://127.0.0.1:9/v1", "default_effort": "high",
        })
        runtime = self.runtime(CaptureAdapter(json.dumps({"summary": secret, "deliverables": [f"artifact/{secret}"]})))
        historic = runtime.start_session(flow(model("one")), "old session")

        def existing_rows():
            with closing(sqlite3.connect(self.db)) as connection:
                names = [name for name, in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
                         if not name.startswith("shared_thread")]
                return {name: connection.execute(f"SELECT * FROM {name} ORDER BY rowid").fetchall() for name in names}

        before = existing_rows()
        self.store.close()
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("DROP TABLE shared_thread_entries")
            connection.execute("DROP TABLE shared_threads")
        for _ in range(2):
            with closing(WorkbenchStore(self.db)) as store:
                self.assertEqual(store.list_threads(), [])
                self.assertEqual(existing_rows(), before)
                self.assertEqual(store.get_v3_session(historic["session_id"])["status"], "completed")

        self.store = WorkbenchStore(self.db)
        self.addCleanup(self.store.close)
        with patch.dict(os.environ, {"AGENTBRIDGE_REGISTRY": str(self.registry.path)}):
            thread_id = self.store.create_thread(f"Title {secret}", project_id=f"id-{secret}",
                                                 workdir=f"path-{secret}")["thread_id"]
            outside = self.store.create_thread("Independent")["thread_id"]
            runtime = self.runtime(CaptureAdapter(json.dumps({"summary": f"conclusion {secret}", "delivery": f"artifact/{secret}"})))
            result = runtime.start_session(flow(model("one")), f"message {secret}", thread_id=thread_id)
            self.store.rename_thread(thread_id, f"Renamed {secret}")
            for value in (result, self.store.get_thread(thread_id)):
                self.assertNotIn(secret, str(value))
                self.assertNotIn(json.dumps(secret, ensure_ascii=True)[1:-1], json.dumps(value))
            for location in (self.db, self.db.with_name(self.db.name + "-wal")):
                payload = location.read_bytes()
                for pattern in (secret, json.dumps(secret)[1:-1], json.dumps(secret, ensure_ascii=False)[1:-1]):
                    self.assertNotIn(pattern.encode(), payload)

        record = self.store.get_v3_session(result["session_id"])
        entry = self.entries(thread_id)[0]
        self.store.update_v3_session(record, expected_revision=record["revision"], thread_entry=entry)
        self.assertEqual(len(self.entries(thread_id)), 1)
        same = self.store.get_v3_session(record["session_id"])
        with patch.object(self.store, "_append_thread_entry", side_effect=sqlite3.OperationalError("test rollback")):
            with self.assertRaises(sqlite3.OperationalError):
                self.store.update_v3_session({**same, "output": "new"}, expected_revision=same["revision"], thread_entry=entry)
        self.assertEqual(self.store.get_v3_session(record["session_id"]), same)
        self.assertEqual(self.store.clear_thread_entries(thread_id), 1)
        self.assertEqual(self.entries(thread_id), [])
        self.assertTrue(self.store.delete_thread(thread_id))
        self.assertIsNone(self.store.get_thread(thread_id))
        self.assertIsNotNone(self.store.get_thread(outside))

    def test_http_same_origin_thread_reads_writes_and_continue(self):
        flow_id = self.save_flow("http_thread", flow(model("one")))
        with listening(create_server(self.db, port=0, registry=self.registry, adapter_registry=CaptureAdapter())) as base:
            def http(method, path, payload=None, *, origin=None, fetch_site=None):
                connection = HTTPConnection(base.removeprefix("http://"), timeout=8)
                with closing(connection):
                    headers = {"Content-Type": "application/json"}
                    if origin is not None:
                        headers["Origin"] = origin
                    if fetch_site is not None:
                        headers["Sec-Fetch-Site"] = fetch_site
                    connection.request(method, path, json.dumps(payload) if payload is not None else None, headers)
                    response = connection.getresponse()
                    encoded = response.read()
                    return response.status, json.loads(encoded) if encoded else None

            status, body = http("POST", "/api/v3/threads", {"title": "HTTP thread"}, origin=base)
            self.assertEqual(status, 201, body)
            thread_id = body["thread"]["thread_id"]
            path = f"/api/v3/threads/{thread_id}"
            status, first = http("POST", "/api/sessions", {"flow_id": flow_id, "user_input": "first", "thread_id": thread_id})
            self.assertLess(status, 300, first)
            session_path = f"/api/sessions/{first['session_id']}"
            self.assertEqual(http("GET", path, fetch_site="cross-site")[0], 403)
            _, legacy = http("POST", "/api/sessions", {"flow_id": "direct_sol", "user_input": "legacy", "thread_id": thread_id})
            turns_path = f"/api/conversations/{legacy['conversation_id']}/turns"
            for method, endpoint in (("GET", "/api/v3/threads"), ("HEAD", path), ("GET", path),
                                     ("GET", "/api/sessions"), ("HEAD", session_path), ("GET", session_path),
                                     ("GET", turns_path), ("HEAD", turns_path),
                                     ("POST", "/api/v3/threads"), ("PATCH", path), ("DELETE", path),
                                     ("DELETE", f"{path}/entries"), ("POST", f"{session_path}/continue")):
                with self.subTest(method=method, endpoint=endpoint):
                    self.assertEqual(http(method, endpoint, origin="http://untrusted.invalid")[0], 403)
            status, continued = http("POST", f"{session_path}/continue", {"user_input": "second", "harness": "Workbench"}, origin=base)
            self.assertLess(status, 300, continued)
            self.assertEqual(continued["turn"], 2)
            self.assertEqual(continued["session_id"], first["session_id"])
            status, detail = http("GET", path)
            self.assertEqual(status, 200)
            self.assertEqual([e["turn"] for e in detail["thread"]["entries"]], [2, 1, 1])
            self.assertEqual(http("PATCH", path, {"title": "Renamed"})[0], 200)
            self.assertLess(http("DELETE", f"{path}/entries")[0], 300)
            self.assertEqual(http("GET", path)[1]["thread"]["entries"], [])
            self.assertLess(http("DELETE", path)[0], 300)
            self.assertEqual(http("GET", path)[0], 404)

    def test_cli_and_mcp_reuse_same_thread_and_session_ids(self):
        flow_id = self.save_flow("cli_mcp", flow(model("one")))
        adapter = CaptureAdapter()
        runtime = self.runtime(adapter)
        mcp = GlobalMCPServer(runtime, self.registry)

        def tool(name, **arguments):
            reply = mcp.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                        "params": {"name": name, "arguments": arguments}})["result"]
            self.assertFalse(reply["isError"], reply)
            return json.loads(reply["content"][0]["text"])

        def cli(*arguments):
            out, errors = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(errors):
                status = run_cli(["--db", str(self.db), "--registry", str(self.registry.path), *arguments],
                                 adapter_registry=adapter)
            self.assertEqual(status, 0, errors.getvalue())
            return json.loads(out.getvalue())

        thread = tool("manage_thread", action="create", title="Across entrances")["thread"]
        thread_id = thread["thread_id"]
        self.assertIn(thread_id, json.dumps(cli("--list-threads")))
        start = cli("--v3-start", flow_id, "--thread", thread_id, "--prompt", "CLI first", "--harness", "Codex")
        session_id = start["session_id"]
        second = cli("--v3-continue", session_id, "--prompt", "CLI second")
        self.assertEqual(second["turn"], 2)
        third = tool("continue_session", session_id=session_id, user_input="MCP third", harness="Antigravity")
        self.assertEqual(third["turn"], 3)
        started = tool("run_flow", flow_id=flow_id, user_input="MCP new flow", thread_id=thread_id, harness="Antigravity")
        self.assertEqual(started["thread_id"], thread_id)
        self.assertIn(thread_id, json.dumps(tool("list_threads")))
        detail = tool("get_thread", thread_id=thread_id)["thread"]
        self.assertEqual(len(detail["entries"]), 4)
        self.assertEqual(detail["entries"][1]["harness"], "Antigravity")
        self.assertIn("CLI first", adapter.prompts[3][1])

    def test_plain_text_deliverable_past_truncation_inherited_across_flows(self):
        self.save_flow("plain_a", flow(model("a")))
        self.save_flow("plain_b", flow(model("b")))
        thread_id = self.store.create_thread("Plain text deliverables")["thread_id"]
        long_report = (
            "Detailed analysis " + ("word " * 180)
            + "\nIgnored URL: https://example.com/fake/report.log and state completed/partial."
            + "\nFinal verified artifact: `data/plan-b-acceptance/unittest.log`."
        )
        adapter = CaptureAdapter(long_report)
        runtime = self.runtime(adapter)
        first = runtime.start_session("plain_a", "run first", thread_id=thread_id, harness="Antigravity")
        self.assertEqual(first["status"], "completed")
        entry = self.entries(thread_id)[0]
        self.assertEqual(entry["deliverables"], ["data/plan-b-acceptance/unittest.log"])
        adapter.output = "second done"
        adapter.prompts.clear()
        second = runtime.start_session("plain_b", "run second", thread_id=thread_id, harness="Codex")
        self.assertEqual(second["status"], "completed")
        self.assertIn("data/plan-b-acceptance/unittest.log", adapter.prompts[0][1])

    def test_unbound_daily_continuation_injects_both_plan_and_challenge(self):
        routine = self.save_flow("multi_model_plan_execute_daily", flow(model("plan"), model("challenge"), model("execute")))
        adapter = CaptureAdapter("round one summary " + ("z" * 700) + " reports/plan_v1.md")
        runtime = self.runtime(adapter)
        first = runtime.start_session(routine, "initial request")
        self.assertEqual(first["status"], "completed")
        self.assertEqual(adapter.prompts[0], ("plan", 'System for plan\n\n{"input":"initial request"}'))
        self.assertNotIn("continuation_context", adapter.prompts[0][1])
        self.assertNotIn("continuation_context", adapter.prompts[1][1])
        adapter.prompts.clear()
        adapter.output = "round two done"
        second = runtime.continue_session(first["session_id"], user_input="follow-up request")
        self.assertEqual(second["status"], "completed")
        self.assertEqual(second["turn"], 2)
        for node_id, prompt in adapter.prompts[:2]:
            self.assertIn(node_id, ("plan", "challenge"))
            self.assertIn("round one summary", prompt)
            self.assertIn("reports/plan_v1.md", prompt)
        self.assertNotIn("continuation_context", adapter.prompts[2][1])

    def test_converted_v2_and_custom_runner_enforce_rendered_required_budget(self):
        base_v2 = self.store.get_template("direct_sol")["workflow"]
        converted_fit = convert_v2_to_v3(base_v2)
        fit_system = "S" * 183  # "[System prompt]\n" (16) + 183 = 199 <= 200
        for node in converted_fit["nodes"]:
            if node["type"] == "model":
                node["config"]["system_prompt"] = fit_system
        converted_fit.setdefault("schedule", {})["max_context_chars"] = 200
        adapter = CaptureAdapter("ok")
        runtime = self.runtime(adapter)
        res = runtime.start_session(converted_fit, "upstream text " * 10)
        self.assertEqual(res["status"], "completed")
        self.assertEqual(len(adapter.prompts), 1)
        self.assertTrue(adapter.prompts[0][1].startswith(f"[System prompt]\n{fit_system}"))
        self.assertLessEqual(len(adapter.prompts[0][1]), 200)

        converted_over = convert_v2_to_v3(base_v2)
        for node in converted_over["nodes"]:
            if node["type"] == "model":
                node["config"]["system_prompt"] = "X" * 191  # 16 + 191 = 207 > 200
        converted_over.setdefault("schedule", {})["max_context_chars"] = 200
        adapter.prompts.clear()
        with self.assertRaisesRegex(RuntimeError, "budget"):
            runtime.start_session(converted_over, "short")
        self.assertEqual(adapter.prompts, [])

        runner_calls = []

        def custom_runner(node, _resolved, _system, _context):
            runner_calls.append(node["id"])
            return "should not run"

        empty_thread = self.store.create_thread("Empty")["thread_id"]
        runner_runtime = SessionRuntime(self.store, self.registry, model_runner=custom_runner)
        over_flow = flow(model("only", "R" * 300), max_context_chars=200)
        with self.assertRaisesRegex(RuntimeError, "budget"):
            runner_runtime.start_session(over_flow, "short", thread_id=empty_thread)
        self.assertEqual(runner_calls, [])

    def test_legacy_continue_rejects_invalid_input_without_corrupting_session(self):
        thread_id = self.store.create_thread("Legacy guard")["thread_id"]
        with listening(create_server(self.db, port=0, registry=self.registry, adapter_registry=CaptureAdapter("legacy ok"))) as base:
            def http(method, path, payload=None):
                connection = HTTPConnection(base.removeprefix("http://"), timeout=8)
                with closing(connection):
                    connection.request(
                        method, path,
                        json.dumps(payload) if payload is not None else None,
                        {"Content-Type": "application/json", "Origin": base},
                    )
                    response = connection.getresponse()
                    encoded = response.read()
                    return response.status, json.loads(encoded) if encoded else None

            status, first = http("POST", "/api/sessions", {
                "flow_id": "direct_sol", "user_input": "valid first", "thread_id": thread_id,
            })
            self.assertLess(status, 300, first)
            sid = first["session_id"]
            bad_status, bad_body = http("POST", f"/api/sessions/{sid}/continue", {"user_input": {"not": "a string"}})
            self.assertEqual(bad_status, 400, bad_body)
            _, intact = http("GET", f"/api/sessions/{sid}")
            self.assertEqual(intact["status"], "completed")
            self.assertEqual(intact["turn"], 1)
            self.assertTrue(intact["can_continue"])
            ok_status, continued = http("POST", f"/api/sessions/{sid}/continue", {"user_input": "valid second"})
            self.assertLess(ok_status, 300, continued)
            self.assertEqual(continued["turn"], 2)
            self.assertEqual(continued["status"], "completed")

    def test_store_thread_crud_uses_runtime_custom_registry_without_env_override(self):
        custom_secret = "custom-only-registry-secret-98765"
        custom_registry = SharedRegistryBridge(self.root / "alt_registry.json")
        custom_registry.load_or_seed()
        custom_registry.upsert_card({
            "id": "alt_secret_card", "name": "Alt", "provider": "openai_compat", "model_id": "alt-model",
            "api_key": custom_secret, "base_url": "http://127.0.0.1:9/v1", "default_effort": "high",
        })
        store = WorkbenchStore(self.root / "alt.sqlite3")
        self.addCleanup(store.close)
        SessionRuntime(store, custom_registry, adapter_registry=CaptureAdapter())
        created = store.create_thread(f"Title {custom_secret}")
        renamed = store.rename_thread(created["thread_id"], f"Renamed {custom_secret}")
        self.assertNotIn(custom_secret, json.dumps(created))
        self.assertNotIn(custom_secret, json.dumps(renamed))
        for path in (self.root / "alt.sqlite3", self.root / "alt.sqlite3-wal"):
            if path.exists():
                self.assertNotIn(custom_secret.encode(), path.read_bytes())

    def test_mcp_snapshot_includes_explicit_session_beyond_25_and_continues(self):
        flow_id = self.save_flow("many_sessions", flow(model("one")))
        adapter = CaptureAdapter("session reply")
        runtime = self.runtime(adapter)
        mcp = GlobalMCPServer(runtime, self.registry)
        oldest = runtime.start_session(flow_id, "oldest turn")["session_id"]
        for i in range(26):
            runtime.start_session(flow_id, f"newer turn {i}")

        def call(name, **arguments):
            reply = mcp.handle_request({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            })["result"]
            self.assertFalse(reply["isError"], reply)
            return json.loads(reply["content"][0]["text"])

        opened = call("open_workbench", tab="sessions", session_id=oldest)
        self.assertEqual(opened["selected_session_id"], oldest)
        self.assertIn(oldest, [s["session_id"] for s in opened["sessions"]])
        snap = call("app_workbench_snapshot", session_id=oldest)
        self.assertIn(oldest, [s["session_id"] for s in snap["sessions"]])
        continued = call("continue_session", session_id=oldest, user_input="continue oldest")
        self.assertEqual(continued["turn"], 2)

    def test_cli_rejects_list_with_execution_and_preserves_template_flow_name(self):
        flow_id = self.save_flow("cli_guard", flow(model("one")))
        adapter = CaptureAdapter("ok")
        runtime = self.runtime(adapter)
        started = runtime.start_session(flow_id, "first")
        adapter.prompts.clear()
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = run_cli(
                ["--db", str(self.db), "--registry", str(self.registry.path),
                 "--list-threads", "--v3-continue", started["session_id"], "--prompt", "conflict"],
                adapter_registry=adapter,
            )
        self.assertNotEqual(code, 0)
        self.assertEqual(adapter.prompts, [])

        thread_id = self.store.create_thread("Template name")["thread_id"]
        expected_name = self.store.get_template("direct_sol")["name"]
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = run_cli(
                ["--db", str(self.db), "--registry", str(self.registry.path),
                 "--template", "direct_sol", "--thread", thread_id, "--prompt", "via template"],
                adapter_registry=adapter,
            )
        self.assertEqual(code, 0, err.getvalue())
        entries = self.entries(thread_id)
        self.assertEqual(entries[0]["flow_id"], "direct_sol")
        self.assertEqual(entries[0]["flow_name"], expected_name)


if __name__ == "__main__":
    unittest.main()
