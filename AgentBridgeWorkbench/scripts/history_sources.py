"""Local source signals for the incremental importer. Never write client metadata."""

from functools import lru_cache
from pathlib import Path
import re
import sqlite3

from .history_antigravity import _metadata, signature
from workbench.history_state import observe


# Persist which independent evidence actually existed for this conversation.
_FILE = 1
_CATALOG = 2
_ANNOTATION = 4


def _flag(value):
    if value in (None, 0, "0", "false"):
        return False
    if value in (1, "1", "true"):
        return True
    raise ValueError("未知的会话状态值。")


@lru_cache(maxsize=1)
def _codex_index(path, stamp):
    # Use a stable private snapshot for an open WAL. Retain only ID + lifecycle
    # flags, never the user's prompts, titles or credentials from the client DB.
    with _metadata(path) as db:
        columns = {r[1] for r in db.execute("PRAGMA table_info(threads)")}
        if not {"id", "archived"} <= columns:
            raise ValueError("不支持此版本的 Codex 会话目录。")
        deleted = "deleted" if "deleted" in columns else "0"
        return {r[0]: (_flag(r[1]), _flag(r[2])) for r in db.execute(
            f"SELECT id,archived,{deleted} FROM threads")}


def _codex_flags(home):
    matches = []
    for path in home.glob("state_*.sqlite"):
        if m := re.fullmatch(r"state_(\d+)\.sqlite", path.name):
            matches.append((int(m[1]), path))
    if not matches:
        return None
    path = max(matches)[1]
    if not path.resolve().is_relative_to(home):
        raise ValueError("会话目录超出本机配置。")
    stamp = tuple(signature((path, path.with_name(path.name + "-wal"))))
    return _codex_index(path, stamp)


def _exists(path):
    try:
        path.stat()
        return True
    except FileNotFoundError:
        return False


def _annotation(folder, key):
    # Textproto ConversationAnnotations has a top-level optional bool archived.
    # In particular, a title mentioning 'archived: true' is not a signal.
    path = folder / "annotations" / (key + ".pbtxt")
    if not _exists(path):
        return None
    if not path.resolve().is_relative_to(folder):
        raise ValueError("标注路径不在会话目录内。")
    before = signature([path])
    content = path.read_text(encoding="utf-8-sig")
    fields = [line for line in content.splitlines() if re.match(r"^\s*archived\b", line)]
    if before != signature([path]) or not content.strip() or len(fields) > 1:
        raise ValueError("会话标注正在更新。")
    if not fields:
        return False
    flag = re.fullmatch(r"\s*archived\s*:\s*(true|false|0|1)\s*[,;]?\s*(?:#.*)?", fields[0])
    if not flag:
        raise ValueError("会话标注格式无法识别。")
    return flag[1] in ("true", "1")


def _root_id(folder):
    stat = folder.stat()
    return f"{folder}:{stat.st_dev}:{stat.st_ino}"


class SourceMonitor:
    def __init__(self, gemini, home, catalogs, errors):
        self.gemini, self.home, self.catalogs = gemini, home, catalogs
        self.errors = errors
        self.codex = None
        if home:
            try:
                self.codex = _codex_flags(home)
            except (OSError, sqlite3.Error, ValueError):
                errors.append("codex:metadata_busy")

    def _probe(self, host, key, old, path):
        codex = host == "codex"
        folder = self.home if codex else self.gemini / host
        root = _root_id(folder)
        seen = old["observed"] if old else 0
        if old and old["root"] and old["root"] != root and not path:
            return "missing", "root_changed", old["root"], seen
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", key):
            raise ValueError("会话 ID 不适合本地路径。")
        directory = folder / ("sessions" if codex else "brain")
        if not directory.is_dir():
            raise OSError("来源目录不可用。")
        if codex:
            catalog = self.codex
            known = catalog is not None and key in catalog
            archived, deleted = catalog[key] if known else (False, False)
            if path and path.relative_to(folder).parts[0] == "archived_sessions":
                archived = True
            present = bool(path)
        else:
            catalog = self.catalogs.get(host)
            known = catalog is not None and key in catalog
            meta = catalog[key] if known else {}
            deleted = _flag(meta.get("deleted"))
            flag = _annotation(folder, key)
            archived = flag is True or _flag(meta.get("archived"))
            if flag is not None:
                seen |= _ANNOTATION
            if seen & _ANNOTATION and flag is None and not (folder / "annotations").is_dir() and path:
                raise OSError("标注目录不可用。")
            native = folder / "conversations"
            present = any(_exists(native / (key + ext)) for ext in (".db", ".pb"))
            if present:
                seen |= _FILE
            if seen & _FILE and not native.is_dir():
                raise OSError("原会话目录不可用。")
        if known:
            seen |= _CATALOG
        if deleted:
            return "deleted", "client_deleted", root, seen
        lost_catalog = bool(seen & _CATALOG and not known)
        lost_file = bool(seen & _FILE and not present)
        # A client may remove its index entry but leave the rollout on disk.
        # Old Antigravity logs with neither a client DB nor a summary also need
        # quarantine when other native records show this is not a log-only install.
        orphan = (not codex and not known and not present and catalog is not None
                  and native.is_dir() and (any(native.glob("*.db")) or any(native.glob("*.pb"))))
        if not path or lost_file or lost_catalog or orphan:
            # A missing transcript is not by itself proof of deletion. In particular
            # never turn a disconnected drive, unreadable catalog or filter into trash.
            uncertain = (f"{host}:metadata_busy" in self.errors or
                         any(issue.startswith(host + ":") and issue.count(":") == 1 for issue in self.errors)
                         or (lost_catalog and catalog is None))
            if uncertain:
                # A busy metadata writer should not interrupt healthy, unchanged sessions.
                if old and path and present and not archived and old["native"] == "active":
                    return "active", "client_active", root, seen
                if old and old["native"] == "archived" and path and present:
                    return "archived", "client_archive", root, seen
                return "missing", "unavailable", root, seen
            if (lost_catalog or lost_file) and not present and not known:
                return "deleted", "source_removed", root, seen
            if known or (present and not codex):
                return "missing", "log_unavailable" if not path else "metadata_mismatch", root, seen
            # Log-only installations lack a second signal. Quarantine at the
            # first miss, then move to recoverable trash on the next healthy scan.
            if old and old["root"] == root and old["reason"] in ("first_miss", "repeated_miss"):
                return "deleted", "repeated_miss", root, seen
            return "missing", "first_miss", root, seen
        if archived:
            return "archived", "client_archive", root, seen
        if old and old["native"] == "archived" and f"{host}:metadata_busy" in self.errors:
            return "archived", "client_archive", root, seen
        return "active", "client_active", root, seen

    def probe(self, cid, old, path=None):
        host, key = cid.split(":", 1)
        try:
            result = self._probe(host, key, old, path)
        except (OSError, ValueError, RuntimeError):
            result = "missing", "unavailable", old["root"] if old else "", old["observed"] if old else 0
        native, reason, root, seen = result
        if native == "missing":
            self.errors.append(cid + ":missing_source")
            if old and old["native"] == "deleted":
                native, reason = old["native"], old["reason"]
        return native, reason, root, seen

    def update(self, conn, cid, old, path=None, *, updated=False, result=None):
        return observe(conn, cid, old, *(result or self.probe(cid, old, path)), updated=updated)
