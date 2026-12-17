"""Compact task evidence shared by all workflow clients and model adapters.

No lookup by latest project, process, model or directory. A task relationship
is established by a continuation, a shared thread or a pinned source record.
"""

from itertools import chain
from pathlib import Path
import json
import os
import re
import stat

from .storage import ConflictError

# File names are candidates in already-redacted input/results. Never enumerate a
# user's tree, open a file, follow a link or forward file contents for this.
_PATH = re.compile(
    r"(?<![\w.\\/:~-])((?:[A-Za-z]:[\\/]|/)?(?:[\w.@+-]+[\\/])*[\w@+-][\w.@+-]*\.[a-zA-Z][a-zA-Z0-9]{0,11})"
    r"(?![\w\\/]|\.\w)"
)
# A quoted path may contain spaces. A sentence mentioning two paths is not
# itself a candidate. Ignore URLs, including their file-like fragments.
_TOKENS = re.compile(
    r"""(?:https?|file)://[^\s<>]+|[\x60"'](?P<quoted>[^\x60"'\r\n]+?\.[a-zA-Z][a-zA-Z0-9]{0,11})[\x60"']"""
    r"|" + _PATH.pattern, re.I,
)
_RISK = re.compile(r"风险|待办|未完成|阻塞|失败|未通过|需核实|下一步|P[0-2]\b|TODO|FAIL|BLOCK|risk|next steps?", re.I)
_CRITICAL = re.compile(r"\bP0\b|阻塞|致命|critical|blocker", re.I)
_MARKER = "上次结果只作背景，以当前要求和文件为准。旧结论需复核，旧审批不生效。优先核对相关改动和未解决项，按需检查依赖。"
_DEFAULT_FILES = 32


def _file_budget():
    try:
        return max(0, int(os.environ.get("AGENTBRIDGE_REUSE_MAX_FILES", _DEFAULT_FILES)))
    except ValueError:
        return _DEFAULT_FILES


def _directory(metadata):
    value = metadata.get("workdir")
    if not isinstance(value, str) or not value or value.startswith(("\\\\", "//")):
        return None
    root = Path(value)
    if not root.is_absolute() or root.parent == root:
        return None
    try:
        if root.resolve(strict=True) == root and root.is_dir():
            return root
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def _path(root, name):
    if not isinstance(name, str) or not name or name.startswith(("\\", "//")):
        return None
    path = Path(name.replace("\\", "/"))
    if path.is_absolute():
        if not path.is_relative_to(root):
            return None
        path = path.relative_to(root)
    if not path.parts or path.anchor or any(
        part.startswith(".") or ":" in part or part.endswith((" ", ".")) or
        part.casefold() in {"node_modules", "__pycache__", "credentials.json", "auth.json"}
        for part in path.parts
    ) or path.suffix.casefold() in {".key", ".pem", ".sqlite", ".sqlite3", ".pfx", ".p12"}:
        return None
    return path.as_posix()


def _stamp(root, name):
    # None means unknown, [] means not present. File metadata is only a hint.
    if _path(root, name) != name:
        return None
    current = root
    try:
        for part in Path(name).parts:
            current = current / part
            if os.name == "nt" and current.is_reserved():
                return None
            info = current.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return None
        if stat.S_ISREG(info.st_mode):
            return [info.st_ino, info.st_size, info.st_mtime_ns]
    except FileNotFoundError:
        return []
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (tuple, list, dict)):
        for item in value.values() if isinstance(value, dict) else value:
            yield from _strings(item)


def _names(root, value):
    for text in _strings(value):
        if (" " in text and ("/" in text or "\\" in text)
                and re.fullmatch(r"(?:[a-zA-Z]:)?[\w@.+/\\ -]+\.[a-zA-Z][a-zA-Z0-9]{0,11}", text)):
            whole = _path(root, text)
            if whole and _stamp(root, whole):
                yield whole
                continue
        for match in _TOKENS.finditer(text):
            raw = match["quoted"] or match[2]
            if raw and (name := _path(root, raw)):
                yield name


def snapshot(meta, output):
    """Record mentioned paths before and after execution, inside the lease."""
    root = _directory(meta)
    limit = _file_budget()
    if root is None or not limit:
        return {}
    prior = meta.get("reuse", {}).get("files", {})
    start = meta.get("task_start_files", {})
    candidates = (output, meta["history"][-1]["user_message"])
    stamps, seen = {}, set()
    limited = bool(start.get("limited"))
    # Keep the files known before any execution. Changes made *during* a fix
    # must still be visible to the next reviewer once the fix has completed.
    known = chain(start.get("stamps", {}), *prior.values())
    for name in chain(known, _names(root, candidates)):
        if name in seen:
            continue
        seen.add(name)
        if len(stamps) >= limit:
            limited = True
            break
        value = _stamp(root, name)
        if value is not None:
            stamps[name] = value
    during = [name for name, previous in start.get("stamps", {}).items()
              if name in stamps and stamps[name] != previous]
    return {"stamps": stamps, "during": during, "limit": limit,
            "limited": limited}


def _changes(source):
    meta = source["metadata"]
    root = _directory(meta)
    baseline = meta.get("task_files") or {}
    limit = _file_budget()
    if root is None or not limit:
        return {}, False
    if not baseline:
        # Older sessions have no baseline. Their file names are useful hints,
        # never evidence that an edit did (or did not) happen.
        names = []
        for name in _names(root, evidence(source.get("output"))):
            if name not in names and _stamp(root, name) is not None:
                names.append(name)
            if len(names) > limit:
                break
        return ({"unknown": names[:limit]} if names else {}), len(names) > limit
    files = {}
    for i, (name, then) in enumerate(baseline.get("stamps", {}).items()):
        if i >= limit:
            return files, True
        now = _stamp(root, name)
        if now is None:
            status = "unknown"
        elif now == then:
            status = "during" if name in baseline.get("during", ()) else "stable" if now else "missing"
        else:
            status = "removed" if not now else "added" if not then else "changed"
        files.setdefault(status, []).append(name)
    return files, bool(baseline.get("limited"))


_FINDING_KEYS = frozenset({
    "issues", "findings", "risks", "blockers", "unresolved", "next_steps", "failed_checks",
    "问题", "风险", "待处理", "未解决", "下一步", "阻塞项",
})


def summarize(output, summary, excerpt):
    """Prefer explicit findings and pending work over the start of a long report."""
    lines = [" ".join(line.split()) for line in summary.splitlines() if line.strip()] if isinstance(summary, str) else []
    findings = []
    if isinstance(output, dict):
        for key, value in output.items():
            if key.casefold() in _FINDING_KEYS and value:
                for item in value if isinstance(value, list) else [value]:
                    findings.append(key + " " + excerpt(item, 265))
    if not lines:
        if not findings:
            return excerpt(summary, 550)
        lines = [excerpt(summary, 265)]
    findings.extend(line for line in lines if _RISK.search(line))
    combined = " ".join(dict.fromkeys([*lines, *findings]))
    if len(combined) <= 550:
        return combined
    lead = excerpt(" ".join(lines), 265)
    # Reuse this same digest in the following handoff. Reading the raw prefix
    # again would lose a critical finding near the end of an earlier review.
    ordered = sorted(dict.fromkeys(findings), key=lambda line: not _CRITICAL.search(line))

    def focus(line):
        match = _CRITICAL.search(line) or _RISK.search(line)
        if match and match.start() > 80:
            line = "…" + line[match.start() - 30:]
        return excerpt(line, 130)

    tail = " ".join(focus(line) for line in ordered if line not in lead)
    return lead + " … " + excerpt(tail or lines[-1][-260:], 265)


_EXCLUDED = frozenset({
    "checkpoint", "checkpoint_id", "write_approval", "human_feedback", "gate_decisions", "decision",
    "approval", "approved", "approvals", "decisions", "thread_context", "continuation_context",
    "history", "messages", "memory_references", "raw_prompt", "user_input", "system_prompt",
    "continuation_feedback", "tool_calls", "tool_receipts", "trace", "active_bindings", "model_overrides",
})


def evidence(value):
    """Keep task results separate from control data, conversation dumps and old gates."""
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return value

    def clean(item):
        if isinstance(item, dict):
            return {k: clean(v) for k, v in item.items() if k.casefold() not in _EXCLUDED}
        if isinstance(item, list):
            return [clean(v) for v in item]
        return item

    try:
        return clean(value)
    except RecursionError:
        return "上次结果嵌套过深，请查阅原记录。"


def reference(record):
    """An opaque record pointer for callers, with no prompt, CLI id or approval."""
    meta = record["metadata"]
    if (record["status"] == "completed" and not meta.get("thread_id") and meta.get("workdir")
            and record["workflow_snapshot"].get("format_version") == 3 and record.get("output") is not None
            and not (isinstance(record["output"], dict) and record["output"].get("offline_demo") is True)):
        return {"session_id": record["session_id"], "revision": record["revision"]}
    return None


def matching_scope(source, target, *, allow_unbound=False):
    meta = source["metadata"]
    if meta.get("project_id") != target.get("project_id") or meta.get("thread_id") != target.get("thread_id"):
        return False
    if allow_unbound and not meta.get("workdir") and not target.get("workdir"):
        return True
    root = _directory(target)
    return root is not None and root == _directory(meta)


def linked_source(store, ref, target):
    if (not isinstance(ref, dict) or set(ref) != {"session_id", "revision"}
            or not isinstance(ref["session_id"], str) or not ref["session_id"].strip()
            or type(ref["revision"]) is not int or ref["revision"] < 0):
        raise ValueError("reuse_from 需要上次已完成会话返回的 session_id 和 revision。")
    if target.get("thread_id"):
        raise ValueError("已使用共享会话，请勿同时传入 reuse_from。")
    source = store.get_v3_session(ref["session_id"])
    if source is None or reference(source) != ref:
        raise ConflictError("复用来源已变化或未完成。请重新核对原会话，不能自动改用其他记录。")
    if not matching_scope(source, target):
        raise ConflictError("复用来源的项目或工作目录与本轮不符，不能跨目录传递。")
    return source


def packet(source, kind, output, summary, excerpt):
    """One compact briefing plus file evidence. Neither is workflow input."""
    meta = source["metadata"]
    files, limited = _changes(source)
    result = summarize(output, summary, excerpt)
    task = excerpt(evidence(meta["history"][-1].get("user_message")), 100) if kind != "linked" else ""
    entries = [_MARKER + ("\n上次任务：" + task if task else "") + "\n上次结果：" + result]
    labels = (("during", "上次执行期间变动"), ("changed", "上次完成后有变化"), ("added", "已出现"), ("removed", "已移除"),
              ("missing", "未找到"), ("unknown", "需核对"), ("stable", "元数据相同"))
    changes = [label + " " + "、".join(files[key]) for key, label in labels if files.get(key)]
    if changes:
        entries.append("仅比较上次提及的文件大小、修改时间和文件标识，不能证明内容未变或覆盖全部改动。"
                       + ("已达跟踪上限。" if limited else "") + "\n" + "\n".join(changes))
    elif kind == "linked":
        entries.append("上次没有可比对的文件记录，请核对本次涉及的文件。")
    details = {
        "kind": kind, "session_id": source["session_id"], "revision": source["revision"],
        "turn": meta["turn"], "harness": meta.get("harness") or "Workbench", "flow_id": source["flow_id"],
        "files": files, "files_limited": limited,
        "file_limit": min((meta.get("task_files") or {}).get("limit", _file_budget()), _file_budget()),
        "summary_compacted": result != excerpt(summary, max(551, len(result) + 1)),
    }
    return entries, details, result


def delivery(info, trace):
    """Report only records represented in a model prompt, not cache hits."""
    nodes = [
        {"node_id": row["node_id"], "entries": min(info["entries"], row["reference_entries_sent"])}
        for row in trace if row.get("type") == "model" and row.get("model_launched")
        and "reference_entries_sent" in row
    ]
    return {**info, "nodes": nodes}


def compact_result(session):
    """Opt-in transport view. Preserve output and leave every approval and failure intact."""
    if session.get("status") != "completed":
        return session
    omitted = [key for key in ("workflow_snapshot", "trace", "history", "gate_decisions", "legacy_turn",
                               "checkpoint") if key in session]
    return {**{k: v for k, v in session.items() if k not in omitted}, "omitted_fields": omitted}
