"""Apply and verify a Workbench-approved Markdown paper operation."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import difflib
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import stat
import sys
from tempfile import NamedTemporaryFile, gettempdir


APPROVAL_SCHEMA = "readonly_record_v1"
MANIFEST = "paper_manifest.md"
CHANGELOG = "revisions/changelog.md"
PENDING = "revisions/.transactions/pending.json"
SHA256 = re.compile(r"[0-9a-f]{64}")
IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
WINDOWS_RESERVED = re.compile(r"(?i)(?:con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])")


class TransactionError(ValueError):
    """The approval or current files do not permit the transaction."""


@dataclass(frozen=True)
class Approval:
    root: Path
    op_id: str
    record_sha256: str
    proposal: dict
    author_input: object


@dataclass(frozen=True)
class Plan:
    root: Path
    baselines: dict[str, bytes | None]
    writes: dict[str, bytes]
    receipt: dict


@dataclass(frozen=True)
class Revision:
    baselines: dict[str, bytes | None]
    section_id: str
    writes: dict[str, bytes]
    decisions: list[dict]
    diff_path: str
    decision_notes: list[str]


def _json_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def _digest(contents):
    return hashlib.sha256(contents).hexdigest()


def _require_digest(value, field):
    if not isinstance(value, str) or SHA256.fullmatch(value) is None:
        raise TransactionError(f"{field} must be a lowercase SHA256")
    return value


def _identifier(value, field):
    if not isinstance(value, str) or IDENTIFIER.fullmatch(value) is None:
        raise TransactionError(f"{field} requires a simple identifier")
    return value


def _object(value, field):
    if not isinstance(value, dict):
        raise TransactionError(f"{field} must be a JSON object")
    return value


def _relative(value):
    if not isinstance(value, str):
        raise TransactionError("File path must be a string")
    for component in value.split("/"):
        if (not component or component in {".", ".."} or component.endswith((".", " "))
                or any(char in '<>:"\\|?*' or ord(char) < 32 for char in component)
                or WINDOWS_RESERVED.fullmatch(component.split(".")[0].rstrip(" "))):
            raise TransactionError(f"Unsafe project-relative path {value!r}")
    return value


def _path(root, relative):
    path = root / _relative(relative)
    if path.resolve() != path:
        raise TransactionError(f"Path uses a link or escapes the project: {relative}")
    return path


def _read(root, relative):
    path = _path(root, relative)
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _text(contents, field):
    try:
        return contents.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TransactionError(f"{field} requires UTF-8") from exc


def _load_approval(approval_dir, op_id, record_sha256):
    _require_digest(op_id, "op_id")
    _require_digest(record_sha256, "record_sha256")
    path = Path(approval_dir).expanduser().resolve() / f"{op_id}.json"
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError as exc:
        raise TransactionError(f"Frozen approval not found for {op_id}") from exc
    if not stat.S_ISREG(mode) or mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH):
        raise TransactionError("Frozen approval must be a read-only regular file")
    raw = path.read_bytes()
    if _digest(raw) != record_sha256:
        raise TransactionError("Frozen approval file hash does not match the runtime handoff")
    record = _object(json.loads(_text(raw, "approval record")), "approval record")
    unsigned = {key: value for key, value in record.items() if key != "op_id"}
    if (raw != _json_bytes(record) or record.get("op_id") != op_id
            or _digest(_json_bytes(unsigned)) != op_id or record.get("schema") != APPROVAL_SCHEMA):
        raise TransactionError("Frozen approval identity does not match the requested operation")
    choice = _object(record.get("user_choice"), "user_choice")
    if choice.get("decision") != "approve":
        raise TransactionError("The manuscript operation requires an approved decision")
    workdir = record.get("workdir")
    if not isinstance(workdir, str) or not Path(workdir).is_absolute():
        raise TransactionError("Frozen approval requires an absolute workdir")
    root = Path(workdir).resolve(strict=True)
    if root != Path(workdir) or not root.is_dir():
        raise TransactionError("Frozen workdir must be a paper project directory")
    return Approval(root, op_id, record_sha256, _object(record.get("preview"), "preview"),
                    choice.get("user_input"))


@contextmanager
def _project_lock(root):
    lock_id = _digest(os.path.normcase(str(root)).encode("utf-8"))
    # Lock metadata lives outside the manuscript tree, including on a drift rejection.
    lock_path = Path(gettempdir()) / f"agentbridge-paper-{lock_id}.lock"
    with lock_path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)


def _protected_files(proposal):
    source = _object(proposal.get("source"), "source")
    source_path = _relative(source.get("path"))
    protected = {source_path: _require_digest(source.get("sha256"), "source.sha256")}
    seen = {source_path.casefold()}
    for path, digest in _object(proposal.get("evidence"), "evidence").items():
        path = _relative(path)
        if path.casefold() in seen:
            raise TransactionError(f"Duplicate protected path {path}")
        seen.add(path.casefold())
        protected[path] = _require_digest(digest, f"evidence hash for {path}")
    return source_path, protected


def _read_protected(root, protected, source_path):
    source = None
    for path, digest in protected.items():
        contents = _read(root, path)
        if contents is None or _digest(contents) != digest:
            raise TransactionError(f"Protected file drift: {path}")
        if path == source_path:
            source = contents
    return source


def _baselines(proposal):
    baselines = {}
    seen = set()
    for path, snapshot in _object(proposal.get("baselines"), "baselines").items():
        path = _relative(path)
        if path.casefold() in seen:
            raise TransactionError(f"Duplicate baseline path {path}")
        seen.add(path.casefold())
        if snapshot is None:
            baselines[path] = None
            continue
        snapshot = _object(snapshot, f"Baseline for {path}")
        text = snapshot.get("text")
        digest = _require_digest(snapshot.get("sha256"), f"Baseline SHA256 for {path}")
        if not isinstance(text, str):
            raise TransactionError(f"Frozen baseline requires exact UTF-8 text: {path}")
        contents = text.encode("utf-8")
        if _digest(contents) != digest:
            raise TransactionError(f"Frozen baseline text and SHA256 disagree: {path}")
        baselines[path] = contents
    for path in (MANIFEST, CHANGELOG):
        if path not in baselines:
            raise TransactionError(f"Missing baseline for {path}")
    return baselines


def _new_file(baselines, path):
    if baselines.setdefault(path, None) is not None:
        raise TransactionError(f"Expected an unused output path: {path}")


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise TransactionError(f"Duplicate author input key: {key}")
        value[key] = item
    return value


def _decision_rows(author_input):
    if isinstance(author_input, str) and author_input.strip():
        try:
            author_input = json.loads(author_input, object_pairs_hook=_unique_object)
        except json.JSONDecodeError as exc:
            raise TransactionError("Author input must be a JSON object with decisions") from exc
    if author_input is None or isinstance(author_input, str) and not author_input.strip():
        return []
    rows = _object(author_input, "Author input").get("decisions")
    if not isinstance(rows, list):
        raise TransactionError("Author input requires a decisions list")
    return [_object(row, "Author decision") for row in rows]


def _partition(proposal, source, baselines, rows):
    if rows:
        raise TransactionError("Partition approval applies to the approved ranges as a whole")
    sections = proposal.get("sections")
    if not isinstance(sections, list) or not sections:
        raise TransactionError("Partition requires a nonempty, ordered sections list")
    end = 0
    ids = []
    seen = set()
    writes = {}
    for section in sections:
        section = _object(section, "Partition section")
        section_id = _identifier(section.get("section_id"), "section_id")
        if section_id.casefold() in seen:
            raise TransactionError(f"Duplicate section: {section_id}")
        seen.add(section_id.casefold())
        ids.append(section_id)
        start, stop = section.get("start_byte"), section.get("end_byte")
        if type(start) is not int or type(stop) is not int or not 0 <= start == end < stop <= len(source):
            raise TransactionError(f"Section ranges must cover the source byte-for-byte: {section_id}")
        contents = source[start:stop]
        _text(contents, f"Section {section_id}")
        part = f"parts/{section_id}.md"
        original = f"revisions/{section_id}/00_partition_orig.md"
        for path in (part, original):
            _new_file(baselines, path)
            writes[path] = contents
        end = stop
    if end != len(source):
        raise TransactionError("Section ranges omit the end of the source manuscript")
    return ids, writes


def _indexed_rows(rows, field):
    indexed = {}
    for row in rows:
        row = _object(row, field)
        item = _identifier(row.get("id"), f"{field} id")
        if item in indexed:
            raise TransactionError(f"Duplicate {field} id: {item}")
        indexed[item] = row
    return indexed


def _change_span(text, before, item):
    start = text.find(before)
    if start < 0 or text.find(before, start + 1) >= 0:
        raise TransactionError(f"Change {item} requires a unique exact match in the frozen section")
    return start, start + len(before)


def _revised_text(text, changes, rows):
    if not isinstance(changes, list) or not changes:
        raise TransactionError("A revision requires a nonempty changes list")
    proposals = _indexed_rows(changes, "proposed change")
    decisions = _indexed_rows(rows, "author decision")
    if proposals.keys() != decisions.keys():
        raise TransactionError("Author approval must decide every proposed change exactly once")
    applied = []
    effective = []
    waived = []
    summary = []
    for item, change in proposals.items():
        before, after = change.get("before"), change.get("after")
        if not isinstance(before, str) or not before or not isinstance(after, str):
            raise TransactionError(f"Proposed change {item} requires exact before and after strings")
        author = decisions[item]
        decision = author.get("decision")
        entry = {"id": item, "decision": decision}
        if decision == "WAIVE":
            reason = author.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                raise TransactionError(f"WAIVE requires an author reason for {item}")
            entry["reason"] = reason
            waived.append((item, before))
        elif decision in ("ACCEPT", "MERGE"):
            replacement = after
            if decision == "MERGE":
                replacement = author.get("text")
                if not isinstance(replacement, str):
                    raise TransactionError(f"MERGE requires exact author text for {item}")
            start, stop = _change_span(text, before, item)
            applied.append((start, stop, replacement))
            if replacement != before:
                effective.append((start, stop, item))
        else:
            raise TransactionError(f"Invalid author decision for {item}")
        summary.append(entry)
    if effective:
        for item, before in waived:
            start, stop = _change_span(text, before, item)
            for changed_start, changed_stop, changed_item in effective:
                if start < changed_stop and changed_start < stop:
                    raise TransactionError(
                        f"WAIVE change {item} overlaps approved change {changed_item} in the frozen section"
                    )
    fragments = []
    end = 0
    for start, next_end, replacement in sorted(applied):
        if start < end:
            raise TransactionError("Approved changes overlap in the frozen section")
        fragments.extend((text[end:start], replacement))
        end = next_end
    fragments.append(text[end:])
    return "".join(fragments).encode("utf-8"), summary


def _revision(approval):
    proposal = approval.proposal
    operation_type = proposal["operation_type"]
    baselines = _baselines(proposal)
    rows = _decision_rows(approval.author_input)
    section_id = _identifier(proposal.get("section_id"), "section_id")
    sequence = proposal.get("sequence")
    if type(sequence) is not int or not 1 <= sequence <= 999999:
        raise TransactionError("Revision sequence must be a positive integer up to 999999")
    part = f"parts/{section_id}.md"
    baseline = baselines.get(part)
    if baseline is None:
        raise TransactionError(f"Missing current section baseline for {part}")
    after, summary = _revised_text(_text(baseline, part), proposal.get("changes"), rows)
    stem = f"revisions/{section_id}/{sequence:02d}_{operation_type}_{approval.op_id}"
    revision = f"{stem}.md"
    _new_file(baselines, revision)
    writes = {revision: after}
    if after != baseline:
        writes[part] = after
    notes = _decision_notes(summary, proposal["changes"], rows)
    return Revision(baselines, section_id, writes, summary, f"{stem}.diff", notes)


def _decision_notes(decisions, changes, rows):
    descriptions = {"ACCEPT": "采用建议文本", "MERGE": "采用作者指定文本", "WAIVE": "保留原文"}
    author_reasons = {row["id"]: row.get("reason") for row in rows}
    lines = ["# 作者决定"]
    for item, change in zip(decisions, changes, strict=True):
        item_id, decision = item["id"], item["decision"]
        lines.append(f"# {item_id} {decision} — {descriptions[decision]}")
        proposed_reason = change.get("reason") if decision != "WAIVE" else None
        reason_fields = (("提案理由", proposed_reason), ("作者理由", author_reasons[item_id]))
        reasons = [(label, reason) for label, reason in reason_fields
                   if isinstance(reason, str) and reason.strip()]
        if not reasons:
            lines.append("#   理由未填写")
        for label, reason in reasons:
            lines.append(f"#   {label}")
            lines.extend(f"#     {line}" for line in reason.splitlines())
    return lines


def _unified_diff(path, before, after, *, legacy_format):
    # Patch records are LF-delimited. Keep bare CR bytes in the line content.
    # Partition and previously recorded revisions retain their original receipt format.
    before_lines = before.splitlines(keepends=True) if legacy_format else BytesIO(before)
    after_lines = after.splitlines(keepends=True) if legacy_format else BytesIO(after)
    line_endings = (b"\n", b"\r") if legacy_format else (b"\n",)
    lines = difflib.diff_bytes(
        difflib.unified_diff, before_lines, after_lines,
        f"a/{path}".encode("utf-8"), f"b/{path}".encode("utf-8"),
    )
    chunks = []
    for line in lines:
        chunks.append(line)
        if not line.endswith(line_endings):
            chunks.append(b"\n\\ No newline at end of file\n")
    return b"".join(chunks).decode("utf-8")


def _append_record(baseline, title, lines):
    baseline = baseline or b""
    first_line = baseline.splitlines(keepends=True)[:1]
    newline = "\r\n" if first_line and first_line[0].endswith(b"\r\n") else "\n"
    prefix = baseline
    if not prefix:
        prefix = f"# {title}{newline}".encode("utf-8")
    if not prefix.endswith(newline.encode("utf-8")):
        prefix += newline.encode("utf-8")
    return prefix + (newline + newline.join(lines) + newline).encode("utf-8")


def _summary_lines(op_id, operation_type, sections, protected, source_path, decisions):
    lines = [f"## `{op_id}`", "", f"- 操作 `{operation_type}`",
             f"- 源稿 `{source_path}`，SHA256 `{protected[source_path]}`",
             "- 章节 " + "、".join(f"`{section}`" for section in sections)]
    for item in decisions:
        if "reason" in item:
            lines.append(f"- `{item['id']}` WAIVE:")
            lines.extend(f"  > {line}" for line in item["reason"].splitlines())
        else:
            lines.append(f"- `{item['id']}` `{item['decision']}`")
    return lines


def _plan(approval, revision=None, *, legacy_revision=False):
    proposal = approval.proposal
    operation_type = proposal.get("operation_type")
    if operation_type not in ("partition", "revise", "author_polish"):
        raise TransactionError("operation_type must be partition, revise, or author_polish")
    source_path, protected = _protected_files(proposal)
    source = _read_protected(approval.root, protected, source_path)
    decisions = []
    if operation_type == "partition":
        baselines = _baselines(proposal)
        rows = _decision_rows(approval.author_input)
        sections, writes = _partition(proposal, source, baselines, rows)
    else:
        if revision is None:
            revision = _revision(approval)
        baselines = revision.baselines.copy()
        sections = [revision.section_id]
        writes = revision.writes.copy()
        decisions = revision.decisions
    write_diff = revision is not None and not legacy_revision
    diff = "".join(_unified_diff(path, baselines[path] or b"", after, legacy_format=not write_diff)
                   for path, after in writes.items() if path.startswith("parts/"))
    lines = _summary_lines(approval.op_id, operation_type, sections, protected, source_path, decisions)
    if write_diff:
        _new_file(baselines, revision.diff_path)
        notes = "\n".join(revision.decision_notes) + "\n"
        contents = notes + "\n" + diff if diff else "# 正文未改动\n\n" + notes
        writes[revision.diff_path] = contents.encode("utf-8")
        lines.append(f"- 差异文件 `{revision.diff_path}`")
    writes[MANIFEST] = _append_record(baselines[MANIFEST], "论文清单", lines)
    writes[CHANGELOG] = _append_record(baselines[CHANGELOG], "修订日志", lines)
    receipt_path = f"revisions/.transactions/{approval.op_id}/receipt.json"
    tracked = baselines | writes
    aliases = {}
    for path in (*tracked, *protected, receipt_path, PENDING):
        alias = path.casefold()
        if alias in aliases and (aliases[alias] != path or path in writes
                                 or path in (receipt_path, PENDING)):
            raise TransactionError(f"Protected or aliased transaction path: {path}")
        aliases[alias] = path
        _path(approval.root, path)
    receipt = {
        "status": "written", "op_id": approval.op_id, "record_sha256": approval.record_sha256,
        "operation_type": operation_type, "receipt_path": receipt_path, "protected": protected,
        "files": {path: _digest(data) if data is not None else None for path, data in sorted(tracked.items())},
        "sections": sections, "decisions": decisions, "diff": diff,
    }
    return Plan(approval.root, baselines, writes, receipt)


@contextmanager
def _locked_plan(approval):
    # Reject conflicts in the frozen revision before the project lock can create a file.
    revision = None
    if approval.proposal.get("operation_type") in ("revise", "author_polish"):
        revision = _revision(approval)
    with _project_lock(approval.root):
        plan = _plan(approval, revision)
        if revision is not None:
            # Legacy operations recorded the same approval without a diff artifact.
            existing = _read(plan.root, plan.receipt["receipt_path"])
            if existing is None:
                existing = _read(plan.root, PENDING)
            if existing is not None and existing != _json_bytes(plan.receipt):
                legacy = _plan(approval, revision, legacy_revision=True)
                if existing == _json_bytes(legacy.receipt):
                    plan = legacy
        yield plan


def _atomic_write(path, contents):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, prefix=".paper-tx-", delete=False) as handle:
        staged = Path(handle.name)
        try:
            handle.write(contents)
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            handle.close()
            staged.unlink(missing_ok=True)
            raise
    try:
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def _commit(plan):
    root, receipt = plan.root, plan.receipt
    receipt_path = _path(root, receipt["receipt_path"])
    pending_path = _path(root, PENDING)
    expected_receipt = _json_bytes(receipt)
    previous = _read(root, receipt["receipt_path"])
    pending = _read(root, PENDING)
    if previous is not None:
        if previous != expected_receipt:
            raise TransactionError("Existing receipt disagrees with the frozen approval")
        if pending == expected_receipt:
            pending_path.unlink()
        return receipt

    if pending is not None and pending != expected_receipt:
        raise TransactionError("A different paper operation is pending. Retry its approved operation ID first.")

    current = {}
    for path, baseline in plan.baselines.items():
        contents = _read(root, path)
        replayable = pending is not None and path in plan.writes and contents == plan.writes[path]
        if contents != baseline and not replayable:
            raise TransactionError(f"Baseline drift: {path}")
        current[path] = contents

    changed = []
    if pending is None:
        _atomic_write(pending_path, expected_receipt)
    try:
        for relative, contents in plan.writes.items():
            if current[relative] == contents:
                continue
            _atomic_write(_path(root, relative), contents)
            changed.append(relative)
        _atomic_write(receipt_path, expected_receipt)
    except BaseException:
        # Restore the state seen under the lock. An earlier interrupted run remains replayable.
        for relative in reversed(changed):
            path = _path(root, relative)
            if current[relative] is None:
                path.unlink()
            else:
                _atomic_write(path, current[relative])
        if pending is None:
            pending_path.unlink()
        raise
    pending_path.unlink()
    return receipt


def apply(approval_dir, op_id, record_sha256):
    approval = _load_approval(approval_dir, op_id, record_sha256)
    with _locked_plan(approval) as plan:
        return _commit(plan)


def verify(approval_dir, op_id, record_sha256):
    approval = _load_approval(approval_dir, op_id, record_sha256)
    with _locked_plan(approval) as plan:
        receipt = plan.receipt
        if _read(plan.root, receipt["receipt_path"]) != _json_bytes(receipt):
            raise TransactionError("Receipt disagrees with the independently replayed approval")
        for path, expected in (plan.baselines | plan.writes).items():
            if _read(plan.root, path) != expected:
                raise TransactionError(f"Verified output differs from approved result: {path}")
    return {**receipt, "ok": True, "status": "verified"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("apply", "verify"))
    parser.add_argument("--approval-dir", type=Path, required=True)
    parser.add_argument("--op-id", required=True)
    parser.add_argument("--record-sha256", required=True)
    args = parser.parse_args(argv)
    command = apply if args.command == "apply" else verify
    try:
        result = command(args.approval_dir, args.op_id, args.record_sha256)
    except (OSError, ValueError) as exc:
        status = "blocked" if args.command == "apply" else "verification_failed"
        sys.stdout.buffer.write(_json_bytes({"status": status, "ok": False, "error": str(exc)}) + b"\n")
        return 1
    sys.stdout.buffer.write(_json_bytes(result) + b"\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
