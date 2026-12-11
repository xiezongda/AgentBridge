"""Persist review drafts separately from the Workbench workflow database."""

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from uuid import uuid4

from .formatter import DEFAULT_PREFIX


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _draft_string(value, field):
    if not isinstance(value, str):
        raise ValueError(f"{field} 必须是文本。")
    return value


def _decision(value, *, allow_edit=True, allow_resume=False):
    if not isinstance(value, dict):
        raise ValueError("审阅决定必须是对象。")
    status = value.get("status", "pending")
    resumable_statuses = ("pending", "accept", "reject")
    statuses = (*resumable_statuses, "edit") if allow_edit else resumable_statuses
    if status not in statuses:
        raise ValueError("无效的审阅决定。")
    decision = {
        "status": status,
        "edited_text": _draft_string(value.get("edited_text", ""), "改写内容"),
        "note": _draft_string(value.get("note", ""), "批注"),
    }
    if allow_resume and "resume_status" in value:
        resume_status = value["resume_status"]
        if resume_status not in resumable_statuses:
            raise ValueError("无效的条目恢复决定。")
        decision["resume_status"] = resume_status
    return decision


def _normalize_state(review, state):
    mode = state.get("mode", "incremental")
    if mode not in ("incremental", "full"):
        raise ValueError("无效的反馈模式。")
    draft = state.get("feedback_draft")
    if draft is not None:
        _draft_string(draft, "反馈草稿")
    rework_items = state.get("rework_items", [])
    if not isinstance(rework_items, list) or any(not isinstance(item, str) for item in rework_items):
        raise ValueError("局部重做条目必须是 ID 列表。")
    cards = {card["id"]: card for card in review["cards"]}
    card_states = state.get("cards", {})
    if not isinstance(card_states, dict) or card_states.keys() - cards.keys():
        raise ValueError("审阅状态包含未知条目。")
    normalized = {}
    for card_id, value in card_states.items():
        decision = _decision(value, allow_resume=True)
        segment_states = value.get("segments", {})
        segment_ids = {seg["id"] for seg in cards[card_id]["segments"] if seg["kind"] != "equal"}
        if not isinstance(segment_states, dict) or segment_states.keys() - segment_ids:
            raise ValueError(f"{card_id} 的审阅状态包含未知子项。")
        decision["segments"] = {seg_id: _decision(seg) for seg_id, seg in segment_states.items()}
        normalized[card_id] = decision
    return {
        "overall": _decision(state.get("overall", {}), allow_edit=False),
        "cards": normalized,
        "mode": mode,
        "prefix": _draft_string(state.get("prefix", DEFAULT_PREFIX), "反馈前缀"),
        "feedback_draft": draft,
        "rework_items": list(dict.fromkeys(rework_items)),
        "rework_instruction": _draft_string(state.get("rework_instruction", ""), "重做说明"),
    }


def _comparable_cards_content(review):
    fields = ("id", "source_id", "before", "after")
    return [{key: card[key] for key in fields} for card in review["cards"]]


class ReviewStore:
    """One atomic UTF-8 JSON document per session, with a cross-process revision check."""

    def __init__(self, directory):
        self.directory = Path(directory)

    @contextmanager
    def _locked(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        with (self.directory / ".lock").open("a+b") as lock:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX)
            # Closing the file descriptor releases the OS lock even if the operation fails.
            yield

    def _path(self, session_id):
        if not re.fullmatch(r"[0-9a-f]{32}", session_id):
            raise ValueError("修订审阅会话 ID 无效。")
        return self.directory / f"{session_id}.json"

    @staticmethod
    def _read(path):
        return json.loads(path.read_text(encoding="utf-8"))

    def _sessions(self):
        paths = sorted(self.directory.glob("*.json"), key=lambda path: path.stat().st_mtime_ns, reverse=True)
        return (self._read(path) for path in paths)

    def _get(self, session_id):
        path = self._path(session_id)
        if not path.is_file():
            raise ValueError("修订审阅会话不存在。")
        return self._read(path)

    def _write(self, session):
        path = self._path(session["session_id"])
        temporary = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=self.directory,
                                    suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(session, stream, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def create(self, review, title=None, *, paper_key=None):
        with self._locked():
            if paper_key is not None:
                for existing in self._sessions():
                    if existing.get("paper_key") == paper_key:
                        previous = existing["review"]
                        if (_comparable_cards_content(previous) != _comparable_cards_content(review)
                                or previous.get("assembly") != review.get("assembly")):
                            continue
                        merged_cards = [
                            {**new_card, "segments": old_card["segments"]}
                            for old_card, new_card in zip(previous["cards"], review["cards"])
                        ]
                        merged_review = {**review, "cards": merged_cards}
                        if previous != merged_review:
                            existing.update(review=merged_review, revision=existing["revision"] + 1, updated_at=_now())
                            self._write(existing)
                        return existing
            now = _now()
            session = {
                "session_id": uuid4().hex,
                "title": title or "修订审阅",
                "review": review,
                "state": _normalize_state(review, {}),
                "revision": 0,
                "created_at": now,
                "updated_at": now,
            }
            if paper_key is not None:
                session["paper_key"] = paper_key
            self._write(session)
            return session

    def get(self, session_id):
        with self._locked():
            return self._get(session_id)

    def snapshot(self, session_id=None):
        if session_id is None and not self.directory.is_dir():
            return {"session": None, "sessions": []}
        with self._locked():
            session = self._get(session_id) if session_id is not None else None
            recent = []
            for item in self._sessions():
                if session is None:
                    session = item
                recent.append({key: item[key] for key in ("session_id", "title", "revision", "updated_at")})
                if len(recent) >= 30:
                    break
            return {"session": session, "sessions": recent}

    def save(self, session_id, state, revision):
        with self._locked():
            session = self._get(session_id)
            state = _normalize_state(session["review"], state)
            if state == session["state"]:
                return session
            if revision != session["revision"]:
                raise ValueError("此会话已在另一审阅视图中更新。请重新载入后再保存。")
            session.update(state=state, revision=revision + 1, updated_at=_now())
            self._write(session)
            return session
