"""Search and read visible history by stable conversation ID and original log line."""

from .history_api import _validate_search, _valid_text


def _integer(args, name, default, minimum, maximum=None):
    value = args.get(name, default)
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        bounds = f"{minimum} 至 {maximum}" if maximum is not None else f"不小于 {minimum}"
        raise ValueError(f"{name} 必须是{bounds}的整数。")
    return value


def session_info(index, cid, scope="active"):
    """Return the public session metadata, without filesystem or importer details."""
    if not _valid_text(cid) or not cid.strip():
        raise ValueError("请提供有效的历史会话 ID。")
    if scope not in ("active", "archived"):
        raise ValueError("无效的历史范围。")
    try:
        session = index.conn.execute(
            "SELECT cid,title,project,host,parent,v.state AS visibility FROM sessions JOIN history_visibility v USING(cid) "
            "WHERE cid=? AND v.state=?", (cid, scope)
        ).fetchone()
    except UnicodeError:
        raise ValueError("历史会话 ID 无效。") from None
    if session is None:
        raise ValueError("未找到该历史会话。")
    return dict(session)


def search_history(index, args, redact):
    """Search literal text, or return the latest visible message per conversation."""
    if not isinstance(args, dict):
        raise ValueError("历史搜索参数无效。")
    limit = _integer(args, "limit", 10, 1, 50)
    error = _validate_search(args)
    if error:
        raise ValueError(error)
    try:
        total, hits = index.search(**{"scope": "active", **args, "limit": limit}, redact=redact)
    except UnicodeError:
        raise ValueError("历史搜索文字无效。") from None

    fields = ("cid", "line", "host", "visibility", "project", "parent", "snippet", "model", "role",
              "created_at", "status", "media_count", "clipped", "match_offset", "body_chars")
    rows = [{**{key: hit[key] for key in fields}, "title": redact(hit["title"])} for hit in hits]
    return {"total": total, "rows": rows}


def read_history(index, args, redact):
    """Read a window of visible messages. Character positions refer to redacted text."""
    if not isinstance(args, dict):
        raise ValueError("历史读取参数无效。")
    before = _integer(args, "before", 2, 0, 20)
    after = _integer(args, "after", 0, 0, 20)
    char_offset = _integer(args, "char_offset", 0, 0)
    max_chars = _integer(args, "max_chars", 4000, 1)
    session = session_info(index, args.get("cid"), args.get("scope", "active"))
    cid = session["cid"]

    # Tool and system events create gaps in source line numbers. Only fetch message
    # bodies for the selected window, even in conversations with very long replies.
    lines = [row[0] for row in index.conn.execute(
        "SELECT line FROM messages WHERE cid=? ORDER BY line", (cid,))]
    if not lines:
        raise ValueError("该历史会话没有可见消息。")
    line = _integer(args, "line", lines[-1], 1)
    try:
        focus = lines.index(line)
    except ValueError:
        raise ValueError("未找到该日志行对应的可见消息。") from None
    start = max(0, focus - before)
    stop = min(len(lines), focus + after + 1)

    messages = []
    for row in index.conn.execute(
        "SELECT line,role,model,status,created_at,body,media_count,clipped FROM messages "
        "WHERE cid=? AND line BETWEEN ? AND ? ORDER BY line",
        (cid, lines[start], lines[stop - 1]),
    ):
        body = redact(row["body"])
        offset = char_offset if row["line"] == line else 0
        if offset > len(body):
            raise ValueError("char_offset 超出焦点消息的字符范围。")
        end = offset + max_chars
        messages.append({
            **dict(row), "body": body[offset:end], "body_chars": len(body),
            "char_offset": offset, "next_char_offset": end if end < len(body) else None,
        })
    return {
        **session, "title": redact(session["title"]), "line": line, "total": len(lines),
        "previous_line": lines[start - 1] if start else None,
        "next_line": lines[stop] if stop < len(lines) else None,
        "messages": messages,
    }
