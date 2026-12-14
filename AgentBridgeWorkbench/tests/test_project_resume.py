"""Directory-scoped cross-client resumption through the real MCP dispatcher."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp_server import GlobalMCPServer
from scripts.history_store import APP_ID, SCHEMA
from workbench.projects import save_project
from workbench.registry_sync import SharedRegistryBridge
from workbench.session_runtime import SessionRuntime
from workbench.storage import WorkbenchStore


TOOL = "get_project_context"
AGY = "antigravity:one"
CLI = "antigravity-cli:two"
CODEX = "codex:three"


class ProjectResumeTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.folder, self.other = root / "a" / "plots", root / "b" / "plots"
        for folder in (self.folder, self.other):
            folder.mkdir(parents=True)
        self.history = root / "data" / "antigravity_history" / "history.sqlite3"
        registry = SharedRegistryBridge(root / "registry.json")
        self.store = self.enterContext(closing(WorkbenchStore(root / "workbench.sqlite3", registry=registry)))
        runner = Mock(side_effect=AssertionError("Context lookup must never call a model"))
        self.addCleanup(runner.assert_not_called)
        runtime = SessionRuntime(self.store, registry, model_runner=runner)
        self.server = self.enterContext(closing(GlobalMCPServer(runtime, registry)))
        self.initialize("Codex Desktop")

    def index(self, *chats):
        self.history.parent.mkdir(parents=True)
        with closing(sqlite3.connect(self.history)) as db, db:
            db.execute(f"PRAGMA application_id={APP_ID}")
            db.executescript(SCHEMA)
            db.execute("INSERT INTO snapshot VALUES ('2026-12-01T00:00:00Z','{}')")
            for n, (cid, paths, body) in enumerate(chats):
                host, title = cid.split(":")
                directories = json.dumps([p.as_posix() for p in paths])
                db.execute("INSERT INTO sessions VALUES (?,?,?,'','',?,'plots','workspace','local')",
                           (cid, host, title, directories))
                db.execute("INSERT INTO projects VALUES ('plots',?)", (cid,))
                db.execute("INSERT INTO messages VALUES (NULL,?,7,1,?,'user','DONE','',?,0,0)",
                           (cid, f"2026-12-01T00:00:{n:02}Z", body))
            db.execute("INSERT INTO message_fts(message_fts) VALUES ('rebuild')")

    def rpc(self, method, **params):
        return self.server.handle_request(dict(jsonrpc="2.0", id=1, method=method, params=params))

    def initialize(self, name):
        reply = self.rpc("initialize", protocolVersion="2024-11-05", clientInfo={"name": name})
        self.assertIn("result", reply)
        tools = {t["name"]: t for t in self.rpc("tools/list")["result"]["tools"]}
        self.assertTrue(tools[TOOL]["annotations"]["readOnlyHint"])

    def lookup(self, expected="ready", **args):
        reply = self.rpc("tools/call", name=TOOL, arguments={"workdir": str(self.folder), **args})
        if expected == "error":
            if "error" in reply:
                self.assertEqual(reply["error"]["code"], -32602, reply)
            else:
                self.assertTrue(reply["result"]["isError"], reply)
            return
        self.assertIn("result", reply)
        result = reply["result"]
        self.assertFalse(result["isError"], result)
        data = result["structuredContent"]
        self.assertEqual(data["status"], expected, data)
        return data

    def test_missing_index_and_invalid_inputs_do_not_create_data(self):
        self.lookup("no_index")
        for args in ({"workdir": "."}, {"workdir": str(self.folder / "missing")},
                     {"action": "create"}, {"source": "unknown"}, {"offset": -1}):
            with self.subTest(args=args):
                self.lookup("error", **args)
        self.assertFalse(self.history.exists())

    def test_unregistered_exact_path_only_and_no_side_effects(self):
        self.index((AGY, [self.folder], "expected text"), (CLI, [self.other], "wrong folder"),
                   ("antigravity:unbound", [], "missing directory"))
        before = self.store._conn.total_changes, self.history.stat().st_mtime_ns
        data = self.lookup()
        self.assertIsNone(data["project"])
        ref = data["reference"]
        self.assertEqual((ref["cid"], ref["line"]), (AGY, 7))
        self.assertIn("expected text", "\n".join(ref["excerpts"]))
        self.assertNotIn("wrong folder", json.dumps(data))
        self.assertNotIn("missing directory", json.dumps(data))
        self.lookup("error", cid=CLI, snapshot=data["snapshot"])
        self.lookup("error", cid="antigravity:unknown")
        self.assertEqual(before, (self.store._conn.total_changes, self.history.stat().st_mtime_ns))
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_direction_defaults_to_other_client_and_can_be_overridden(self):
        self.index((CLI, [self.folder], "CLI history"), (CODEX, [self.folder], "Codex history"))
        self.assertEqual(self.lookup()["reference"]["cid"], CLI)
        self.assertEqual(self.lookup(source="antigravity-cli")["reference"]["cid"], CLI)
        self.assertEqual(self.lookup(source="codex")["reference"]["cid"], CODEX)
        self.lookup("choose", source="any")
        self.initialize("Antigravity")
        self.assertEqual(self.lookup()["reference"]["cid"], CODEX)
        self.assertEqual(self.lookup(source="antigravity")["reference"]["cid"], CLI)

    def test_choice_never_uses_only_the_first_page_or_returns_bodies(self):
        self.index((AGY, [self.folder], "private contour"), (CLI, [self.folder], "private scatter"))
        first = self.lookup("choose", limit=1)
        self.assertEqual((first["total"], first["next_offset"]), (2, 1))
        self.assertNotIn("private", json.dumps(first))
        second = self.lookup("choose", limit=1, offset=1, snapshot=first["snapshot"])
        self.assertIsNone(second["next_offset"])
        choices = first["candidates"] + second["candidates"]
        self.assertEqual({item["cid"] for item in choices}, {AGY, CLI})
        self.assertTrue(all({"title", "host"} <= item.keys() for item in choices))
        self.assertEqual(self.lookup(cid=AGY, snapshot=first["snapshot"])["reference"]["cid"], AGY)
        self.lookup("error", cid=AGY, snapshot="stale")
        self.assertEqual(self.lookup(query="scatter")["reference"]["cid"], CLI)
        self.lookup("no_match", query="absent")

    def test_multi_root_chat_requires_a_choice_even_when_unique(self):
        self.index((AGY, [self.folder, self.other], "multi-root details"))
        data = self.lookup("choose")
        self.assertNotIn("multi-root details", json.dumps(data))
        self.lookup("error", cid=AGY)
        self.assertEqual(self.lookup(cid=AGY, snapshot=data["snapshot"])["reference"]["cid"], AGY)

    def test_registered_memory_is_current_read_only_and_isolated(self):
        from workbench.context_notes import change_note
        from workbench.project_memory import extract_memories
        self.index((AGY, [self.folder], "Decision: shared wording\nTODO: finish drawing\nTODO: pending"),
                   (CLI, [self.other], "Decision: shared wording"))
        extract_memories(self.history)
        with closing(sqlite3.connect(self.history)) as db, db:
            db.execute("UPDATE project_memories SET status='confirmed' WHERE text NOT LIKE '%pending%'")
            db.execute("UPDATE project_memories SET text='other folder edit' WHERE kind='decision'")
        save_project(self.server.runtime, dict(id="fig", name="Figures", history_project="plots",
                                               workdir=str(self.folder), decisions="Use SVG"))
        self.assertFalse(self.store._conn.execute("SELECT 1 FROM sqlite_master WHERE name='context_notes'").fetchone())
        self.lookup()
        self.assertFalse(self.store._conn.execute("SELECT 1 FROM sqlite_master WHERE name='context_notes'").fetchone())
        for text, options in (("check labels", {}), ("format=png", {}), ("format=jpeg", {}),
                              ("expired", {"expires_at": "2020-01-01T00:00:00Z"})):
            change_note(self.store, "fig", dict(action="save", layer="state", text=text, **options))
        before = self.store._conn.total_changes
        data = self.lookup()["memory"]
        self.assertEqual(self.store._conn.total_changes, before)
        self.assertEqual(data["conflicts_excluded"], 2)
        self.assertEqual({m["text"] for m in data["items"]}, {"Use SVG", "check labels", "TODO: finish drawing"})

    def test_keyword_at_an_earlier_line_and_updated_handoff(self):
        self.index((AGY, [self.folder], "old keyword"))
        save_project(self.server.runtime, dict(id="fig", name="Figures", workdir=str(self.folder)))
        first = self.lookup()
        pointer = self.store.create_thread("test", project_id="fig", workdir=str(self.folder))["thread_id"]
        packet = {"workdir": str(self.folder), "citations": [first["reference"]], "summary": "stale summary"}
        with self.store._conn as db:
            db.execute("INSERT INTO project_handoffs VALUES (?,?,?,?,?)",
                       (pointer, "fig", "Codex", "2026-12-01", json.dumps(packet)))
        with closing(sqlite3.connect(self.history)) as db, db:
            db.execute("INSERT INTO messages VALUES (NULL,?,12,2,?,'assistant','DONE','',?,0,0)",
                       (AGY, "2026-12-01T00:01:00Z", "newest message"))
        data = self.lookup(query="keyword", snapshot=first["snapshot"])
        self.assertEqual(data["handoff"]["thread_id"], pointer)
        self.assertEqual(data["conversation"]["match_line"], 7)
        self.assertEqual(data["reference"]["line"], 12)
        self.assertNotIn("stale summary", json.dumps(data))
        nested = self.folder / "another"
        (nested / ".git").mkdir(parents=True)
        self.assertIsNone(self.lookup("no_match", workdir=str(nested))["project"])

    def test_only_registered_root_can_supply_history_to_subdirectory(self):
        self.index((AGY, [self.folder], "project context"), (CLI, [self.other], "unrelated"))
        child = self.folder / "build"
        child.mkdir()
        self.lookup("no_match", workdir=str(child))
        save_project(self.server.runtime, dict(id="figures", name="Figures", history_project="plots",
                                               workdir=str(self.folder), next_step="Inspect the SVG"))
        data = self.lookup(workdir=str(child))
        self.assertEqual(data["project"]["id"], "figures")
        self.assertEqual(data["reference"]["cid"], AGY)
        self.assertIn("Inspect the SVG", json.dumps(data))
        self.assertNotIn("unrelated", json.dumps(data))
        self.assertIsNone(self.lookup(workdir=str(self.other))["project"])
