"""Hand-written context notes, isolated by project unless explicitly global."""

from datetime import datetime, timezone
from uuid import uuid4

from .context_rank import instant
from .project_memory import _RISK, MAX_TEXT

_LAYERS = ("global", "knowledge", "decision", "state")
_SCHEMA = """CREATE TABLE IF NOT EXISTS context_notes (
    key TEXT PRIMARY KEY, scope TEXT NOT NULL, layer TEXT NOT NULL, text TEXT NOT NULL,
    pinned INTEGER NOT NULL, expires_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active',
    revision INTEGER NOT NULL DEFAULT 1, updated_at TEXT NOT NULL,
    superseded_by TEXT REFERENCES context_notes(key))"""


def identity(item):
    if not isinstance(item, dict) or set(item) != {"key", "revision"} or not isinstance(item["key"], str) or (
            not item["key"] or type(item["revision"]) is not int or item["revision"] < 1):
        raise ValueError("请提供正确的条目和版本。")
    return item["key"], item["revision"]


def _public(row, now):
    item = dict(row)
    item.pop("scope")
    item["pinned"] = bool(item["pinned"])
    item["editable"] = item["status"] == "active"
    if item["editable"] and item["expires_at"] and instant(item["expires_at"]) <= now:
        item["status"] = "expired"
    return item


def notes(store, project_id):
    now = datetime.now(timezone.utc)
    with store._lock:
        conn = store._conn
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='context_notes'").fetchone():
            return []
        return [_public(row, now) for row in conn.execute(
            "SELECT * FROM context_notes WHERE scope IN ('',?) ORDER BY updated_at DESC,key", (project_id,))]


def _current(conn, project_id, request):
    key, rev = identity(request)
    row = conn.execute(
        "SELECT * FROM context_notes WHERE key=? AND scope IN ('',?) AND status='active'", (key, project_id)
    ).fetchone()
    if not row or rev != row["revision"]:
        raise ValueError("该记忆已更新、已停用或不属于此项目，请刷新。")
    return dict(row)


def change_note(store, project_id, data):
    retire = data["action"] == "retire"
    allowed = {"action", "key", "revision"}
    if not retire:
        allowed.update(("layer", "text", "pinned", "expires_at", "supersedes"))
    if data.keys() - allowed or ("key" in data) != ("revision" in data) or (retire and "key" not in data):
        raise ValueError("请检查手工记忆字段和版本。")
    with store._lock, store._conn as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(_SCHEMA)
        now = datetime.now(timezone.utc)
        stamp = now.isoformat(timespec="microseconds")
        before = _current(conn, project_id, {k: data[k] for k in ("key", "revision")}) if "key" in data else {}
        key = before.get("key") or "note:" + uuid4().hex
        if retire:
            conn.execute("UPDATE context_notes SET status='retired',revision=revision+1,updated_at=? WHERE key=?",
                         (stamp, key))
        else:
            values = {**before, **data}
            layer, text = values.get("layer"), values.get("text")
            if layer not in _LAYERS or before and layer != before["layer"]:
                raise ValueError("手工记忆需要指定层级，已有条目不可跨层移动。")
            if (not isinstance(text, str) or not 1 <= len(text.strip()) <= MAX_TEXT
                    or len(text.splitlines()) > 1 or _RISK.search(text)):
                raise ValueError(f"请填写 1 至 {MAX_TEXT} 个字符的单行记忆，并移除敏感内容、指令覆盖或代码。")
            if "pinned" in data and type(data["pinned"]) is not bool:
                raise ValueError("置顶设置需要布尔值。")
            pinned = values.get("pinned", False)
            expiry = values.get("expires_at", "")
            if expiry != "":
                expiry = instant(expiry).isoformat()
            scope = "" if layer == "global" else project_id
            old = _current(conn, project_id, data["supersedes"]) if "supersedes" in data else None
            if old and (old["key"] == key or old["layer"] != layer or old["scope"] != scope):
                raise ValueError("只能替换同一范围、同层级的另一条手工记忆。")
            if old and expiry and instant(expiry) <= now:
                raise ValueError("不能用已过期的记忆替换旧条目。")
            duplicate = conn.execute("""
                SELECT 1 FROM context_notes WHERE scope=? AND layer=? AND text=? AND status='active'
                AND key NOT IN (?,?) AND (expires_at='' OR julianday(expires_at)>julianday(?))
            """, (scope, layer, text.strip(), key, old["key"] if old else "", stamp)).fetchone()
            if duplicate:
                raise ValueError("已有相同记忆，请编辑原条目。")
            if before:
                conn.execute("""UPDATE context_notes SET text=?,pinned=?,expires_at=?,updated_at=?,
                                revision=revision+1 WHERE key=?""", (text.strip(), pinned, expiry, stamp, key))
            else:
                conn.execute("""INSERT INTO context_notes(key,scope,layer,text,pinned,expires_at,updated_at)
                                VALUES(?,?,?,?,?,?,?)""", (key, scope, layer, text.strip(), pinned, expiry, stamp))
            if old:
                conn.execute("""UPDATE context_notes SET status='superseded',superseded_by=?,updated_at=?,
                                revision=revision+1 WHERE key=?""", (key, stamp, old["key"]))
        return _public(conn.execute("SELECT * FROM context_notes WHERE key=?", (key,)).fetchone(), now)
