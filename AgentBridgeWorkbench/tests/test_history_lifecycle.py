"""Synthetic client lifecycle, memory provenance, and explicit purge. No real client data."""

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

import test_history_sync as logs
from test_shared_threads import CaptureAdapter, flow, model
from scripts.history_sync import sync_once
from workbench.history_bridge import history_tool
from workbench.history_center import center_request
from workbench.history_reader import History
from workbench.memory_context import context_request, resolve_selection
from workbench.project_handoff import handoff
from workbench.project_memory import extract_memories, list_memories, review_memory, context_history
from workbench.project_resume import get_project_context
from workbench.projects import save_project
from workbench.server import create_server
from workbench.storage import ConflictError
from workbench.session_runtime import SessionExecutionError


CID = "codex:" + logs.CHAT
AGY = logs.CID
RULE = "Decision: use the isolated drawing folder"


class HistoryLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.folder = self.root / "drawing"
        self.folder.mkdir()
        self.gemini = self.root / ".gemini"
        self.codex = self.root / ".codex"
        self.db = self.root / "data" / "antigravity_history" / "history.sqlite3"
        self.app = logs.HistorySyncTests.transcript(self, "antigravity")
        self.app.write_bytes(logs.agy(0, RULE, "USER_INPUT"))
        self.native = self.gemini / "antigravity" / "conversations" / (logs.CHAT + ".db")
        self.native.parent.mkdir()
        self.native.touch()
        self.flag = self.gemini / "antigravity" / "annotations" / (logs.CHAT + ".pbtxt")
        self.flag.parent.mkdir()
        self.rollout = logs.HistorySyncTests.rollout(self)
        header = json.loads(self.rollout.read_bytes())
        header["payload"]["cwd"] = str(self.folder)
        self.rollout.write_bytes(logs.encode(header) + logs.codex(40, RULE + "\nTODO: unique document"))
        self.archive = self.codex / "archived_sessions" / self.rollout.name
        self.archive.parent.mkdir()
        self.db.parent.mkdir(parents=True)
        self.db.with_name("projects.json").write_text(json.dumps({"overrides": {AGY: ["drawing"]}}))
        self.adapter = CaptureAdapter("ok")
        self.server = self.enterContext(create_server(self.root / "workbench.sqlite3", port=0,
            registry_path=self.root / "registry.json", adapter_registry=self.adapter))
        self.store = self.server.store
        self.profile = save_project(self.server.runtime, dict(id="drawing", name="Drawing", workdir=str(self.folder)))
        self.sync()

    def sync(self, **kw):
        return sync_once(self.db, gemini_root=self.gemini, codex_root=self.codex, codex_since=logs.SINCE, **kw)

    def query(self, action, expected=200, **params):
        value, status = center_request(self.store, dict(action=action, **params))
        self.assertEqual(status, expected, value)
        return value

    def key(self, cid=CID, state="active"):
        page = self.query("list", state=state)
        row = next((r for r in page["rows"] if r["cid"] == cid), None)
        self.assertIsNotNone(row, page)
        return dict(cid=cid, revision=row["revision"], snapshot=page["snapshot"])

    def history(self, name="search_history", **args):
        return history_tool(self.store, name, args, self.server.redact)

    def confirm(self):
        extract_memories(self.db)
        for r in list_memories(self.db, status="pending")["rows"]:
            review_memory(self.db, action="confirm", **{k: r[k] for k in ("memory_id", "revision", "snapshot")})

    def test_codex_archive_restores_same_messages_and_invalidates_selection(self):
        self.confirm()
        preview = context_request(self.store, "drawing", {"action": "preview", "include_history": True})
        raw = next(r for r in preview["rows"] if r["layer"] == "history" and r["source"]["cid"] == CID)
        selection = dict(preview["selection"], items=[dict(key=raw["key"], revision=raw["revision"])])
        self.assertIn("unique document", str(resolve_selection(self.store, "drawing", selection)))
        old = self.key()
        self.rollout.rename(self.archive)
        self.sync()
        self.query("archive", 400, **old)
        self.assertEqual(self.history(host="codex")["total"], 0)
        self.assertEqual(self.history(scope="archived")["rows"][0]["cid"], CID)
        self.assertEqual(self.history("read_history", cid=CID, scope="archived")["visibility"], "archived")
        for name in ("read_history", "continue_history"):
            with self.assertRaises(ValueError):
                self.history(name, cid=CID)
        with self.assertRaises(ValueError):
            resolve_selection(self.store, "drawing", selection)
        self.assertFalse(list(context_history(self.db, "drawing", hosts=["codex"], raw=True)))
        data = get_project_context(self.store, {"workdir": str(self.folder), "source": "codex"}, self.server.redact)
        self.assertEqual(data["status"], "no_match")
        visible, = list_memories(self.db)["rows"]
        self.assertEqual((visible["cid"], visible["source_count"]), (AGY, 1))
        self.archive.rename(self.rollout)
        self.assertEqual(self.sync()["added_messages"], 0)
        self.assertEqual(self.history(host="codex")["total"], 1)
        self.assertEqual(self.key()["snapshot"], old["snapshot"])
        self.assertEqual(list_memories(self.db)["total"], 2)

    def test_codex_metadata_and_source_loss_with_unavailable_catalog(self):
        catalog = self.codex / "state_5.sqlite"
        with closing(sqlite3.connect(catalog)) as db, db:
            db.execute("CREATE TABLE threads (id TEXT,archived INTEGER)")
            db.execute("INSERT INTO threads VALUES (?,1)", (logs.CHAT,))
        self.sync()
        self.key(state="archived")
        self.rollout.unlink()
        self.sync()
        self.key(state="missing")
        lost = catalog.rename(self.codex / "offline.sqlite")
        self.sync()
        self.sync()
        self.key(state="missing")
        lost.rename(catalog)
        with closing(sqlite3.connect(catalog)) as db, db:
            db.execute("DELETE FROM threads")
        self.sync()
        self.key(state="trash")

    def test_antigravity_annotations_are_not_titles_and_survive_reconnection(self):
        self.flag.write_text('title: "archived: true"\npinned: true\n', encoding="utf-8")
        self.sync()
        self.key(AGY)
        self.flag.write_text("archived: true\n", encoding="utf-8")
        before = self.flag.stat().st_mtime_ns
        self.sync()
        self.key(AGY, "archived")
        self.assertEqual(self.flag.stat().st_mtime_ns, before)
        self.flag.write_text("archived: \n", encoding="utf-8")
        self.assertTrue(self.sync()["issues"])
        self.key(AGY, "missing")
        self.flag.write_text("archived: false\n", encoding="utf-8")
        self.sync()
        self.key(AGY)
        self.native.unlink()  # Residual logs are not proof that the chat still exists.
        self.sync()
        self.key(AGY, "trash")
        self.assertEqual(self.history(host="antigravity")["total"], 0)
        self.native.touch()
        self.sync()
        self.key(AGY)

    def test_stale_rollout_does_not_revive_removed_client_entry(self):
        catalog = self.codex / "state_5.sqlite"
        with closing(sqlite3.connect(catalog)) as db, db:
            db.execute("CREATE TABLE threads (id TEXT,archived INTEGER,deleted INTEGER)")
            db.execute("INSERT INTO threads VALUES (?,0,0)", (logs.CHAT,))
        self.sync()
        with closing(sqlite3.connect(catalog)) as db, db:
            db.execute("DELETE FROM threads")
        self.sync()
        self.key(state="missing")
        self.sync()
        self.key(state="trash")
        with closing(sqlite3.connect(catalog)) as db, db:
            db.execute("INSERT INTO threads VALUES (?,0,1)", (logs.CHAT,))
        logs.append(self.rollout, logs.codex(41, "stale text"))
        self.sync()
        key = self.key(state="trash")
        self.assertEqual(self.query("inspect", **key)["impact"]["messages"], 1)
        with closing(sqlite3.connect(catalog)) as db, db:
            db.execute("UPDATE threads SET deleted=0")
        self.sync()
        self.assertEqual(self.query("inspect", **self.key())["impact"]["messages"], 2)

    def test_codex_incomplete_move_hides_duplicate_and_disabled_source_does_not_count(self):
        self.archive.write_bytes(self.rollout.read_bytes())
        self.sync()
        self.key(state="missing")
        self.rollout.unlink()
        self.sync()
        self.key(state="archived")
        self.archive.unlink()
        self.sync(import_codex=False)
        self.sync(import_codex=False)
        self.key(state="archived")

    def test_log_only_misses_and_disconnected_root_are_distinct(self):
        key = self.key()
        offline = self.codex.rename(self.root / "offline")
        for _ in range(3):
            self.sync()
        self.key(state="missing")
        self.assertEqual(self.history(host="codex")["total"], 0)
        offline.rename(self.codex)
        self.sync()
        self.key()
        self.rollout.unlink()
        self.sync()
        self.key(state="missing")
        self.sync()
        trash = self.key(state="trash")
        self.assertEqual(trash["snapshot"], key["snapshot"])
        self.query("restore", **trash)
        self.sync()
        self.key()
        self.query("follow", **self.key())
        self.key(state="trash")

    def test_temporary_missing_transcript_keeps_data_and_never_trashes_real_client_file(self):
        original = self.app.rename(self.app.with_suffix(".bak"))
        for _ in range(3):
            self.sync()
        self.key(AGY, "missing")
        original.rename(self.app)
        self.sync()
        self.key(AGY)

    def test_manual_actions_do_not_write_back_and_refresh_when_impact_changes(self):
        before = self.rollout.read_bytes()
        self.confirm()
        old = self.key()
        self.query("archive", **old)
        self.sync()
        self.key(state="archived")
        self.assertEqual(self.rollout.read_bytes(), before)
        self.query("trash", 400, **old)
        self.query("restore", **self.key(state="archived"))
        self.query("trash", **self.key())
        key = self.key(state="trash")
        impact = self.query("inspect", **key)["impact"]
        self.query("purge", 400, **key, impact=impact, confirm="yes")
        self.query("purge", 400, **key, impact={}, confirm="永久删除")
        logs.append(self.rollout, logs.codex(41, "new message"))
        self.sync()
        self.query("purge", 400, **key, impact=impact, confirm="永久删除")
        self.assertEqual(self.query("inspect", **self.key(state="trash"))["impact"]["messages"], 2)

    def test_purge_preserves_other_evidence_and_removes_fts_packets_and_resync(self):
        self.confirm()
        anchor = self.history("continue_history", cid=CID, action="create")
        thread = anchor["thread_id"]
        p = dict(cid=CID, line=anchor["reference"]["line"], target="Codex", snapshot=anchor["snapshot"])
        preview = handoff(self.server, self.profile, dict(p, action="preview"))
        packet = handoff(self.server, self.profile, dict(p, action="create", preview_id=preview["preview_id"]))
        self.assertIn("unique document", str(self.server.runtime._thread_context(thread)))
        self.query("trash", **self.key())
        key = self.key(state="trash")
        impact = self.query("inspect", **key)["impact"]
        self.assertEqual(impact, dict(messages=1, memories=2, exclusive=1, shared=1, handoffs=1))
        self.assertNotIn("unique document", str(self.store.get_thread(thread)))
        self.assertNotIn("unique document", str(self.store.get_thread(packet["thread_id"])))
        self.assertFalse(self.server.runtime._thread_context(thread))
        self.assertEqual(list_memories(self.db)["total"], 1)
        self.assertEqual(list_memories(self.db, management=True)["total"], 1)
        self.assertEqual(list_memories(self.db, management=True, cid=CID)["total"], 0)
        self.assertNotIn(CID, str(list_memories(self.db, management=True)["rows"]))
        notes = list_memories(self.db, management=True, include_inactive=True)["rows"]
        self.assertEqual(sorted(x["active_count"] for x in notes), [0, 1])
        self.query("restore", **key)
        self.assertIn("unique document", str(self.store.get_thread(thread)))
        self.query("trash", **self.key())
        key = self.key(state="trash")
        old_mid = self.query("read", **key)["messages"][0]["mid"]
        self.query("purge", **key, impact=impact, confirm="永久删除")
        self.assertTrue(self.rollout.exists())
        for _ in range(2):
            self.sync()
            self.confirm()
        with closing(sqlite3.connect(self.db)) as db, db:
            for table in ("messages", "sessions", "projects", "history_cursors", "history_state", "project_memory_cursors"):
                self.assertFalse(db.execute(f"SELECT 1 FROM {table} WHERE cid=?", (CID,)).fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM message_fts WHERE message_fts MATCH 'unique'").fetchone())
            db.execute("INSERT INTO message_fts(message_fts,rank) VALUES('integrity-check',1)")
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
        self.assertTrue(self.store.get_thread(thread))
        self.assertNotIn("history_reference", self.store.get_thread(thread))
        self.assertNotIn("handoff", self.store.get_thread(packet["thread_id"]))
        self.assertEqual(list_memories(self.db, management=True)["total"], 1)
        logs.append(self.app, logs.agy(2, "Decision: updated project"))
        self.sync()
        self.confirm()
        with closing(History(self.db)) as index:
            self.assertGreater(index.messages(AGY)[-1]["mid"], old_mid)
        self.assertTrue(all(n["memory_id"] != max(r["memory_id"] for r in notes)
                            for n in list_memories(self.db)["rows"] if "updated" in n["text"]))

    def test_new_native_delete_takes_precedence_over_restored_archive(self):
        self.flag.write_text("archived: true\n")
        self.sync()
        self.query("restore", **self.key(AGY, "archived"))
        self.sync()
        self.key(AGY)
        self.native.unlink()
        self.sync()
        self.key(AGY, "trash")

    def test_old_nested_handoff_and_gate_remain_protected(self):
        tid = self.history("continue_history", cid=CID, action="create")["thread_id"]
        ref = self.store.get_thread(tid)["history_reference"]
        original = ref["excerpts"]
        p = dict(cid=CID, line=ref["line"], snapshot=ref["snapshot"], target="Codex")
        preview = handoff(self.server, self.profile, dict(p, action="preview"))
        tid = handoff(self.server, self.profile, dict(p, action="create", preview_id=preview["preview_id"]))["thread_id"]
        for _ in range(2):
            p = dict(thread_id=tid, target="Codex")
            preview = handoff(self.server, self.profile, dict(p, action="preview"))
            out = handoff(self.server, self.profile, dict(p, action="create", preview_id=preview["preview_id"]))
            tid = out["thread_id"]
            with self.store._lock, self.store._conn as db:
                packet = json.loads(db.execute("SELECT record FROM project_handoffs WHERE id=?", (tid,)).fetchone()[0])
                packet.pop("source_tracking")
                packet["citations"] = [ref for ref in packet["citations"] if ref.get("thread_id")]
                packet["sources"] = []
                db.execute("UPDATE project_handoffs SET record=? WHERE id=?", (json.dumps(packet), tid))
        self.assertIn("handoff", self.store.get_thread(tid))
        self.query("archive", **self.key())
        self.assertNotIn("handoff", self.store.get_thread(tid))
        self.assertEqual(self.query("inspect", **self.key(state="archived"))["impact"]["handoffs"], 3)
        with self.assertRaises(ConflictError):
            self.server.runtime._check_reference_sources({"metadata": {"thread_context": original}})

    def test_archive_between_nodes_blocks_next_external_call(self):
        tid = self.history("continue_history", cid=CID, action="create")["thread_id"]

        def archive_now(node):
            self.query("archive", **self.key())
            return "ok"

        self.adapter.output = archive_now
        with self.assertRaisesRegex(SessionExecutionError, "归档"):
            self.server.runtime.start_session(flow(model("one"), model("two")), "work", thread_id=tid)
        self.assertEqual([p[0] for p in self.adapter.prompts], ["one"])

    def test_gate_cannot_inject_frozen_hidden_sources_but_can_be_rejected(self):
        thread = self.history("continue_history", cid=CID, action="create")["thread_id"]
        runtime = self.server.runtime
        workflow = flow({"kind": "human_gate", "prompt": "continue?"}, model("test"))
        result = runtime.start_session(workflow, "test", thread_id=thread)
        self.query("archive", **self.key())
        args = dict(session_id=result["session_id"], checkpoint_id=result["checkpoint_id"])
        with self.assertRaises(ConflictError):
            runtime.resume_session(**args, decision="approve")
        self.assertEqual(self.adapter.prompts, [])
        runtime.resume_session(**args, decision="reject")
        self.assertEqual(self.adapter.prompts, [])
