"""Versioned context selection uses a disposable project and local history only."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.history_store import APP_ID, SCHEMA
from workbench.history_api import history_path
from workbench.memory_context import context_request, project_references, resolve_selection
from workbench.project_memory import extract_memories, list_memories, review_memory
from workbench.storage import WorkbenchStore


STAMP = "2026-12-10T10:00:00Z"
FLOW = {"format_version": 3, "nodes": [{"type": "model", "config": {}}]}


def ref(row):
    return {k: row[k] for k in ("key", "revision")}


def pick(preview, *rows):
    return dict(preview["selection"], items=[ref(r) for r in rows])


class LayerTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, AGENTBRIDGE_CONTEXT_VECTORS=""))
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.store = self.enterContext(closing(WorkbenchStore(self.root / "wb.db", redactor=lambda x: x)))
        with self.store._conn as conn:
            for key in ("one", "two"):
                profile = dict(id=key, history_project=key + "-archive", revision=1, updated_at=STAMP)
                if key == "one":
                    profile.update(goal="完成回归验证", decisions="改用本地归档", progress="已做好准备", next_step="整理文献")
                conn.execute("INSERT INTO project_profiles VALUES(?,?,?)", (key, json.dumps(profile), str(self.root / key)))

    def call(self, action="preview", key_id="one", **kwargs):
        return context_request(self.store, key_id, dict(action=action, **kwargs))

    def save(self, text, layer="knowledge", **kwargs):
        return self.call("save", text=text, layer=layer, **kwargs)

    def resolve(self, selection):
        return resolve_selection(self.store, "one", selection)

    def history(self):
        self.db = history_path(self.store)
        self.db.parent.mkdir(parents=True)
        self.archive = self.enterContext(closing(sqlite3.connect(self.db)))
        with self.archive as conn:
            conn.executescript(SCHEMA)
            conn.execute(f"PRAGMA application_id={APP_ID}")
            conn.execute("INSERT INTO snapshot VALUES(?, '{}')", (STAMP,))
            for n, (host, project, body) in enumerate((
                ("antigravity", "one", "以后所有报告必须使用中文。"),
                ("codex", "one", "以后所有报告必须使用中文。"),
                ("codex", "one", "下一步核对所有报告。"),
                ("codex", "two", "所有报告包含其他项目机密。"),
                ("antigravity-cli", "one", "所有报告已截断。"),
            ), 1):
                cid = f"{host}:{n}"
                conn.execute("INSERT INTO sessions VALUES(?,?,?,'','','[]',?,'','')", (cid, host, "Test", project))
                conn.execute("INSERT INTO projects VALUES(?,?)", (project + "-archive", cid))
                conn.execute("INSERT INTO messages VALUES(?,?,1,1,?,'user','DONE','',?,0,?)",
                             (n, cid, STAMP, body, int(n == 5)))
            conn.execute("INSERT INTO message_fts(message_fts) VALUES('rebuild')")
        extract_memories(self.db)
        row, = list_memories(self.db, kind="requirement", status="pending")["rows"]
        self.confirmed = review_memory(self.db, memory_id=row["memory_id"], revision=row["revision"],
                                       snapshot=row["snapshot"], action="confirm", text="所有报告使用中文正文。")

    def test_layers_are_scoped_opt_in_only_and_never_fill_empty_places(self):
        self.history()
        self.save("统一使用中文", "global", pinned=True)
        self.save("项目独有材料")
        result = self.call(include_history=True, user_input="旧版验证")
        self.assertEqual({r["layer"] for r in result["rows"]}, {"global", "knowledge", "decision", "state"})
        self.assertEqual(len(self.resolve(result["selection"])), 2)
        raw = self.call(include_history=True)
        self.assertIn("history", [r["layer"] for r in raw["rows"]])
        self.assertTrue(all(not r["selected"] for r in raw["rows"] if r["layer"] == "history"))
        self.assertNotIn("其他项目机密", str(raw))
        self.assertIn("已截断", str(raw["notices"]))
        self.assertEqual([r["text"] for r in self.call(key_id="two")["rows"]], ["统一使用中文"])
        self.assertEqual(project_references(self.store, FLOW, None, "中文", project_id="one"), {})
        inactive = project_references(self.store, FLOW, "one-archive", "木星卫星")
        self.assertEqual((inactive["memory_count"], inactive["memory_total"]), (0, 1))
        self.assertNotIn("项目独有材料", str(inactive))

    def test_edit_expire_replace_retire_and_stale_references(self):
        note = self.save("绘图使用宋体", pinned=True)
        first = self.call()["selection"]
        self.assertIn(note["text"], self.resolve(first)[0])
        expired = self.save("绘图使用黑体", expires_at=STAMP, **ref(note))
        self.assertEqual(expired["status"], "expired")
        self.assertFalse(self.call()["selection"]["items"])
        with self.assertRaises(ValueError):
            self.resolve(first)
        with self.assertRaises(ValueError):
            self.resolve(pick(self.call(), expired))
        with self.assertRaises(ValueError):
            self.save("不能替代其他项目", key_id="two", supersedes=ref(expired))
        restored = self.save("绘图使用黑体", expires_at="", **ref(expired))
        new = self.save("绘图使用楷体", supersedes=ref(restored))
        states = {r["key"]: r["status"] for r in self.call()["rows"]}
        self.assertEqual(states[restored["key"]], "superseded")
        self.assertEqual(self.call("retire", **ref(new))["status"], "retired")
        with self.assertRaises(ValueError):
            self.call("retire", **ref(new))

    def test_conflicts_atomic_replacement_and_budget(self):
        a = self.save("默认使用中文", "global", pinned=True)
        b = self.save("使用英文回答", pinned=True)
        page = self.call()
        self.assertFalse(page["selection"]["items"])
        self.assertFalse(self.call(query="中文")["selection"]["items"])
        self.assertEqual(len(self.call(query="中文")["rows"]), 2)
        self.assertIn(a["key"], next(r for r in page["rows"] if r["key"] == b["key"])["conflicts"])
        with self.assertRaisesRegex(ValueError, "冲突"):
            self.resolve(pick(page, a, b))
        self.assertIn("中文", self.resolve(pick(page, a))[0])
        self.call("retire", **ref(b))
        page = self.call()
        cost = page["selected_chars"]
        self.assertGreater(page["estimated_tokens"], 0)
        self.assertTrue(self.call(budget_chars=cost)["selection"]["items"])
        over = self.call(budget_chars=cost-1)
        self.assertFalse(over["selection"]["items"])
        self.assertIn("未截断", str(over["notices"]))
        with self.assertRaisesRegex(ValueError, "预算"):
            self.resolve(pick(over, a))

    def test_confirmed_and_raw_filters_recheck_anchor_membership_and_source(self):
        self.history()
        page = self.call(query="所有报告", include_history=True, hosts=["codex"],
                         since="2026-12-10", until="2026-12-10")
        self.assertEqual(len(page["rows"]), 3)
        self.assertTrue(all(r["source"]["host"] == "codex" for r in page["rows"]))
        note, = [r for r in page["rows"] if r["selected"]]
        self.assertIn("中文正文", note["text"])
        self.assertIn("必须使用中文", self.call("read", **ref(note))["text"])
        source, = [r for r in page["rows"] if r["layer"] == "history" and r["source"]["cid"] == "codex:2"]
        selection = pick(page, note, source)
        self.assertEqual(len(self.resolve(selection)), 2)
        earlier = self.call(query="所有报告", include_history=True, hosts=["antigravity"])
        first = next(r for r in earlier["rows"] if r["layer"] == "history")
        self.assertEqual(len(self.resolve(pick(page, first, note))), 2)
        self.assertEqual(len(self.call(query="所有报告", since="2026-12-11", include_history=True)["rows"]), 0)
        with self.archive:
            self.archive.execute("DELETE FROM projects WHERE cid='codex:2'")
        with self.assertRaises(ValueError):
            self.resolve(selection)
        with self.assertRaises(ValueError):
            self.call("read", **ref(note))
        current = self.call(query="所有报告", hosts=["antigravity", "codex"])["selection"]
        self.assertIn("antigravity", self.resolve(current)[0])
        with self.archive:
            self.archive.execute("UPDATE snapshot SET built_utc='new'")
        with self.assertRaises(ValueError):
            self.resolve(current)

    def test_immutable_selection_rejects_spoofed_text_reuse_or_disabled_nodes(self):
        row = self.save("保持代理连接", pinned=True)
        page = self.call()
        selection = pick(page, row)
        for bad in (dict(selection, project_id="two"), dict(selection, project_revision=2),
                    dict(selection, items=[dict(ref(row), text="替换原文")]), pick(page, row, row),
                    dict(selection, budget_chars=True)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.resolve(bad)
        with self.assertRaises(ValueError):
            resolve_selection(self.store, "two", dict(selection, project_id="two"))
        with self.assertRaises(ValueError):
            project_references(self.store, FLOW, "two-archive", "资料", project_id="one")
        disabled = dict(FLOW, nodes=[{"type": "model", "config": {"include_thread_context": False}}])
        with self.assertRaises(ValueError):
            project_references(self.store, disabled, None, "资料", selection=selection, project_id="one")
        result = project_references(self.store, FLOW, None, "资料", selection=selection, project_id="one")
        self.assertEqual(result["memory_count"], 1)
        self.assertIn("reference only", result["memory_references"][0])
        self.assertNotIn("归档", str(result))

    def test_semantic_and_local_word_vector_matching(self):
        self.save("断开连接后暂停任务")
        page = self.call(query="timeout")
        self.assertIn("概念相似度", page["rows"][0]["reason"])
        self.save("canyon")
        self.assertFalse(self.call(query="gorge")["rows"])
        path = self.root / "vectors.json"
        path.write_text(json.dumps({"gorge": [1, 0], "canyon": [1, 0.1]}), encoding="utf-8")
        with patch.dict(os.environ, AGENTBRIDGE_CONTEXT_VECTORS=str(path)):
            row, = self.call(query="gorge")["rows"]
            self.assertIn("词向量", row["reason"])
            self.assertTrue(row["selected"])

    def test_input_validation_and_raw_limit(self):
        self.history()
        for data in ({"hosts": "codex"}, {"hosts": ["x"]}, {"budget_chars": 0},
                     {"until": "invalid"}, {"since": "2026-01-01", "until": "2000-01-01"},
                     {"include_history": "true"}, {"query": None}, {"query": "abc\0"}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                self.call(**data)
        with self.assertRaises(ValueError):
            self.save("密码=abc")
        with self.assertRaises(ValueError):
            self.save("原文", "history")
        result = self.call(include_history=True, history_limit=1)
        self.assertEqual(sum(r["layer"] == "history" for r in result["rows"]), 1)
        self.assertIn("原文匹配 3 条", str(result["notices"]))
