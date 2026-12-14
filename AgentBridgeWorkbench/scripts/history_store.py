"""Build or query a local, replace-on-success history snapshot."""

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

# Direct script and desktop viewer launches start in scripts/.
PROJECT_DIR = Path(__file__).resolve().parents[1]
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))
from workbench.history_reader import APP_ID, DEFAULT_DB, DEFAULT_DIR, History, _excerpt
from workbench.history_state import ensure_state
from scripts import history_sources

if __package__:
    from .history_antigravity import conversations, HOSTS, _catalog
else:
    if str(PROJECT_DIR / "scripts") not in sys.path:
        sys.path.insert(0, str(PROJECT_DIR / "scripts"))
    from history_antigravity import conversations, HOSTS, _catalog

SCHEMA = """
CREATE TABLE sessions (
 cid TEXT PRIMARY KEY, host TEXT NOT NULL, title TEXT NOT NULL, parent TEXT NOT NULL,
 native_project TEXT NOT NULL, paths TEXT NOT NULL, project TEXT NOT NULL, basis TEXT NOT NULL,
 source TEXT NOT NULL
);
CREATE TABLE projects (
 project TEXT NOT NULL, cid TEXT NOT NULL REFERENCES sessions, PRIMARY KEY(project, cid)
);
CREATE TABLE messages (
 mid INTEGER PRIMARY KEY, cid TEXT NOT NULL REFERENCES sessions, line INTEGER NOT NULL,
 step INTEGER NOT NULL, created_at TEXT NOT NULL, role TEXT NOT NULL, status TEXT NOT NULL,
 model TEXT NOT NULL, body TEXT NOT NULL, media_count INTEGER NOT NULL, clipped INTEGER NOT NULL,
 UNIQUE(cid, line)
);
CREATE TABLE snapshot (built_utc TEXT, stats TEXT);
CREATE VIRTUAL TABLE message_fts USING fts5(
 body, content='messages', content_rowid='mid', tokenize='trigram'
);
"""


def _create(path, root, config):
    counts = Counter()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute(f"PRAGMA application_id={APP_ID}")
        db.executescript(SCHEMA)
        ensure_state(db)
        catalogs = {h: _catalog(root / h / "conversation_summaries.db")
                    if (root / h / "conversation_summaries.db").is_file() else None for h in HOSTS}
        monitor = history_sources.SourceMonitor(root, None, catalogs, [])
        for session, projects, msgs in conversations(root, config, counts, catalogs=catalogs):
            db.execute("""INSERT INTO sessions VALUES
                (:cid,:host,:title,:parent,:native_project,:paths,:project,:basis,:source)""", session)
            cid = session["cid"]
            monitor.update(db, cid, None, root / session["source"])
            counts["sessions"] += 1
            db.executemany("INSERT INTO projects VALUES (?,?)", [(name, cid) for name in projects])
            for m in msgs:
                m["cid"] = cid
                counts[m["role"]] += 1
                counts["messages"] += 1
                counts["clipped"] += m["clipped"]
                counts["media"] += m["media_count"]
            db.executemany("""INSERT INTO messages
                (cid,line,step,created_at,role,status,model,body,media_count,clipped)
                VALUES (:cid,:line,:step,:created_at,:role,:status,:model,:body,:media_count,:clipped)""", msgs)
        db.execute("INSERT INTO message_fts(message_fts) VALUES ('rebuild')")
        db.execute("INSERT INTO message_fts(message_fts,rank) VALUES('integrity-check',1)")
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("历史库一致性检查失败")
        counts["projects"] = db.execute("SELECT COUNT(DISTINCT project) FROM projects").fetchone()[0]
        db.execute("INSERT INTO snapshot VALUES (?,?)",
                   (datetime.now(timezone.utc).isoformat(timespec="microseconds"), json.dumps(counts)))
    return counts


def build(root, db, config=None):
    """Build in the target directory and publish only after a full, valid scan."""
    root = Path(root).resolve(strict=True)
    db = Path(db).resolve()
    if db.is_relative_to(root):
        raise ValueError("请将历史库存放在原始日志目录之外")
    db.parent.mkdir(exist_ok=True, parents=True)
    if db.exists():
        with closing(History(db)) as current:
            if current.conn.execute("SELECT 1 FROM sqlite_master WHERE name IN ('history_cursors','project_memories')").fetchone():
                raise ValueError("此库已接入增量同步。请运行 history_watch.py once 更新，或指定其他 --db 路径重建。")
            if (current.conn.execute("SELECT 1 FROM sqlite_master WHERE name='history_purged'").fetchone()
                    and (current.conn.execute("SELECT 1 FROM history_purged LIMIT 1").fetchone()
                         or current.conn.execute("SELECT 1 FROM history_state WHERE local!='follow' LIMIT 1").fetchone())):
                raise ValueError("当前历史库有本地管理记录，请改用增量同步。")
    with TemporaryDirectory(dir=db.parent, prefix="history-build-") as tmp:
        new = Path(tmp) / "new.sqlite3"
        counts = _create(new, root, config)
        if db.exists():
            with closing(History(db)) as old, closing(History(new)) as ready:
                # Refuse to drop history if a source tree was moved, a log was
                # truncated, or the wrong root was supplied.
                def sizes(index):
                    return dict(index.conn.execute(
                        "SELECT cid,count(mid) FROM sessions LEFT JOIN messages USING(cid) GROUP BY cid"))
                upcoming = sizes(ready)
                if any(upcoming.get(cid, -1) < size for cid, size in sizes(old).items()):
                    raise ValueError("原有会话或消息减少，已保留旧库。请核对来源或另选输出文件。")
        new.replace(db)
    return dict(counts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("build", help="Rebuild from local Antigravity files")
    create.add_argument("--root", type=Path, default=Path.home() / ".gemini")
    create.add_argument("--config", type=Path, help="JSON project map; default projects.json next to DB")
    commands.add_parser("stats")
    search = commands.add_parser("search")
    search.add_argument("query", nargs="?", default="")
    search.add_argument("--project", default="")
    search.add_argument("--role", choices=["user", "assistant"], default="")
    search.add_argument("--host", choices=["antigravity", "antigravity-cli", "codex"], default="")
    search.add_argument("--limit", type=int, default=50)
    search.add_argument("--offset", type=int, default=0)
    read = commands.add_parser("read")
    read.add_argument("cid")
    args = parser.parse_args()
    try:
        if args.command == "build":
            config = args.config
            if not config:
                adjacent = args.db.with_name("projects.json")
                config = adjacent if adjacent.is_file() else None
            build(args.root, args.db, config)
        with closing(History(args.db)) as index:
            if args.command == "search":
                count, rows = index.search(args.query, args.project, args.host, args.role, args.limit, args.offset)
                output = {"total": count, "rows": rows}
            elif args.command == "read":
                output = index.messages(args.cid)
            else:
                output = index.summary()
        if not sys.stdout.isatty():
            sys.stdout.reconfigure(encoding="utf-8")
        print(json.dumps(output, ensure_ascii=False, indent=2))
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
