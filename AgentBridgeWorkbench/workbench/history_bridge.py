"""MCP access to the index associated with this Workbench and explicit thread handoff."""

from contextlib import closing
import sqlite3
import sys

from .graph import REFERENCE_SCOPE
from .history_api import history_path
from .history_queries import read_history, search_history
from .history_reader import History
from .session_runtime import _bounded_reference, _CONTEXT_CHARS, _CONTEXT_ITEM_CHARS, _CONTEXT_TURNS


def _reference(index, args, snapshot, redact):
    # Use the same reference budget as Workbench turns. Bound only after redaction.
    window = read_history(index, {
        "cid": args["cid"], **({"line": args["line"]} if "line" in args else {}),
        "before": _CONTEXT_TURNS - 1, "after": 0, "max_chars": sys.maxsize,
    }, redact)
    messages = list(reversed(window["messages"]))
    # Several consecutive model messages can separate the last request from the anchor.
    if not any(item["role"] == "user" for item in messages) and window["previous_line"] is not None:
        prior = index.conn.execute(
            "SELECT max(line) FROM messages WHERE cid=? AND line<=? AND role='user'",
            (window["cid"], window["previous_line"]),
        ).fetchone()[0]
        if prior is not None and _CONTEXT_TURNS > 1:
            request = read_history(index, {
                "cid": window["cid"], "line": prior, "before": 0, "max_chars": sys.maxsize,
            }, redact)
            messages[-1] = request["messages"][0]
    # Each item carries its own provenance when older context falls out of the prompt.
    originals = []
    for item in messages:
        source = f'{window["cid"]} L{item["line"]}'
        role = "user" if item["role"] == "user" else "assistant"
        if item["status"] == "ERROR":
            role += ", error"
        if item["clipped"]:
            role += ", source clipped"
        originals.append(f'[Archived {role} | {source}] ' + (item["body"] or "（无文字）"))
    excerpts = _bounded_reference(originals)
    return {
        "cid": window["cid"], "line": window["line"], "host": window["host"], "project": window["project"],
        "snapshot": snapshot, "excerpts": excerpts,
        "lines": [m["line"] for m in messages[:len(excerpts)]],
        "abridged": excerpts != originals or any(m["clipped"] for m in messages),
        "other_messages": window["total"] - len(excerpts),
        "context_limits": {"items": _CONTEXT_TURNS, "item_chars": _CONTEXT_ITEM_CHARS,
                           "total_chars_including_scope": _CONTEXT_CHARS},
    }


def history_tool(store, name, args, redact, *, history_project=None):
    path = history_path(store)
    if path is None or not path.is_file():
        raise ValueError("未找到当前工作台的历史快照。请先在对应工作台建立历史索引。")
    try:
        with closing(History(path)) as index:
            index.conn.execute("BEGIN")
            summary = index.summary()
            snapshot = summary["built_utc"]
            if "snapshot" in args and args["snapshot"] != snapshot:
                raise ValueError("历史快照已变化，请重新检索并核对消息位置。")
            params = {key: value for key, value in args.items() if key != "snapshot"}
            common = {"snapshot": snapshot, "reference_scope": REFERENCE_SCOPE}
            if "sync" in summary:
                common["sync"] = summary["sync"]
            if name == "search_history":
                page = search_history(index, params, redact)
                end = params.get("offset", 0) + len(page["rows"])
                return {**common, **page, "projects": index.projects(scope=params.get("scope", "active")),
                        "next_offset": end if end < page["total"] else None}
            if name == "read_history":
                return {**common, **read_history(index, params, redact)}
            if name != "continue_history" or params.get("action", "preview") not in {"preview", "create"}:
                raise ValueError("无效的历史接续操作。")
            reference = _reference(index, params, snapshot, redact)
            # A conversation can be deliberately classified under more than one project.
            if history_project is not None and not index.conn.execute(
                "SELECT 1 FROM projects WHERE cid=? AND project=?", (reference["cid"], history_project)
            ).fetchone():
                raise ValueError("历史来源与当前项目不符。")
    except (sqlite3.Error, OSError, TypeError, KeyError, RecursionError):
        raise ValueError("无法读取当前工作台的历史快照，请检查索引状态。") from None

    result = {**common, "reference": reference, "action": params.get("action", "preview")}
    if result["action"] == "create":
        # No paths, current input, approval state or execution parameters are imported.
        title = f'历史接续 · {reference["project"]} · {reference["cid"][-8:]} · 第 {reference["line"]} 行'
        thread_id, reused = store.history_thread(title, reference)
        result.update(thread_id=thread_id, reused=reused)
    return result
