"""One read-only MCP lookup for the current client's project, including unregistered folders."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3

from .graph import REFERENCE_SCOPE
from .history_api import history_path
from .history_bridge import _reference
from .history_queries import _integer
from .history_reader import History
from .memory_context import DEFAULT_BUDGET, _evidence, _local, _prepare
from .project_memory import _exists
from .projects import _root, all_projects


_SOURCES = {
    "antigravity": ("antigravity", "antigravity-cli"),
    "antigravity-cli": ("antigravity-cli",),
    "codex": ("codex",),
    "any": ("antigravity", "antigravity-cli", "codex"),
}


def _scope(store, directory):
    # Only walk the explicitly supplied directory. A nested repository or project
    # is its own boundary. Never resolve arbitrary paths from archived messages.
    profiles = {Path(p["workdir"]): p for p in all_projects(store)}
    for path in (directory, *directory.parents):
        if path in profiles:
            return path, profiles[path]
        if (path / ".git").exists():
            break
    return directory, None


def _candidates(index, directory, root, hosts, query, cid):
    # Importers store decoded workspace paths with forward slashes. Path handles
    # native case/separator rules. Neither a basename nor a history label is a key.
    by_dir = {directory: [], root: []}
    for session in index.conn.execute("SELECT cid,host,title,paths FROM sessions JOIN active_history USING(cid)"):
        if session["host"] not in hosts:
            continue
        paths = json.loads(session["paths"])
        if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p for p in paths):
            continue
        locations = {Path(p) for p in paths}
        chosen = directory if directory in locations else root
        if chosen in locations:
            by_dir[chosen].append((session, len(locations) > 1))
    # Never fall through to a different conversation when a filter misses.
    scope = directory if by_dir[directory] else root
    rows = []
    for session, multiple in by_dir[scope]:
        key = session["cid"]
        if cid and key != cid:
            continue
        last = index.conn.execute("SELECT line,created_at FROM messages WHERE cid=? ORDER BY line DESC LIMIT 1",
                                  (key,)).fetchone()
        if not last:
            continue
        hit = None
        if query and query.casefold() not in session["title"].casefold():
            hit = index.conn.execute("SELECT line FROM messages WHERE cid=? AND instr(lower(body),lower(?))>0 "
                                     "ORDER BY line DESC LIMIT 1", (key, query)).fetchone()
            if not hit:
                continue
        rows.append(dict(cid=key, title=session["title"], host=session["host"], line=last["line"],
                         created_at=last["created_at"], multiple_directories=multiple,
                         match_line=hit["line"] if hit else None))
    rows.sort(key=lambda row: (row["created_at"] or "", row["cid"]), reverse=True)
    return scope, rows


def _confirmed(index, snapshot, project, cid, scope):
    # A confirmed text can be edited and deduplicated across projects sharing
    # a label. Require evidence here and reject sources outside this directory.
    if not project or project == "未归类" or not _exists(index.conn):
        return
    for row in index.conn.execute("""
        SELECT mem.memory_id,mem.revision,mem.kind,mem.text,m.mid,m.cid,m.line,m.role,m.created_at,s.host
        FROM project_memories mem JOIN project_memory_sources src USING(memory_id)
        JOIN messages m USING(mid) JOIN sessions s USING(cid) JOIN projects p USING(cid)
        WHERE m.cid=? AND mem.project=p.project AND p.project=? AND mem.status='confirmed'
        AND m.mid=(SELECT min(x.mid) FROM project_memory_sources x JOIN messages y USING(mid)
                   WHERE x.memory_id=mem.memory_id AND y.cid=m.cid)
    """, (cid, project)):
        sources = index.conn.execute("""
            SELECT DISTINCT s.paths FROM project_memory_sources x JOIN messages m USING(mid)
            JOIN sessions s USING(cid) WHERE x.memory_id=?""", (row["memory_id"],))
        if all({Path(p) for p in json.loads(paths)} == {scope} for paths, in sources):
            yield _evidence(dict(row, snapshot=snapshot))


def _background(store, profile, confirmed):
    rows = list(confirmed)
    if profile:
        rows.extend(row for row in _local(store, profile) if row["layer"] != "global" and row["status"] == "active")
    _prepare(store, rows)
    rows.sort(key=lambda r: (r["pinned"], r["key"].startswith("profile:"), r["updated_at"]), reverse=True)
    items, remaining, conflicts = [], DEFAULT_BUDGET, 0
    for row in rows:
        if row["conflicts"]:
            conflicts += 1
        elif row["cost_chars"] <= remaining:
            remaining -= row["cost_chars"]
            items.append({k: row[k] for k in ("key", "revision", "layer", "kind", "text", "source", "updated_at")
                          if k in row})
    return dict(items=items, budget_chars=DEFAULT_BUDGET, conflicts_excluded=conflicts,
                over_budget=len(rows) - len(items) - conflicts)


def _activity(store, profile, ref):
    # Return pointers and live status only, never replay old instructions, task
    # snapshots, approvals or handoff excerpts that may have been superseded.
    activity = {}
    with store._lock:
        params = (profile["id"], profile["workdir"])
        task = store._conn.execute("""
            SELECT session_id,status,updated_at FROM v3_sessions
            WHERE json_extract(metadata_json,'$.project_id')=? AND json_extract(metadata_json,'$.workdir')=?
            ORDER BY updated_at DESC LIMIT 1""", params).fetchone()
        if task:
            activity["latest_task"] = dict(task)
        if ref:
            handoff = store._conn.execute("""
                SELECT id AS thread_id,target,created_at FROM project_handoffs h
                WHERE project_id=? AND json_extract(record,'$.workdir')=? AND EXISTS (
                    SELECT 1 FROM json_each(h.record,'$.citations') c
                    WHERE json_extract(c.value,'$.cid')=? AND json_extract(c.value,'$.snapshot')=?)
                ORDER BY created_at DESC LIMIT 1""", (*params, ref["cid"], ref["snapshot"])).fetchone()
            if handoff:
                activity["handoff"] = dict(handoff)
    return activity


def get_project_context(store, args, redact, *, default_source="any"):
    directory = _root(args["workdir"])
    root, profile = _scope(store, directory)
    source = args.get("source", default_source)
    limit = _integer(args, "limit", 10, 1, 50)
    offset = _integer(args, "offset", 0, 0)
    query, cid = args.get("query", "").strip(), args.get("cid")
    if "\x00" in query or (cid is not None and (not cid.strip() or "\x00" in cid)):
        raise ValueError("请检查历史关键词和会话 ID。")
    if cid and not args.get("snapshot"):
        raise ValueError("选择历史会话时请同时提供刚才返回的快照。")
    result = dict(workdir=str(directory), source=source, reference_scope=REFERENCE_SCOPE,
                  project={k: profile[k] for k in ("id", "name", "workdir")} if profile else None)
    db = history_path(store)
    confirmed = []
    try:
        if not db or not db.is_file():
            result.update(status="no_index", hint="当前工作台还没有历史索引，请先导入或同步原客户端的历史。")
        else:
            with closing(History(db)) as index:
                index.conn.execute("BEGIN")
                info = index.summary()
                snapshot = info["built_utc"]
                if args.get("snapshot", snapshot) != snapshot:
                    raise ValueError("历史快照已变化，请重新按工作目录查找。")
                scope, matches = _candidates(index, directory, root, _SOURCES[source], query, cid)
                result.update(snapshot=snapshot, matched_workdir=str(scope) if matches else None,
                              total=len(matches), sync=info.get("sync"))
                if not matches:
                    if cid:
                        raise ValueError("所选会话不匹配当前目录、来源或关键词，请重新选择。")
                    result.update(status="no_match", hint="未找到匹配的会话。请核对原目录、来源和同步状态，"
                                  "也可按关键词检索缺少目录的旧聊天并确认来源。")
                elif len(matches) > 1 or (matches[0]["multiple_directories"] and not cid):
                    page = matches[offset:offset + limit]
                    end = offset + len(page)
                    return dict(result, status="choose", candidates=page,
                                next_offset=end if end < len(matches) else None,
                                hint="请按标题和日期确认一个会话，再用相同目录、来源、cid 和 snapshot 读取。")
                else:
                    selected = matches[0]
                    ref = _reference(index, {"cid": selected["cid"]}, snapshot, redact)
                    label = profile["history_project"] if profile else ref["project"]
                    confirmed = list(_confirmed(index, snapshot, label, ref["cid"], scope))
                    result.update(status="ready", conversation=selected, reference=ref)
        if profile:
            result.update(_activity(store, profile, result.get("reference")))
        if profile or confirmed:
            result["memory"] = _background(store, profile, confirmed)
        return result
    except (sqlite3.Error, OSError, json.JSONDecodeError, TypeError, KeyError, RecursionError):
        raise ValueError("无法读取项目或历史索引，请检查当前工作台的数据库状态。") from None
