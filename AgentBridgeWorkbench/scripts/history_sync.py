"""Incremental, local-only history import. Sources are never opened for writing."""

from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3

from . import history_antigravity as agy
from . import history_codex as codex
from .history_store import APP_ID, SCHEMA
from .history_sources import SourceMonitor
from workbench.history_state import ensure_state, next_id


def now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _utc(value):
    timestamp = datetime.fromisoformat(value)
    if timestamp.tzinfo is None:
        raise ValueError("同步起点必须含时区")
    return timestamp.astimezone(timezone.utc)


def _connect(db):
    db.parent.mkdir(parents=True, exist_ok=True)
    new = not db.exists()
    conn = sqlite3.connect(db, timeout=30)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        if new:
            conn.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
            conn.execute(f"PRAGMA application_id={APP_ID}")
            conn.execute("INSERT INTO snapshot VALUES (?, '{}')", (now(),))
            conn.commit()
        if conn.execute("PRAGMA application_id").fetchone()[0] != APP_ID:
            raise ValueError("指定文件不是工作台历史库")
        conn.execute("BEGIN IMMEDIATE")
        ensure_state(conn)
        conn.execute("""CREATE TABLE IF NOT EXISTS history_cursors (
            cid TEXT PRIMARY KEY, file_id TEXT NOT NULL, pos INTEGER NOT NULL,
            line INTEGER NOT NULL, mtime INTEGER NOT NULL, source_kind TEXT NOT NULL
        )""")
        return conn
    except BaseException:
        conn.close()
        raise


def _inputs(gemini, home, cutoff, include_exec, errors, excluded, tracked):
    """Discover visible conversation streams, including archived rollouts moved by Codex."""
    sources = {}
    for host in (agy.HOSTS if gemini else ()):
        brain = gemini / host / "brain"
        try:
            for folder in sorted(brain.glob("*/.system_generated/logs")):
                key = folder.parents[1].name
                source = next((folder / f for f in (agy.FULL, agy.SHORT) if (folder / f).is_file()), None)
                if source is None:
                    continue
                if not source.resolve().is_relative_to(brain.resolve()):
                    errors.append(host + ":unsafe_path")
                    continue
                sources[host + ":" + key] = (source, gemini, None)
        except OSError:
            errors.append(host + ":unavailable")
    if gemini and not gemini.is_dir():
        errors.append("antigravity:missing_root")
    if home is None:
        return sources
    if not (home / "sessions").is_dir():
        errors.append("codex:missing_sessions")
    for base in (home / "sessions", home / "archived_sessions"):
        if not base.is_dir():
            continue
        try:
            for path in base.rglob("rollout-*.jsonl"):
                try:
                    if not path.resolve().is_relative_to(base.resolve()):
                        errors.append("codex:unsafe_path")
                        continue
                    # Do not open historical rollouts that have never changed since opt-in.
                    if path.stat().st_mtime < cutoff.timestamp() and path.name not in tracked:
                        excluded.add(str(path.relative_to(home)))
                        continue
                    header = codex.session_header(path, include_exec=include_exec)
                    if header:
                        cid = "codex:" + header["id"]
                        if cid in sources:
                            errors.append(cid + ":duplicate_source")
                            sources[cid] = None
                            continue
                        sources[cid] = (path, home, header)
                except (ValueError, OSError, RuntimeError):
                    errors.append("codex:unreadable_header")
        except OSError:
            errors.append("codex:unavailable")
    return sources


def _old_messages(conn, cid):
    return [dict(row) for row in conn.execute(
        "SELECT line,step,created_at,role,status,model,body,media_count,clipped "
        "FROM messages WHERE cid=? ORDER BY line", (cid,))]


def _read_stream(conn, cid, path, cursor, cutoff, source_kind):
    stat = path.stat()
    identity = f"{stat.st_dev}:{stat.st_ino}:{path.name}"
    if cid.startswith("codex:"):
        identity += ":" + cutoff.isoformat()
    same = cursor and cursor["file_id"] == identity
    if same and cursor["pos"] == stat.st_size and cursor["mtime"] == stat.st_mtime_ns:
        return [], None, False
    is_codex = cid.startswith("codex:")
    # Both clients can rewrite a file in place. Only decode changed streams,
    # then verify the previously imported messages at their original lines.
    # An earlier Codex start time can backfill gaps. A later one never removes
    # imported messages or exempts their content from rewrite checks.
    previous = {row["line"]: row for row in _old_messages(conn, cid)}
    state, rows = {}, []
    pos = line = 0
    with path.open("rb") as f:
        while pos < stat.st_size:
            raw = f.readline(stat.st_size - pos)
            if not raw.endswith(b"\n"):
                break
            line += 1
            pos += len(raw)
            item = json.loads(raw.decode("utf-8-sig" if line == 1 else "utf-8"))
            if is_codex:
                message = codex.extract(item, line, state)
                if message and line not in previous and _utc(message["created_at"]) < cutoff:
                    continue
            else:
                message = agy.extract(item, line)
            if line in previous:
                if message != previous.pop(line):
                    raise ValueError("已保存的历史发生变化")
            elif message is not None:
                rows.append(message)
    if previous:
        raise ValueError("已保存的历史发生变化")
    after = path.stat()
    if (after.st_ino, after.st_dev) != (stat.st_ino, stat.st_dev) or after.st_size < stat.st_size:
        raise ValueError("源文件已被替换")
    if after.st_size == stat.st_size and after.st_mtime_ns != stat.st_mtime_ns:
        raise ValueError("源文件在读取时变化")
    return rows, (cid, identity, pos, line, stat.st_mtime_ns, source_kind), pos < stat.st_size


def _save_session(conn, cid, source, meta, rules, prior, rows):
    host, key = cid.split(":", 1)
    if not prior and not rows:
        return False
    if prior and not meta:
        meta = {"workspace_uris": prior["paths"], "project_id": prior["native_project"],
                "parent_conversation_id": prior["parent"].partition(":")[2]}
    projects, basis, paths = agy._classify(cid, meta, *(rules or ({}, {})))
    if rules is None and prior and prior["basis"].startswith(("会话指定", "目录映射")):
        basis = prior["basis"]
        projects = [prior["project"]] + [r[0] for r in conn.execute(
            "SELECT project FROM projects WHERE cid=? AND project<>?", (cid, prior["project"]))]
    if any(meta.get(k) is not None and not isinstance(meta[k], str)
           for k in ("parent_conversation_id", "project_id", "title")):
        raise ValueError("会话元数据格式异常")
    parent = meta.get("parent_conversation_id") or ""
    title = str(meta.get("title") or "").strip()
    if not title and prior:
        title = prior["title"]
    if not title:
        first = next((m["body"] for m in rows if m["role"] == "user" and m["body"].strip()), "")
        label = " ".join(first.split())
        title = (label[:64] + ("…" if len(label) > 64 else "")) or key[:8]
    if parent and not title.startswith("【子任务】"):
        title = "【子任务】" + title
    values = dict(cid=cid, host=host, title=title, parent=host + ":" + parent if parent else "",
                  native_project=meta.get("project_id") or "", paths=json.dumps(paths, ensure_ascii=False),
                  project=projects[0], basis=basis, source=source)
    if prior and dict(prior) == values:
        return False
    conn.execute("""INSERT INTO sessions VALUES
        (:cid,:host,:title,:parent,:native_project,:paths,:project,:basis,:source)
        ON CONFLICT(cid) DO UPDATE SET title=excluded.title, parent=excluded.parent,
        native_project=excluded.native_project, paths=excluded.paths, project=excluded.project,
        basis=excluded.basis, source=excluded.source""", values)
    conn.execute("DELETE FROM projects WHERE cid=?", (cid,))
    conn.executemany("INSERT INTO projects VALUES (?,?)", [(project, cid) for project in projects])
    return True


def _save_rows(conn, cid, rows):
    if not rows:
        return
    start = next_id(conn)
    for mid, row in enumerate(rows, start):
        msg = conn.execute("""INSERT INTO messages
            (mid,cid,line,step,created_at,role,status,model,body,media_count,clipped)
            VALUES (:mid,:cid,:line,:step,:created_at,:role,:status,:model,:body,:media_count,:clipped)""",
            {**row, "cid": cid, "mid": mid})
        conn.execute("INSERT INTO message_fts(rowid,body) VALUES(?,?)", (msg.lastrowid, row["body"]))


def _totals(conn, previous):
    counts = dict(previous)
    counts.update(conn.execute("""SELECT count(*) sessions,
        count(*) FILTER(WHERE host='antigravity') AS antigravity,
        count(*) FILTER(WHERE host='antigravity-cli') AS 'antigravity-cli',
        count(*) FILTER(WHERE host='codex') AS codex,
        count(*) FILTER(WHERE paths!='[]') AS with_workspace,
        count(*) FILTER(WHERE project='未归类') AS unclassified,
        count(*) FILTER(WHERE parent!='') AS child,
        count(*) FILTER(WHERE source LIKE '%transcript.jsonl') AS short_only
        FROM sessions""").fetchone())
    counts.update(conn.execute("""SELECT count(*) messages, coalesce(sum(media_count),0) media,
        coalesce(sum(clipped),0) clipped, count(*) FILTER(WHERE role='user') user,
        count(*) FILTER(WHERE role='assistant') assistant FROM messages""").fetchone())
    counts["projects"] = conn.execute("SELECT count(DISTINCT project) FROM projects").fetchone()[0]
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='history_cursors'").fetchone():
        counts["events"] = conn.execute("SELECT coalesce(sum(line),0) FROM history_cursors").fetchone()[0]
    else:
        counts.pop("events", None)
    counts["no_visible"] = conn.execute(
        "SELECT count(*) FROM sessions s WHERE NOT EXISTS(SELECT 1 FROM messages m WHERE m.cid=s.cid)"
    ).fetchone()[0]
    return counts


def refresh_summary(conn, *, recount):
    stats = json.loads(conn.execute("SELECT stats FROM snapshot").fetchone()[0])
    if recount:
        stats = _totals(conn, stats)
    if "sync" in stats:
        stats["sync"]["updated_utc"] = now()
    conn.execute("UPDATE snapshot SET stats=?", (json.dumps(stats),))


def sync_once(db, *, gemini_root, codex_root, codex_since, interval_s=30, include_exec=False, config=None,
              import_codex=True, import_antigravity=True):
    """Publish new messages, FTS rows and byte positions in one transaction."""
    if type(interval_s) is not int or interval_s < 1 or type(include_exec) is not bool:
        raise ValueError("同步间隔必须为正整数，include_exec 必须为布尔值")
    if type(import_codex) is not bool or type(import_antigravity) is not bool or not (import_codex or import_antigravity):
        raise ValueError("请至少启用一个历史同步来源。")
    cutoff = _utc(codex_since)
    db = Path(db).resolve()
    gemini = Path(gemini_root).resolve() if import_antigravity else None
    home = Path(codex_root).resolve() if import_codex else None
    if (home and db.is_relative_to(home)) or (gemini and db.is_relative_to(gemini)):
        raise ValueError("请将历史库放在原始日志目录之外")
    adjacent = db.with_name("projects.json")
    rules = agy._rules(config or adjacent) if config or adjacent.is_file() else None
    errors = []
    excluded = set()
    tracked = set()
    if home and db.is_file():
        from workbench.history_reader import History
        with closing(History(db)) as index:
            tracked = {Path(r[0]).name for r in index.conn.execute("SELECT source FROM sessions WHERE host='codex'")}
    sources = _inputs(gemini, home, cutoff, include_exec, errors, excluded, tracked)
    catalogs = {}
    for host in (agy.HOSTS if gemini else ()):
        try:
            path = gemini / host / "conversation_summaries.db"
            catalogs[host] = agy._catalog(path) if path.is_file() else None
        except (sqlite3.Error, ValueError, OSError):
            errors.append(host + ":metadata_busy")
            catalogs[host] = None
    monitor = SourceMonitor(gemini, home, catalogs, errors)
    added = created = pending = 0
    changed = progressed = False
    with closing(_connect(db)) as conn, conn:
        built, counts = conn.execute("SELECT built_utc,stats FROM snapshot").fetchone()
        stats = json.loads(counts)
        previous = stats.pop("sync", {})
        known = {r["cid"]: r for r in conn.execute("SELECT * FROM sessions")}
        cursors = {r["cid"]: r for r in conn.execute("SELECT * FROM history_cursors")}
        states = {r["cid"]: r for r in conn.execute("SELECT * FROM history_state")}
        purged = {r[0] for r in conn.execute("SELECT cid FROM history_purged")}
        for cid in known.keys() - sources.keys():
            if not (import_codex if cid.startswith("codex:") else import_antigravity):
                continue
            if cid.startswith("codex:") and known[cid]["source"] in excluded:
                continue
            if not include_exec and cid in cursors and cursors[cid]["source_kind"] == "exec":
                continue
            changed |= monitor.update(conn, cid, states.get(cid))
        for cid, source in sources.items():
            if cid in purged:
                continue
            if not source:
                if cid in known:
                    old = states.get(cid)
                    result = ("missing", "duplicate_source", old["root"] if old else "", old["observed"] if old else 0)
                    changed |= monitor.update(conn, cid, old, result=result)
                continue
            path, root, header = source
            result = monitor.probe(cid, states.get(cid), path)
            if result[0] == "deleted":
                if cid in known:
                    changed |= monitor.update(conn, cid, states.get(cid), result=result)
                continue
            host, key = cid.split(":", 1)
            prior = known.get(cid)
            conn.execute("SAVEPOINT transcript")
            try:
                meta = ({"workspace_uris": json.dumps([header["cwd"]] if header["cwd"] else [])}
                        if header else (catalogs[host] or {}).get(key, {}))
                rows, cursor, partial = _read_stream(conn, cid, path, cursors.get(cid), cutoff,
                                                     header["source"] if header else host)
                modified = _save_session(conn, cid, str(path.relative_to(root)), meta, rules, prior, rows)
                _save_rows(conn, cid, rows)
                if prior or modified:
                    modified |= monitor.update(conn, cid, states.get(cid), updated=modified or bool(rows), result=result)
                if cursor:
                    conn.execute("INSERT OR REPLACE INTO history_cursors VALUES(?,?,?,?,?,?)", cursor)
            except (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError, sqlite3.IntegrityError):
                conn.execute("ROLLBACK TO transcript")
                errors.append(cid + ":check_source")
                if prior:
                    changed |= monitor.update(conn, cid, states.get(cid), result=result)
                continue
            finally:
                conn.execute("RELEASE transcript")
            added += len(rows)
            created += int(prior is None and modified)
            pending += int(partial)
            changed |= modified or bool(rows)
            progressed |= cursor is not None
        checked = now()
        status = {"enabled": True, "state": "active", "checked_utc": checked, "interval_s": interval_s,
                  "updated_utc": checked if changed else previous.get("updated_utc", built),
                  "issues": len(errors), "pending": pending}
        if changed or progressed or not previous or any(previous.get(k) != status[k] for k in ("pending", "issues")):
            stats = _totals(conn, stats)
        stats["sync"] = status
        conn.execute("UPDATE snapshot SET stats=?", (json.dumps(stats),))
    return {**status, "added_sessions": created, "added_messages": added, "diagnostics": errors}
