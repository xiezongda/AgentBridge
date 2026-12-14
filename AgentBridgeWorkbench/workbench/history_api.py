"""Read the local history snapshot associated with this Workbench database."""

from contextlib import closing
from http import HTTPStatus
from pathlib import Path
import sqlite3

from .history_reader import History
from .project_memory import list_memories, review_memory


def history_path(store):
    # Use the actual main database even when create_server receives an open store.
    # An in-memory store has no associated snapshot.
    with store._lock:
        filename = store._conn.execute("PRAGMA database_list").fetchone()["file"]
    if filename:
        return Path(filename).parent / "data" / "antigravity_history" / "history.sqlite3"
    return None


def _valid_text(value):
    return isinstance(value, str) and "\0" not in value


def _validate_search(data):
    fields = {"query", "host", "role", "project", "scope"}
    if data.keys() - fields - {"limit", "offset"} or not all(
        _valid_text(data.get(key, "")) for key in fields
    ):
        return "历史搜索参数无效。"
    if data.get("scope", "active") not in ("active", "archived"):
        return "历史检索只接受正常会话或明确指定的归档。"
    if data.get("host", "") not in ("", "antigravity", "antigravity-cli", "codex"):
        return "历史来源无效。"
    if data.get("role", "") not in ("", "user", "assistant"):
        return "消息角色无效。"
    limit, offset = data.get("limit", 50), data.get("offset", 0)
    if type(limit) is not int or not 1 <= limit <= 200:
        return "每页条数 limit 必须是 1 至 200 的整数，默认 50。"
    if type(offset) is not int or not 0 <= offset < 2**63:
        return "起始位置 offset 必须是非负的 64 位有符号整数。"
    return None


def memory_query(store, args):
    return list_memories(history_path(store), **args)


def _memory_request(path, parts, data):
    if parts in (["memories"], ["memory-list"]):
        fields = {"project", "status", "kind", "query", "limit", "offset"}
        if parts == ["memory-list"]:
            fields.update(("cid", "include_inactive"))
        if data.keys() - fields:
            return {"error": "项目记忆查询参数无效。"}, HTTPStatus.BAD_REQUEST
        data = {**data, "management": parts == ["memory-list"]}
        func = list_memories
    else:
        required = {"memory_id", "revision", "snapshot", "action"}
        if not required <= data.keys() or data.keys() - required - {"text", "supersedes"}:
            return {"error": "请核对记忆、版本和审阅操作。"}, HTTPStatus.BAD_REQUEST
        func = review_memory
    try:
        return func(path, **data), HTTPStatus.OK
    except (TypeError, UnicodeError, RecursionError, OverflowError):
        return {"error": "项目记忆参数格式错误。"}, HTTPStatus.BAD_REQUEST
    except ValueError as exc:
        return {"error": str(exc)}, HTTPStatus.BAD_REQUEST


def read_history(path, parts, data):
    if parts in (["memories"], ["memory-list"], ["review"]):
        return _memory_request(path, parts, data)
    if parts == ["summary"]:
        if data:
            return {"error": "历史概览不接受参数。"}, HTTPStatus.BAD_REQUEST
    elif parts == ["search"]:
        error = _validate_search(data)
        if error:
            return {"error": error}, HTTPStatus.BAD_REQUEST
    elif parts == ["messages"]:
        if (set(data) not in ({"cid"}, {"cid", "scope"}) or not _valid_text(data["cid"]) or not data["cid"].strip()
                or data.get("scope", "active") not in ("active", "archived")):
            return {"error": "请提供有效的历史会话 ID。"}, HTTPStatus.BAD_REQUEST
    else:
        return {"error": "找不到历史查询接口。"}, HTTPStatus.NOT_FOUND

    try:
        if path is None or not path.is_file():
            return {"error": "未找到本地历史索引，请先生成历史索引。"}, HTTPStatus.NOT_FOUND
        with closing(History(path)) as index:
            if parts == ["summary"]:
                return {**index.summary(), "projects": index.projects()}, HTTPStatus.OK
            if parts == ["search"]:
                total, rows = index.search(**{"scope": "active", **data})
                return {"total": total, "rows": rows}, HTTPStatus.OK
            messages = index.messages(data["cid"], scope=data.get("scope", "active"))
            if not messages:
                return {"error": "未找到该历史会话。"}, HTTPStatus.NOT_FOUND
            return {"messages": messages}, HTTPStatus.OK
    except (sqlite3.Error, OSError, TypeError, ValueError, RecursionError):
        return {"error": "无法读取本地历史索引，请检查索引状态。"}, HTTPStatus.SERVICE_UNAVAILABLE
