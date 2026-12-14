"""Visibility policy for local history. All readers use the same connection-local views."""

from datetime import datetime, timezone

STATES = ("active", "archived", "trash", "missing")


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def ensure_state(conn):
    # Kept separate from sessions so older snapshots and importer positions remain valid.
    conn.execute("""CREATE TABLE IF NOT EXISTS history_state (
        cid TEXT PRIMARY KEY REFERENCES sessions(cid) ON DELETE CASCADE,
        native TEXT NOT NULL, local TEXT NOT NULL DEFAULT 'follow',
        reason TEXT NOT NULL, root TEXT NOT NULL, observed INTEGER NOT NULL,
        revision INTEGER NOT NULL, changed_at TEXT NOT NULL)""")
    # No title, messages, file paths or project names survive in the exclusion list.
    # Preserve high-water marks so old context selections cannot address new rows.
    conn.execute("""CREATE TABLE IF NOT EXISTS history_purged (
        cid TEXT PRIMARY KEY, last_mid INTEGER NOT NULL, last_memory INTEGER NOT NULL)""")


def install_views(conn):
    """Even a read-only, pre-upgrade DB can be opened without a migration."""
    table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='history_state'").fetchone()
    fallback = """CASE WHEN s.host='codex' AND substr(replace(s.source,char(92),'/'),1,18)='archived_sessions/'
                       THEN 'archived' ELSE 'active' END"""
    if table:
        query = f"""SELECT s.cid,coalesce(l.native,{fallback}) native,coalesce(l.local,'follow') local,
                   coalesce(l.reason,'') reason,coalesce(l.revision,0) revision,coalesce(l.changed_at,'') changed_at
                   FROM main.sessions s LEFT JOIN main.history_state l USING(cid)"""
    else:
        query = f"""SELECT s.cid,{fallback} native,'follow' local,'' reason,0 revision,'' changed_at
                    FROM main.sessions s"""
    conn.execute(f"""CREATE TEMP VIEW history_visibility AS
        SELECT *,CASE
          WHEN local='trash' THEN 'trash'
          WHEN native='missing' THEN 'missing'
          WHEN local='keep' THEN 'active'
          WHEN local='archived' THEN 'archived'
          WHEN native='deleted' THEN 'trash'
          WHEN native='archived' THEN 'archived'
          ELSE 'active' END AS state FROM ({query})""")
    conn.execute("""CREATE TEMP VIEW active_history AS
        SELECT cid FROM history_visibility WHERE state='active'""")


def counts(conn):
    result = dict.fromkeys(STATES, 0)
    result.update(conn.execute("SELECT state,count(*) FROM history_visibility GROUP BY state"))
    return result


def next_id(conn, memory=False):
    table, column, floor = ("project_memories", "memory_id", "last_memory") if memory else (
        "messages", "mid", "last_mid")
    return conn.execute(f"""SELECT max(coalesce((SELECT max({column}) FROM {table}),0),
                             coalesce((SELECT max({floor}) FROM history_purged),0)) + 1""").fetchone()[0]


def observe(conn, cid, old, native, reason, root, observed, *, updated=False):
    """Sync updates the native side only. A local trash/archive survives further imports."""
    local = old["local"] if old else "follow"
    if (local == "keep" and native != "missing" and (native == "active" or native != old["native"])) or (
            local == "archived" and native == "deleted" and old["native"] != "deleted"):
        local = "follow"
    values = (native, local, reason, root, observed)
    if old and not updated and values == tuple(old[k] for k in ("native", "local", "reason", "root", "observed")):
        return False
    conn.execute("""INSERT INTO history_state(cid,native,local,reason,root,observed,revision,changed_at)
        VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(cid) DO UPDATE SET native=excluded.native,local=excluded.local,
        reason=excluded.reason,root=excluded.root,observed=excluded.observed,
        revision=excluded.revision,changed_at=excluded.changed_at""",
        (cid, *values, old["revision"] + 1 if old else 1, timestamp()))
    return True
