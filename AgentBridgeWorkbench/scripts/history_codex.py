"""Read only user submissions and final answers from local Codex rollout events."""

from datetime import datetime, timezone
import json
from pathlib import Path
import re


def session_header(path, *, include_exec=False):
    """Return safe routing metadata. A partial header must be retried, not skipped."""
    with Path(path).open("rb") as stream:
        raw = stream.readline()
    if not raw.endswith(b"\n"):
        raise ValueError("Codex 会话头尚未写完")
    try:
        row = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeError, ValueError, RecursionError):
        raise ValueError("Codex 会话头无法解析") from None
    if not isinstance(row, dict) or row.get("type") != "session_meta" or not isinstance(row.get("payload"), dict):
        raise ValueError("缺少 Codex 会话头")
    meta = row["payload"]
    source = meta.get("source")
    kind = meta.get("thread_source")
    if kind not in (None, "user") or meta.get("agent_path") or meta.get("agent_role"):
        return None
    if source == "exec":
        if not include_exec or kind != "user":
            return None
    elif source not in ("vscode", "cli", "appServer", "app_server"):
        return None
    key = meta.get("id") or meta.get("session_id")
    cwd = meta.get("cwd") or ""
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", key) or not isinstance(cwd, str):
        raise ValueError("Codex 会话 ID 或工作目录无效")
    return {"id": key, "cwd": cwd, "source": source}


_AUTO = ("# AGENTS.md instructions for ", "<environment_context>", "<permissions instructions>",
         "<skills_instructions>", "<subagent_notification>", "<turn_aborted>", "<INSTRUCTIONS>")


def _parts(item):
    text, media = [], 0
    for part in item.get("content") or []:
        if not isinstance(part, dict):
            continue
        kind = str(part.get("type")).lower()
        if kind in ("text", "input_text", "output_text") and isinstance(part.get("text"), str):
            text.append(part["text"])
        elif kind in ("image", "local_image", "input_image", "localimage"):
            media += 1
    return "".join(text), media


def _timestamp(value):
    try:
        time = datetime.fromisoformat(value)
        if time.tzinfo is None:
            raise ValueError
        return time.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    except (ValueError, TypeError, OverflowError):
        raise ValueError("Codex 可见消息的时间戳无效") from None


def extract(row, line, state):
    """Consume a complete JSONL row. Persist only small routing flags, never text.

    response_item includes injected context, model inputs, hidden reasoning and
    tool traffic. Only the user-facing event stream is authoritative here.
    """
    if not isinstance(row, dict):
        raise ValueError("Codex 日志行无效")
    payload = row.get("payload")
    if not isinstance(payload, dict):
        return None
    if row.get("type") == "turn_context":
        if isinstance(payload.get("model"), str):
            state["model"] = payload["model"]
        return None
    if row.get("type") != "event_msg":
        return None

    kind = payload.get("type")
    if kind == "task_started":
        attr = payload.get("turn_attribution") or {}
        state["background"] = not isinstance(attr, dict) or bool(attr.get("initiating_agent_path")) or (
            attr.get("turn_trigger") not in (None, "composer", "user", "user_input", "cli", "queued")
        )
        state["answered"] = False
        state.pop("user_format", None)
        state.pop("user_id", None)
        return None
    if state.get("background"):
        return None

    item_id, media = None, 0
    if kind == "item_completed":
        item = payload.get("item")
        if not isinstance(item, dict) or item.get("type") not in ("UserMessage", "AgentMessage"):
            return None
        user = item["type"] == "UserMessage"
        if not user and item.get("phase") != "final_answer":
            return None
        body, media = _parts(item)
        if isinstance(item.get("id"), str):
            item_id = item["id"]
    elif kind in ("user_message", "agent_message"):
        user = kind == "user_message"
        if not user and payload.get("phase") not in (None, "final_answer"):
            return None
        body = payload.get("message") or ""
        media = sum(len(payload[k]) for k in ("images", "local_images") if isinstance(payload.get(k), list))
    elif kind == "task_complete":
        # Older writers may provide the final answer only here. New writers
        # repeat the completed AgentMessage; keep its original source line.
        user, body = False, payload.get("last_agent_message") or ""
    else:
        return None

    if not isinstance(body, str) or "\0" in body:
        raise ValueError("Codex 消息正文无效")
    if user:
        if body.lstrip().startswith(_AUTO):
            return None
        if body.lstrip().startswith("# Files mentioned by the user:") and "\n## My request:" in body:
            body = body.partition("\n## My request:")[2].removeprefix("\n")
        if not state.get("answered") and state.get("user_format") not in (None, kind):
            return None
        if item_id and state.get("user_id") == item_id:
            return None
    elif state.get("answered"):
        return None
    if not body.strip() and not media:
        return None
    created = _timestamp(row.get("timestamp"))
    if user:
        state.update(user_format=kind, user_id=item_id)
    state["answered"] = not user
    return {"line": line, "step": line, "created_at": created,
            "role": "user" if user else "assistant", "status": "DONE",
            "model": "" if user else state.get("model", ""),
            "body": body, "media_count": media, "clipped": 0}
