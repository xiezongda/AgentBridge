"""Read-only adapter for Antigravity app and CLI transcripts, without model calls."""

from collections import Counter
from contextlib import closing, contextmanager
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urlsplit

if __package__:
    from .audit_antigravity_transcripts import FULL, HOSTS, MODEL, SHORT, USER, signature, valid_row
else:
    from audit_antigravity_transcripts import FULL, HOSTS, MODEL, SHORT, USER, signature, valid_row


@contextmanager
def _metadata(path):
    # Never let SQLite create a journal or shared-memory file beside a source DB.
    # With live WAL pages, read a private copy including the WAL, not a stale main DB.
    wal = path.with_name(path.name + "-wal")
    before = signature((path, wal))
    with TemporaryDirectory(prefix="agentbridge-metadata-") as tmp:
        if before[1] and before[1][0]:
            local = Path(tmp) / path.name
            shutil.copyfile(path, local)
            shutil.copyfile(wal, Path(tmp) / wal.name)
            uri = local.as_uri() + "?mode=rw"
        else:
            uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            db.row_factory = sqlite3.Row
            yield db
    if before != signature((path, wal)):
        raise ValueError("读取期间会话目录已变化，请在对话停止写入后重试")

def _catalog(path):
    if not path.is_file():
        return {}
    with _metadata(path) as db:
        table = db.execute("SELECT type FROM sqlite_master WHERE name='conversation_summaries'").fetchone()
        if not table or table[0] != "table":
            raise ValueError("会话目录结构不匹配")
        columns = {r[1] for r in db.execute("PRAGMA table_info(conversation_summaries)")}
        flags = "".join(", " + col for col in ("archived", "deleted") if col in columns)
        return {row["conversation_id"]: dict(row) for row in db.execute(
            "SELECT conversation_id, title, workspace_uris, project_id, parent_conversation_id "
            + flags + " FROM conversation_summaries")}


def _directory(uri):
    if uri.lower().startswith("file:"):
        parsed = urlsplit(uri)
        uri = ("//" + parsed.netloc if parsed.netloc else "") + unquote(parsed.path)
    path = re.sub(r"^/([a-zA-Z]:/)", r"\1", uri.replace("\\", "/")).rstrip("/")
    return path


def _key(path):
    value = _directory(path)
    return value.casefold() if re.match(r"^[a-zA-Z]:/|^//", value) else value


def _rules(config):
    if not config:
        return {}, {}
    data = json.loads(Path(config).read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or set(data) - {"folders", "overrides"}:
        raise ValueError("归类文件只接受 folders 和 overrides")
    folders, manual = data.get("folders", {}), data.get("overrides", {})
    if not isinstance(folders, dict) or not isinstance(manual, dict):
        raise ValueError("项目归类映射格式错误")
    if any(not isinstance(names, list) or not names for names in manual.values()):
        raise ValueError("每条手动归类需要一个非空的项目名列表")
    for name in [*folders.values(), *(n for group in manual.values() for n in group)]:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("项目名不可为空")
    return {_key(k): v.strip() for k, v in folders.items()}, manual


def _classify(cid, meta, folders, manual):
    raw = meta.get("workspace_uris")
    locs = json.loads(raw) if raw else []
    if not isinstance(locs, list) or not all(isinstance(p, str) for p in locs):
        raise ValueError("会话工作目录格式异常")
    paths = [_directory(p) for p in locs if p]
    if cid in manual:
        names = [v.strip() for v in manual[cid]]
        basis = "会话指定"
    else:
        names = [folders.get(_key(p)) or PurePosixPath(p).name for p in paths]
        basis = "目录映射" if any(_key(p) in folders for p in paths) else "工作目录"
    names = list(dict.fromkeys(n for n in names if n))
    if not names:
        names, basis = ["未归类"], "缺少工作目录，待确认"
    if len(names) > 1:
        basis += " · 同属 " + "、".join(names[1:])
    return names, basis, paths


def _request(text):
    # The metadata and settings blocks are injected by the host. Preserve the
    # user's actual whitespace and any markup within the request.
    if not text.lstrip().startswith("<USER_REQUEST>"):
        return text
    wrapped = re.fullmatch(
        r"\s*<USER_REQUEST>(.*?)</USER_REQUEST>\s*(?:<ADDITIONAL_METADATA>.*)?", text, re.S)
    if not wrapped:
        raise ValueError("用户输入缺少闭合标识，拒绝误收附加元数据")
    return wrapped[1]


def extract(row, number):
    if not valid_row(row):
        raise ValueError
    kind = row["type"]
    if kind not in (USER, MODEL):
        return None
    user = kind == USER
    body = row.get("content", "")
    if user:
        body = _request(body)
    elif not body.strip() and not row.get("media"):
        return None
    if "\x00" in body or (row.get("model") is not None and not isinstance(row["model"], str)):
        raise ValueError
    return dict(line=number, step=row["step_index"], created_at=row["created_at"],
               role="user" if user else "assistant", status=row["status"],
               model="" if user else row.get("model") or "",
               body=body, media_count=len(row.get("media", [])),
               clipped=int("content" in row.get("truncated_fields", [])))


def _messages(path, stats):
    with path.open("rb") as stream:
        for number, raw in enumerate(stream, 1):
            try:
                row = json.loads(raw.decode("utf-8-sig" if number == 1 else "utf-8"))
                message = extract(row, number)
                stats["events"] += 1
                if message is not None:
                    yield message
            except (ValueError, TypeError, RecursionError):
                raise ValueError(f"日志结构异常，{path.parents[2].name} / {path.name} 第 {number} 行") from None


def _sources(root):
    result = {}
    for host in HOSTS:
        brain = root / host / "brain"
        for folder in sorted(brain.glob("*/.system_generated/logs")):
            source = next((folder / name for name in (FULL, SHORT) if (folder / name).is_file()), None)
            if source:
                if not source.resolve().is_relative_to(brain.resolve()):
                    raise ValueError("日志路径越出原会话目录")
                result[host, folder.parents[1].name] = source
    return result


def conversations(root, config, stats: Counter, *, catalogs=None):
    folders, manual = _rules(config)
    sources = _sources(root)
    if not sources:
        raise ValueError("未找到可导入的 Antigravity 会话")
    before = signature(sources.values())
    if catalogs is None:
        catalogs = {h: _catalog(root / h / "conversation_summaries.db") for h in HOSTS}
    for (host, key), path in sources.items():
        cid = host + ":" + key
        meta = (catalogs.get(host) or {}).get(key, {})
        names, basis, paths = _classify(cid, meta, folders, manual)
        stats["with_workspace"] += int(bool(paths))
        stats["no_metadata"] += int(not meta)
        stats["short_only"] += int(path.name == SHORT)
        parent = meta.get("parent_conversation_id")
        if parent:
            stats["child"] += 1
        before_rows = stats["events"]
        messages = list(_messages(path, stats))
        if before_rows == stats["events"]:
            raise ValueError(f"空日志 {cid}")
        title = (meta.get("title") or "").strip()
        if not title:
            first = next((m["body"] for m in messages if m["role"] == "user" and m["body"].strip()), "")
            # Display label only. Indexed message bodies are never shortened.
            label = " ".join(first.split())
            title = (label[:64] + ("…" if len(label) > 64 else "")) or key[:8]
        if parent:
            title = "【子任务】" + title
        stats["no_visible"] += int(not messages)
        stats["unclassified"] += int(names == ["未归类"])
        stats[host] += 1
        yield dict(cid=cid, host=host, title=title, parent=(host + ":" + parent) if parent else "",
                   native_project=meta.get("project_id") or "", paths=json.dumps(paths, ensure_ascii=False),
                   project=names[0], basis=basis, source=str(path.relative_to(root))), names, messages
    if sources != _sources(root) or before != signature(sources.values()):
        raise ValueError("读取期间日志发生变化，本轮未替换历史库")
