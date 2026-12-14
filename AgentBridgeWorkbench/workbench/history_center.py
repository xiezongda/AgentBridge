"""Local management of source visibility and explicit, single-conversation erasure."""

from http import HTTPStatus
from pathlib import Path

from .history_api import history_path
from .history_links import linked_records
from .history_state import STATES, counts, timestamp
from .project_memory import _exists, _open


def _validate(data, fields):
    if set(data) - set(fields):
        raise ValueError("请核对会话管理参数。")
    for key in fields:
        if key in data and key not in ("revision", "offset", "limit", "impact"):
            if not isinstance(data[key], str) or "\0" in data[key]:
                raise ValueError("会话管理参数格式错误。")


def _list(conn, snapshot, data):
    _validate(data, ("action", "state", "host", "project", "query", "offset", "limit"))
    state, host = data.get("state", "active"), data.get("host", "")
    limit, offset = data.get("limit", 30), data.get("offset", 0)
    if state not in STATES or host not in ("", "codex", "antigravity", "antigravity-cli"):
        raise ValueError("无效的会话来源或状态。")
    if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or not 0 <= offset < 2**63:
        raise ValueError("每页可查 1 至 100 条，起始位置必须是非负整数。")
    clauses, args = ["v.state=?"], [state]
    if host:
        clauses.append("s.host=?")
        args.append(host)
    if project := data.get("project"):
        clauses.append("s.cid IN (SELECT cid FROM projects WHERE project=?)")
        args.append(project)
    prefix, match = "", "NULL"
    if query := data.get("query", "").strip():
        # Use the existing trigram index for longer phrases. Jump to the first
        # matching line when manually opening the transcript.
        if len(query) >= 3:
            predicate = "mid IN (SELECT rowid FROM message_fts WHERE message_fts MATCH ?)"
            args.insert(0, '"' + query.replace('"', '""') + '"')
        else:
            predicate = "instr(lower(body),lower(?))"
            args.insert(0, query)
        prefix = f"WITH hits AS (SELECT cid,min(line) AS hit FROM messages WHERE {predicate} GROUP BY cid) "
        clauses.append("(instr(lower(s.title),lower(?)) OR s.cid IN (SELECT cid FROM hits))")
        args.append(query)
        match = "(SELECT hit FROM hits WHERE hits.cid=s.cid)"
    scope = " FROM sessions s JOIN history_visibility v USING(cid) WHERE " + " AND ".join(clauses)
    total = conn.execute(prefix + "SELECT count(*)" + scope, args).fetchone()[0]
    rows = conn.execute(prefix + f"""SELECT s.title,s.host,s.project,v.*,{match} AS line,
        (SELECT count(*) FROM messages m WHERE m.cid=s.cid) message_count,
        (SELECT created_at FROM messages m WHERE m.cid=s.cid ORDER BY line DESC LIMIT 1) last_message
        """ + scope + """ ORDER BY CASE WHEN v.state='active' THEN last_message ELSE v.changed_at END DESC,
                           last_message DESC,s.cid LIMIT ? OFFSET ?""", (*args, limit, offset))
    projects = [r[0] for r in conn.execute("SELECT DISTINCT project FROM projects ORDER BY project COLLATE NOCASE")]
    return dict(snapshot=snapshot, counts=counts(conn), total=total, rows=[dict(r) for r in rows],
                projects=projects, next_offset=offset + limit if offset + limit < total else None)


def _impact(conn, cid):
    threads, packets = linked_records(conn, cid)
    memory = exclusive = 0
    if _exists(conn):
        memory, exclusive = conn.execute("""
            SELECT count(*),coalesce(sum(other=0),0) FROM (
                SELECT src.memory_id,count(*) FILTER(WHERE m.cid<>?) other
                FROM project_memory_sources src JOIN messages m USING(mid)
                GROUP BY src.memory_id HAVING count(*) FILTER(WHERE m.cid=?)>0)
        """, (cid, cid)).fetchone()
    n = conn.execute("SELECT count(*) FROM messages WHERE cid=?", (cid,)).fetchone()[0]
    return dict(messages=n, memories=memory, exclusive=exclusive, shared=len(threads), handoffs=len(packets)), packets


def _purge(conn, cid, packets):
    # Remove external-content FTS entries before their bodies. A minimal tombstone
    # prevents the next scan from silently reimporting a still-present native log.
    last_mid = conn.execute("SELECT coalesce(max(mid),0) FROM messages").fetchone()[0]
    last_memory = 0
    if _exists(conn):
        last_memory = conn.execute("SELECT coalesce(max(memory_id),0) FROM project_memories").fetchone()[0]
        conn.execute("""CREATE TEMP TABLE doomed AS
            SELECT memory_id FROM project_memory_sources JOIN messages USING(mid)
            GROUP BY memory_id HAVING sum(cid<>?)=0""", (cid,))
        conn.execute("DELETE FROM project_memory_sources WHERE mid IN (SELECT mid FROM messages WHERE cid=?)", (cid,))
        conn.execute("DELETE FROM project_memory_cursors WHERE cid=?", (cid,))
        conn.execute("""UPDATE project_memories SET superseded_by=NULL,revision=revision+1
            WHERE superseded_by IN (SELECT memory_id FROM doomed)""")
        conn.execute("DELETE FROM project_memories WHERE memory_id IN (SELECT memory_id FROM doomed)")
    conn.execute("INSERT INTO history_purged VALUES (?,?,?)", (cid, last_mid, last_memory))
    conn.execute("""INSERT INTO message_fts(message_fts,rowid,body)
                    SELECT 'delete',mid,body FROM messages WHERE cid=?""", (cid,))
    conn.execute("DELETE FROM messages WHERE cid=?", (cid,))
    conn.execute("DELETE FROM projects WHERE cid=?", (cid,))
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='history_cursors'").fetchone():
        conn.execute("DELETE FROM history_cursors WHERE cid=?", (cid,))
    conn.execute("DELETE FROM sessions WHERE cid=?", (cid,))
    conn.execute("DELETE FROM wb.shared_thread_history WHERE cid=?", (cid,))
    conn.executemany("DELETE FROM wb.project_handoffs WHERE id=?", [(key,) for key in packets])


def _change(conn, row, action):
    state, native = row["state"], row["native"]
    if action == "archive" and state == "active":
        local = "archived"
    elif action == "trash" and state != "trash":
        local = "trash"
    elif action == "restore" and state in ("trash", "archived"):
        local = "keep" if native == "deleted" or (state == "archived" and native == "archived") else "follow"
    elif action == "follow" and row["local"] != "follow":
        local = "follow"
    else:
        raise ValueError("当前会话状态不支持此操作，请刷新。")
    conn.execute("""INSERT INTO history_state(cid,native,local,reason,root,observed,revision,changed_at)
        VALUES(?,?,?,?,'',0,1,?) ON CONFLICT(cid) DO UPDATE SET local=excluded.local,
        revision=history_state.revision+1,changed_at=excluded.changed_at""",
        (row["cid"], native, local, row["reason"], timestamp()))


def _record(store, path, action, data):
    fields = ("action", "cid", "revision", "snapshot")
    _validate(data, fields + (("confirm", "impact") if action == "purge" else ()))
    cid = data.get("cid")
    if not cid or not data.get("snapshot") or type(data.get("revision")) is not int:
        raise ValueError("请先选择要管理的会话。")
    write = action not in ("inspect", "read")
    # Lock order is always Workbench -> history. The attached DB is resolved from
    # the running server, never from a user-controlled filename or a client log.
    with store._lock, _open(path, write=write) as (conn, snapshot):
        row = conn.execute("SELECT * FROM history_visibility WHERE cid=?", (cid,)).fetchone()
        if not row or data["snapshot"] != snapshot or row["revision"] != data["revision"]:
            raise ValueError("来源或会话版本已变化，请刷新后重新核对。")
        if action == "read":
            return {"messages": [dict(r) for r in conn.execute(
                "SELECT * FROM messages WHERE cid=? ORDER BY line", (cid,))]}
        if action in ("inspect", "purge"):
            filename = store._conn.execute("PRAGMA database_list").fetchone()["file"]
            uri = Path(filename).resolve().as_uri() + ("?mode=ro" if action == "inspect" else "?mode=rw")
            conn.execute("ATTACH DATABASE ? AS wb", (uri,))
            impact, packets = _impact(conn, cid)
            if action == "inspect":
                return dict(impact=impact)
            if row["state"] != "trash" or data.get("confirm") != "永久删除" or data.get("impact") != impact:
                raise ValueError("仅允许在回收站核对影响范围后输入“永久删除”，本次未清理。")
            _purge(conn, cid, packets)
        else:
            _change(conn, row, action)
        from scripts.history_sync import refresh_summary
        refresh_summary(conn, recount=action == "purge")
        return dict(action=action, cid=cid, counts=counts(conn))


def _notes(store):
    from .memory_context import _local, _prepare
    from .projects import all_projects
    projects, seen, items = all_projects(store), set(), []
    for profile in projects:
        rows = list(_local(store, profile))
        _prepare(store, rows)
        for row in rows:
            if row["key"] in seen:
                continue
            seen.add(row["key"])
            items.append(dict(project_id=profile["id"], project=profile["name"],
                              **{k: row[k] for k in ("text", "key", "kind", "pinned", "layer", "updated_at",
                                                     "expires_at", "status", "conflicts") if k in row}))
    return {"items": items, "projects": [{"id": p["id"], "name": p["name"]} for p in projects]}


def center_request(store, data):
    if data == {"action": "notes"}:
        return _notes(store), HTTPStatus.OK
    path = history_path(store)
    if path is None or not path.is_file():
        return {"error": "尚未建立历史索引。请在设置向导中启用历史同步。"}, HTTPStatus.NOT_FOUND
    try:
        action = data.get("action")
        if action == "list":
            with _open(path) as (conn, snapshot):
                return _list(conn, snapshot, data), HTTPStatus.OK
        if action not in ("inspect", "read", "archive", "restore", "follow", "trash", "purge"):
            raise ValueError("未知的会话管理操作。")
        return _record(store, path, action, data), HTTPStatus.OK
    except (TypeError, UnicodeError, OverflowError, RecursionError, OSError):
        return {"error": "会话管理参数或本地数据异常，请检查后重试。"}, HTTPStatus.BAD_REQUEST
    except ValueError as exc:
        return {"error": str(exc)}, HTTPStatus.BAD_REQUEST
