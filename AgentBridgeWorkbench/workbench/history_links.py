"""Provenance checks for history excerpts copied into shared threads and handoffs."""

from contextlib import closing
import json
import re
import sqlite3

from .history_api import history_path
from .history_reader import History


# Old handoffs made from a selected memory or a shared thread sometimes
# recorded its source only in the server-generated label.
_LEGACY = re.compile(r"^\[(?:Archived [^|\n]+|Project memory, reference only \| [^|\n]+) \| "
                     r"((?:codex|antigravity(?:-cli)?):[A-Za-z0-9_-]+) L(\d+)\]")


def _direct_links(packet):
    links = [item for item in packet.get("citations", []) if item.get("cid")]
    known = {item["cid"] for item in links}
    for text in packet.get("sources", []):
        hit = _LEGACY.match(text)
        if hit and hit[1] not in known:
            links.append({"cid": hit[1], "line": int(hit[2])})
            known.add(hit[1])
    return links


def packet_links(packet, store=None):
    """Resolve legacy thread-only citations, including chains, without recursion."""
    links = _direct_links(packet)
    if store is None or packet.get("source_tracking"):
        return links
    stack, visited = [packet], set()
    with store._lock:
        while stack:
            for ref in stack.pop().get("citations", []):
                tid = ref.get("thread_id")
                if not tid or tid in visited:
                    continue
                visited.add(tid)
                parent = store._conn.execute(
                    "SELECT cid,snapshot,source_line AS line FROM shared_thread_history WHERE thread_id=?", (tid,)
                ).fetchone()
                if parent:
                    links.append(dict(parent))
                parent = store._conn.execute("SELECT record FROM project_handoffs WHERE id=?", (tid,)).fetchone()
                if parent:
                    value = json.loads(parent[0])
                    links.extend(_direct_links(value))
                    if not value.get("source_tracking"):
                        stack.append(value)
    return links


def run_links(store, meta):
    refs = [*meta.get("thread_sources", []), *meta.get("memory_sources", []), *meta.get("reuse_sources", [])]
    if "thread_sources" not in meta and meta.get("thread_context"):
        legacy = {"sources": meta["thread_context"]}
        if meta.get("thread_id") and any(s.startswith("交接 ") for s in meta["thread_context"]):
            legacy["citations"] = [{"thread_id": meta["thread_id"]}]
        refs.extend(packet_links(legacy, store))
    # Linked handoffs can inherit the same citation through more than one path.
    return list({(r.get("cid"), r.get("line"), r.get("snapshot")): r for r in refs}.values())


def eligible(store, links):
    refs = [ref for ref in links if ref.get("cid")]
    if not refs:
        return True
    try:
        path = history_path(store)
        if not path or not path.is_file():
            return False
        with closing(History(path)) as index:
            db = index.conn
            db.execute("BEGIN")
            snapshot = db.execute("SELECT built_utc FROM snapshot").fetchone()[0]
            for ref in refs:
                if ref.get("snapshot", snapshot) != snapshot:
                    return False
                if not db.execute("SELECT 1 FROM active_history WHERE cid=?", (ref["cid"],)).fetchone():
                    return False
            return True
    except (ValueError, OSError, sqlite3.Error, TypeError):
        return False


def filter_thread(store, thread):
    for key in ("handoff", "history_reference"):
        if item := thread.get(key):
            links = packet_links(item, store) if key == "handoff" else [item]
            if not eligible(store, links):
                del thread[key]
                thread["history_unavailable"] = True


def linked_records(conn, cid):
    """Find only stored reference packets, never independent turns or task results."""
    threads = {r[0] for r in conn.execute("SELECT thread_id FROM wb.shared_thread_history WHERE cid=?", (cid,))}
    packets = {r["id"]: json.loads(r["record"]) for r in conn.execute("SELECT id,record FROM wb.project_handoffs")}
    affected = {key for key, p in packets.items() if any(item["cid"] == cid for item in packet_links(p))}
    # Follow old nested packets that carried only thread_id.
    while True:
        linked = {key for key, p in packets.items() if key not in affected and not p.get("source_tracking") and
                  any(ref.get("thread_id") in threads | affected for ref in p.get("citations", []))}
        if not linked:
            return threads, affected
        affected.update(linked)
