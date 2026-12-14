"""Read-only access to a local AgentBridge history snapshot."""

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3

from .history_state import counts as state_counts, install_views

DEFAULT_DIR = Path(__file__).resolve().parents[1] / "data" / "antigravity_history"
DEFAULT_DB = DEFAULT_DIR / "history.sqlite3"
APP_ID = 0x41424832


def _excerpt(body, query):
    # Snippet only: messages() returns the complete visible dialogue.
    pos = body.lower().find(query.lower()) if query else 0
    start = max(0, pos - 35)
    end = start + max(145, len(query) + 70)
    text = " ".join(body[start:end].split())
    return ("…" if start else "") + text + ("…" if end < len(body) else "")


def visibility_filter(scope):
    # The standalone offline viewer can still inspect a temporarily unavailable
    # source. Automatic context, HTTP and MCP default to active sessions only.
    clauses = {"browse": "v.state IN ('active','missing')", "active": "v.state='active'",
               "archived": "v.state='archived'", "missing": "v.state='missing'", "trash": "v.state='trash'"}
    if scope not in clauses:
        raise ValueError("未知的会话范围。")
    return clauses[scope]


class History:
    def __init__(self, db=DEFAULT_DB):
        self.conn = sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True)
        self.conn.row_factory = sqlite3.Row
        try:
            self.conn.execute("PRAGMA trusted_schema=OFF")
            if self.conn.execute("PRAGMA application_id").fetchone()[0] != APP_ID:
                raise ValueError("目标文件不是 AgentBridge 历史库")
            install_views(self.conn)
            self.conn.execute("PRAGMA query_only=ON")
        except Exception:
            self.close()
            raise

    def close(self):
        self.conn.close()

    def projects(self, *, scope="active"):
        return [r[0] for r in self.conn.execute(
            "SELECT DISTINCT project FROM projects p JOIN history_visibility v USING(cid) WHERE "
            + visibility_filter(scope) + " ORDER BY project COLLATE NOCASE")]

    def messages(self, cid, *, scope="browse"):
        return [dict(r) for r in self.conn.execute(
            "SELECT m.* FROM messages m JOIN history_visibility v USING(cid) WHERE m.cid=? AND "
            + visibility_filter(scope) + " ORDER BY m.line", (cid,))]

    def summary(self):
        built, stats = self.conn.execute("SELECT built_utc, stats FROM snapshot").fetchone()
        counts = json.loads(stats)
        sync = counts.pop("sync", None)
        extra = {"visibility": state_counts(self.conn), "inactive_updated": self.conn.execute(
            "SELECT max(changed_at) FROM history_visibility WHERE state<>'active'").fetchone()[0]}
        if sync is not None:
            if sync["enabled"] and sync.get("checked_utc"):
                age = datetime.now(timezone.utc) - datetime.fromisoformat(sync["checked_utc"])
                if age.total_seconds() > sync["interval_s"] * 3 and sync["state"] == "active":
                    sync["state"] = "delayed"
            extra["sync"] = sync
        return {"built_utc": built, "counts": counts, **extra,
                "primary_projects": dict(self.conn.execute(
                    "SELECT project,count(*) FROM sessions JOIN active_history USING(cid) "
                    "GROUP BY project ORDER BY count(*) DESC, project"))}

    def search(self, query="", project="", host="", role="", limit=50, offset=0, *, redact=None, scope="browse"):
        if not (isinstance(limit, int) and limit > 0 and isinstance(offset, int) and offset >= 0):
            raise ValueError("分页参数无效")
        if "\x00" in query:
            raise ValueError("查询不能含空字符")
        # Treat quotes, %, _, OR and other punctuation as literal text.
        filters, params = [visibility_filter(scope)], []
        if project:
            filters.append("s.cid IN (SELECT cid FROM projects WHERE project=?)")
            params.append(project)
        if host:
            filters.append("s.host=?")
            params.append(host)
        if role:
            filters.append("m.role=?")
            params.append(role)
        if len(query) >= 3:
            filters.append("m.mid IN (SELECT rowid FROM message_fts WHERE message_fts MATCH ?)")
            params.append('"' + query.replace('"', '""') + '"')
        elif query:
            # FTS5 trigrams cannot match one or two characters.
            filters.append("instr(lower(m.body),lower(?))>0")
            params.append(query)
        sql = " FROM messages m JOIN sessions s USING(cid) JOIN history_visibility v USING(cid)"
        if filters:
            sql += " WHERE " + " AND ".join(filters)
        # With no phrase the reader presents one row per conversation.
        key = "m.mid" if query else "max(m.mid)"
        selection = f"SELECT {key} AS mid" + sql + ("" if query else " GROUP BY m.cid")
        total = self.conn.execute(f"SELECT count(*) FROM ({selection})", params).fetchone()[0]
        result = self.conn.execute(f"""
            SELECT m.mid, m.cid, s.host, s.title, s.project, s.basis, s.source, s.parent, m.line,
                   m.role, m.model, m.created_at, m.status, m.body, m.media_count, m.clipped,v.state AS visibility
            FROM ({selection}) hits JOIN messages m USING(mid) JOIN sessions s USING(cid) JOIN history_visibility v USING(cid)
            ORDER BY m.created_at DESC, m.mid DESC LIMIT ? OFFSET ?""", [*params, limit, offset])
        rows = []
        for row in result:
            item = dict(row)
            body = item.pop("body")
            if redact is not None:
                # Redact the entire message before creating excerpts or continuation offsets.
                body = redact(body)
                position = body.lower().find(query.lower()) if query else -1
                item["match_offset"] = position if position >= 0 else None
                item["body_chars"] = len(body)
            item["snippet"] = _excerpt(body, query) or "（无文字）"
            rows.append(item)
        return total, rows
