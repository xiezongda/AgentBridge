"""Preflight, apply, and verify a Workbench Markdown paper operation."""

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
SECTION_MERGE = "section_merge"
PATCH = "patch"
REVISION_TYPES = ("revise", "author_polish", "direct_apply")
FINAL_TEXT_FIELDS = {"final_text", "final_text_path"}
AUTHOR_DRAFT_FIELDS = {"author_draft_verbatim", "author_draft_path"}
SECTION_MERGE_AUTHOR_FIELDS = FINAL_TEXT_FIELDS | {"mode", "decisions"}
_NO_AUTHOR_INPUT = object()
MANIFEST = "paper_manifest.md"
CHANGELOG = "revisions/changelog.md"
TRANSACTIONS = "revisions/.transactions"
PENDING = f"{TRANSACTIONS}/pending.json"
SHA256 = re.compile(r"[0-9a-f]{64}")
IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
WINDOWS_RESERVED = re.compile(r"(?i)(?:con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])")


class TransactionError(ValueError):
    """The approval or current files do not permit the transaction."""


@dataclass(frozen=True)
class Approval:
    root: Path
    op_id: str
    proposal: dict
    author_input: object
    legacy_record_sha256: str | None = None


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
    provenance: dict[str, str]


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


def _path_key(path):
    return os.path.normcase(path)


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


def _load_approval(approval_dir, op_id, record_sha256=None):
    _require_digest(op_id, "op_id")
    path = Path(approval_dir).expanduser().resolve() / f"{op_id}.json"
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError as exc:
        raise TransactionError(f"Frozen approval not found for {op_id}") from exc
    if not stat.S_ISREG(mode) or mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH):
        raise TransactionError("Frozen approval must be a read-only regular file")
    raw = path.read_bytes()
    record = _object(json.loads(_text(raw, "approval record")), "approval record")
    legacy_sha256 = None
    if _digest(raw) != op_id:
        # Compatibility for an un-restarted server process writing legacy op_id-inside-record handoffs.
        unsigned = {key: value for key, value in record.items() if key != "op_id"}
        if record.get("op_id") != op_id or _digest(_json_bytes(unsigned)) != op_id:
            raise TransactionError("Frozen approval file hash does not match op_id")
        if record_sha256 is not None:
            _require_digest(record_sha256, "record_sha256")
            if _digest(raw) != record_sha256:
                raise TransactionError("Frozen approval file hash does not match record_sha256")
            legacy_sha256 = record_sha256
    if raw != _json_bytes(record) or record.get("schema") != APPROVAL_SCHEMA:
        raise TransactionError("Frozen approval identity does not match the requested operation")
    choice = _object(record.get("user_choice"), "user_choice")
    if choice.get("decision") != "approve":
        raise TransactionError("The manuscript operation requires an approved decision")
    root = _workdir(record.get("workdir"))
    return Approval(root, op_id, _object(record.get("preview"), "preview"), choice.get("user_input"), legacy_sha256)


def _workdir(workdir):
    if not isinstance(workdir, (str, Path)) or not Path(workdir).is_absolute():
        raise TransactionError("Paper transaction requires an absolute workdir")
    path = Path(workdir)
    root = path.resolve(strict=True)
    if root != path or not root.is_dir():
        raise TransactionError("Workdir must be a canonical paper project directory")
    return root


@contextmanager
def _project_lock(root):
    lock_id = _digest(_path_key(root).encode("utf-8"))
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
    seen = {_path_key(source_path): source_path}
    evidence = proposal.get("evidence")
    if evidence is None:
        return source_path, protected
    if isinstance(evidence, list):
        for entry in evidence:
            _relative(entry)
        return source_path, protected
    evidence = _object(evidence, "evidence")
    for path in sorted(_relative(path) for path in evidence):
        raw_digest = evidence[path]
        if raw_digest is None or raw_digest == "":
            continue
        digest = _require_digest(raw_digest, f"evidence hash for {path}")
        alias = _path_key(path)
        if alias in seen:
            if protected[seen[alias]] != digest:
                raise TransactionError(f"Conflicting SHA256 values for protected path {path}")
            continue
        seen[alias] = path
        protected[path] = digest
    return source_path, protected


def _read_protected(root, protected, keep=()):
    retained = {_path_key(path) for path in keep if isinstance(path, str)}
    contents_by_path = {}
    for path, digest in protected.items():
        contents = _read(root, path)
        if contents is None or _digest(contents) != digest:
            raise TransactionError(f"Protected file drift: {path}")
        if _path_key(path) in retained:
            contents_by_path[path] = contents
    return contents_by_path


def _baselines(proposal):
    baselines = {}
    seen = set()
    for path, snapshot in _object(proposal.get("baselines"), "baselines").items():
        path = _relative(path)
        alias = _path_key(path)
        if alias in seen:
            raise TransactionError(f"Duplicate baseline path {path}")
        seen.add(alias)
        if snapshot is None:
            baselines[path] = None
            continue
        snapshot = _object(snapshot, f"Baseline for {path}")
        text = snapshot.get("text")
        if not isinstance(text, str):
            raise TransactionError(f"Frozen baseline requires exact UTF-8 text: {path}")
        contents = text.encode("utf-8")
        if snapshot.get("sha256") is not None:
            digest = _require_digest(snapshot.get("sha256"), f"Baseline SHA256 for {path}")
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
            raise TransactionError(f"Duplicate JSON key: {key}")
        value[key] = item
    return value


def _reject_misplaced_draft_fields(payload, fields):
    if misplaced := payload.keys() & fields:
        names = ", ".join(sorted(misplaced))
        raise TransactionError(f"Use decision=revise to submit new draft fields for review: {names}")


def _author_object(author_input):
    if isinstance(author_input, str) and author_input.strip():
        try:
            author_input = json.loads(author_input, object_pairs_hook=_unique_object)
        except json.JSONDecodeError as exc:
            raise TransactionError("Author input must be a JSON object") from exc
    if author_input is None or isinstance(author_input, str) and not author_input.strip():
        return None
    author = _object(author_input, "Author input")
    _reject_misplaced_draft_fields(author, AUTHOR_DRAFT_FIELDS)
    return author


def _decision_rows(author_input):
    if author_input is None:
        return []
    if FINAL_TEXT_FIELDS & author_input.keys():
        raise TransactionError("Author text requires an explicit section_merge mode")
    rows = author_input.get("decisions")
    if not isinstance(rows, list):
        raise TransactionError("Author input requires a decisions list")
    rows = [_object(row, "Author decision") for row in rows]
    for row in rows:
        _reject_misplaced_draft_fields(row, AUTHOR_DRAFT_FIELDS | FINAL_TEXT_FIELDS)
        if row.get("text") is not None and row.get("decision") != "MERGE":
            raise TransactionError("Use MERGE for explicitly confirmed replacement text or decision=revise for a new draft")
    return rows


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


def _patch_comparison_ids(comparisons, changes, *, infer_missing_ids):
    if not isinstance(comparisons, list):
        raise TransactionError("Patch comparisons must be a list")
    inferred = False
    if infer_missing_ids:
        ids_by_before = {}
        for item, change in changes.items():
            ids_by_before.setdefault(change["before"], []).append(item)
        resolved = []
        for comparison in comparisons:
            comparison = _object(comparison, "comparison")
            if "id" not in comparison:
                before = comparison.get("before")
                matches = ids_by_before.get(before, ()) if isinstance(before, str) else ()
                if len(matches) != 1:
                    raise TransactionError("An unnumbered comparison requires a unique exact before match to a proposed change")
                comparison = {**comparison, "id": matches[0]}
                inferred = True
            resolved.append(comparison)
        comparisons = resolved
    comparisons = _indexed_rows(comparisons, "comparison")
    if comparisons.keys() != changes.keys():
        raise TransactionError("Patch comparisons must match the proposed change IDs exactly")
    for item, change in changes.items():
        comparison = comparisons[item]
        after = comparison.get("after", comparison.get("proposed"))
        if (comparison.get("proposed", after) != after
                or (comparison.get("before"), after) != (change["before"], change["after"])):
            raise TransactionError(
                f"Displayed comparison {item} must match the exact patch before and after text. "
                "Use section_merge if the displayed draft cannot be mapped to the frozen section."
            )
    return list(comparisons) if inferred else None


def _patch_proposal(text, proposal):
    changes = proposal.get("changes")
    if not isinstance(changes, list) or not changes:
        raise TransactionError("A revision requires a nonempty changes list")
    changes = _indexed_rows(changes, "proposed change")
    spans = {}
    for item, change in changes.items():
        before, after = change.get("before"), change.get("after")
        if not isinstance(before, str) or not before or not isinstance(after, str):
            raise TransactionError(f"Proposed change {item} requires exact before and after strings")
        if change.get("proposed", after) != after:
            raise TransactionError(f"Proposed change {item} has conflicting suggestion text")
        spans[item] = _change_span(text, before, item)
    comparison_ids = None
    if "comparisons" in proposal:
        comparison_ids = _patch_comparison_ids(
            proposal["comparisons"], changes, infer_missing_ids=proposal["operation_type"] == "revise"
        )
    return changes, spans, comparison_ids


def _check_proposed_overlaps(spans):
    ordered = sorted(spans, key=spans.__getitem__)
    for previous, item in zip(ordered, ordered[1:]):
        if spans[item][0] < spans[previous][1]:
            raise TransactionError(f"Proposed changes {previous} and {item} overlap in the frozen section")


def _revised_text(text, proposals, spans, rows):
    decisions = _indexed_rows(rows, "author decision")
    if proposals.keys() != decisions.keys():
        raise TransactionError("Author approval must decide every proposed change exactly once")
    applied = []
    effective = []
    waived = []
    summary = []
    for item, change in proposals.items():
        author = decisions[item]
        decision = author.get("decision")
        entry = {"id": item, "decision": decision}
        if decision == "WAIVE":
            reason = author.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                raise TransactionError(f"WAIVE requires an author reason for {item}")
            entry["reason"] = reason
            waived.append(item)
        elif decision in ("ACCEPT", "MERGE"):
            replacement = change["after"]
            if decision == "MERGE":
                replacement = author.get("text")
                if not isinstance(replacement, str):
                    raise TransactionError(f"MERGE requires exact author text for {item}")
            start, stop = spans[item]
            applied.append((start, stop, replacement))
            if replacement != change["before"]:
                effective.append(item)
        else:
            raise TransactionError(f"Invalid author decision for {item}")
        summary.append(entry)
    for item in waived:
        start, stop = spans[item]
        for changed_item in effective:
            changed_start, changed_stop = spans[changed_item]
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


def _section_baseline(proposal, baselines):
    section_id = _identifier(proposal.get("section_id"), "section_id")
    sequence = proposal.get("sequence")
    if type(sequence) is not int or not 1 <= sequence <= 999999:
        raise TransactionError("Revision sequence must be a positive integer up to 999999")
    part = f"parts/{section_id}.md"
    baseline = baselines.get(part)
    if baseline is None:
        raise TransactionError(f"Missing current section baseline for {part}")
    return section_id, sequence, part, baseline


def _operation_type(proposal):
    operation_type = proposal.get("operation_type")
    if operation_type not in ("partition", *REVISION_TYPES, SECTION_MERGE):
        raise TransactionError("operation_type must be partition, revise, author_polish, direct_apply, or section_merge")
    return operation_type


def _section_mode(proposal, author):
    operation_type = proposal["operation_type"]
    source_mode = proposal.get("source_mode", operation_type)
    if source_mode not in REVISION_TYPES or operation_type not in (source_mode, SECTION_MERGE):
        raise TransactionError("source_mode must match the revise, author_polish, or direct_apply route")
    whole_section = operation_type in ("direct_apply", SECTION_MERGE)
    mode = proposal.get("mode", SECTION_MERGE if whole_section else PATCH)
    if mode not in (PATCH, SECTION_MERGE) or (whole_section and mode != SECTION_MERGE):
        raise TransactionError("Revision mode must be patch or section_merge, with direct_apply using section_merge")
    method = SECTION_MERGE if mode == SECTION_MERGE else "per_change"
    if proposal.get("approval_method", method) != method:
        raise TransactionError("Proposal approval_method must match its revision mode")
    author_mode = author.get("mode") if author is not None else None
    if author is not None and SECTION_MERGE in (mode, author_mode):
        unexpected = author.keys() - SECTION_MERGE_AUTHOR_FIELDS
        if unexpected:
            fields = ", ".join(sorted(unexpected))
            raise TransactionError(f"Use decision=revise to submit new draft fields for review: {fields}")
        if mode == SECTION_MERGE and any(
            field not in proposal or author[field] != proposal[field] for field in FINAL_TEXT_FIELDS & author.keys()
        ):
            raise TransactionError("Use decision=revise to submit text that differs from the frozen section")
    if author_mode not in (None, PATCH, SECTION_MERGE) or (mode == SECTION_MERGE and author_mode == PATCH):
        raise TransactionError("Author approval mode must match the proposal or explicitly select section_merge")
    payload = proposal
    if author_mode == SECTION_MERGE:
        if mode == PATCH or FINAL_TEXT_FIELDS & author.keys():
            payload = author
        mode = method = SECTION_MERGE
    elif author is not None and FINAL_TEXT_FIELDS & author.keys():
        raise TransactionError("Author text requires an explicit section_merge mode")
    if mode == PATCH and FINAL_TEXT_FIELDS & proposal.keys():
        raise TransactionError("Final section text requires an explicit section_merge mode")
    provenance = {}
    if "source_mode" in proposal or "approval_method" in proposal or "mode" in proposal or mode == SECTION_MERGE:
        provenance = {"source_mode": source_mode, "approval_method": method}
    return mode, payload, provenance


def _final_contents(payload, author, protected_contents):
    if author is not None and author.get("decisions", []) != []:
        raise TransactionError("section_merge approval replaces the whole section")
    if ("final_text" in payload) == ("final_text_path" in payload):
        raise TransactionError("section_merge requires exactly one of final_text or final_text_path")
    if "final_text" in payload:
        value = payload["final_text"]
        if not isinstance(value, str):
            raise TransactionError("final_text must be exact UTF-8 section text")
        return value.encode("utf-8")
    path = _relative(payload["final_text_path"])
    alias = _path_key(path)
    for protected_path, contents in protected_contents.items():
        if _path_key(protected_path) == alias:
            _text(contents, path)
            return contents
    raise TransactionError(f"final_text_path requires a frozen SHA256 in source or evidence: {path}")


def _revision(approval, author, protected_contents):
    proposal = approval.proposal
    baselines = _baselines(proposal)
    section_id, sequence, part, baseline = _section_baseline(proposal, baselines)
    mode, payload, provenance = _section_mode(proposal, author)
    if mode == SECTION_MERGE:
        after = _final_contents(payload, author, protected_contents)
        summary = []
        notes = ["# 作者批准整节文本"]
        if "final_text_path" in payload:
            notes.append(f"# 定稿文件 {payload['final_text_path']}")
    else:
        text = _text(baseline, part)
        changes, spans, _ = _patch_proposal(text, proposal)
        rows = _decision_rows(author)
        after, summary = _revised_text(text, changes, spans, rows)
        notes = _decision_notes(summary, changes.values(), rows)
    stem = f"revisions/{section_id}/{sequence:02d}_{proposal['operation_type']}_{approval.op_id}"
    revision = f"{stem}.md"
    _new_file(baselines, revision)
    writes = {revision: after}
    if after != baseline:
        writes[part] = after
    return Revision(baselines, section_id, writes, summary, f"{stem}.diff", notes, provenance)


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


def _check_paths(root, tracked, writes, protected, receipt_path=None):
    reserved = (PENDING,) if receipt_path is None else (receipt_path, PENDING)
    aliases = {}
    for path in (*tracked, *protected, *reserved):
        alias = _path_key(path)
        if alias in aliases and (aliases[alias] != path or path in writes or path in reserved):
            raise TransactionError(f"Protected or aliased transaction path: {path}")
        aliases[alias] = path
        _path(root, path)


def _read_baselines(root, baselines, replay_writes=None):
    current = {}
    for path, baseline in baselines.items():
        contents = _read(root, path)
        replayable = replay_writes is not None and path in replay_writes and contents == replay_writes[path]
        if contents != baseline and not replayable:
            raise TransactionError(f"Baseline drift: {path}")
        current[path] = contents
    return current


def preflight(workdir, proposal, *, author_input=_NO_AUTHOR_INPUT):
    """Validate a proposed operation against current files without taking a lock or writing."""
    root = _workdir(workdir)
    proposal = _object(proposal, "proposal")
    operation_type = _operation_type(proposal)
    source_path, protected = _protected_files(proposal)
    baselines = _baselines(proposal)
    author = None if author_input is _NO_AUTHOR_INPUT else _author_object(author_input)
    provenance = {}
    comparison_ids = None
    if operation_type == "partition":
        mode = "partition"
        source = _read_protected(root, protected, (source_path,))[source_path]
        sections, writes = _partition(proposal, source, baselines, _decision_rows(author))
    else:
        section_id, _, part, baseline = _section_baseline(proposal, baselines)
        archive_dir = f"revisions/{section_id}"
        archive_path = _path(root, archive_dir)
        if archive_path.exists() and not archive_path.is_dir():
            raise TransactionError(f"Expected an archive directory: {archive_dir}")
        sections = [section_id]
        mode, payload, provenance = _section_mode(proposal, author)
        protected_contents = _read_protected(root, protected, (payload.get("final_text_path"),))
        if mode == SECTION_MERGE:
            after = _final_contents(payload, author, protected_contents)
            writes = (part,) if after != baseline else ()
        else:
            text = _text(baseline, part)
            changes, spans, comparison_ids = _patch_proposal(text, proposal)
            if author_input is _NO_AUTHOR_INPUT:
                _check_proposed_overlaps(spans)
                writes = (part,)
            else:
                after, _ = _revised_text(text, changes, spans, _decision_rows(author))
                writes = (part,) if after != baseline else ()
    _check_paths(root, baselines, (*writes, MANIFEST, CHANGELOG), protected)
    _read_baselines(root, baselines)
    receipt = {"status": "ready", "ok": True, "operation_type": operation_type, "mode": mode,
               "sections": sections, "protected": protected, **provenance}
    if comparison_ids is not None:
        receipt["comparison_ids"] = comparison_ids
    return receipt


def _plan(approval, revision=None, *, legacy_revision=False):
    proposal = approval.proposal
    operation_type = _operation_type(proposal)
    source_path, protected = _protected_files(proposal)
    decisions = []
    provenance = {}
    if operation_type == "partition":
        baselines = _baselines(proposal)
        rows = _decision_rows(_author_object(approval.author_input))
        source = _read_protected(approval.root, protected, (source_path,))[source_path]
        sections, writes = _partition(proposal, source, baselines, rows)
    else:
        if revision is None:
            author = _author_object(approval.author_input)
            _, payload, _ = _section_mode(proposal, author)
            protected_contents = _read_protected(approval.root, protected, (payload.get("final_text_path"),))
            revision = _revision(approval, author, protected_contents)
        else:
            _read_protected(approval.root, protected)
        baselines = revision.baselines.copy()
        sections = [revision.section_id]
        writes = revision.writes.copy()
        decisions = revision.decisions
        provenance = revision.provenance
    write_diff = revision is not None and not legacy_revision
    diff = "".join(_unified_diff(path, baselines[path] or b"", after, legacy_format=not write_diff)
                   for path, after in writes.items() if path.startswith("parts/"))
    lines = _summary_lines(approval.op_id, operation_type, sections, protected, source_path, decisions)
    if provenance:
        lines += [f"- 来源模式 `{provenance['source_mode']}`", f"- 批准方式 `{provenance['approval_method']}`"]
    if write_diff:
        _new_file(baselines, revision.diff_path)
        notes = []
        if provenance:
            notes += [f"# 来源模式 {provenance['source_mode']}", f"# 批准方式 {provenance['approval_method']}"]
        notes = "\n".join(notes + revision.decision_notes) + "\n"
        contents = notes + "\n" + diff if diff else "# 正文未改动\n\n" + notes
        writes[revision.diff_path] = contents.encode("utf-8")
        lines.append(f"- 差异文件 `{revision.diff_path}`")
    writes[MANIFEST] = _append_record(baselines[MANIFEST], "论文清单", lines)
    writes[CHANGELOG] = _append_record(baselines[CHANGELOG], "修订日志", lines)
    receipt_path = f"revisions/.transactions/{approval.op_id}/receipt.json"
    tracked = baselines | writes
    _check_paths(approval.root, tracked, writes, protected, receipt_path)
    receipt = {
        "status": "written", "op_id": approval.op_id,
        **({"record_sha256": approval.legacy_record_sha256} if approval.legacy_record_sha256 else {}),
        "operation_type": operation_type, "receipt_path": receipt_path, "protected": protected,
        "files": {path: _digest(data) if data is not None else None for path, data in sorted(tracked.items())},
        "sections": sections, "decisions": decisions, "diff": diff,
    }
    if provenance:
        receipt.update(provenance, next_step="await_author_section_signoff")
    return Plan(approval.root, baselines, writes, receipt)


@contextmanager
def _locked_plan(approval):
    # Reject conflicts in the frozen revision before the project lock can create a file.
    revision = None
    if _operation_type(approval.proposal) != "partition":
        author = _author_object(approval.author_input)
        mode, _, _ = _section_mode(approval.proposal, author)
        if mode == PATCH:
            revision = _revision(approval, author, {})
    with _project_lock(approval.root):
        plan = _plan(approval, revision)
        if revision is not None and not revision.provenance:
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

    current = _read_baselines(root, plan.baselines, plan.writes if pending is not None else None)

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


def apply(approval_dir, op_id, record_sha256=None):
    approval = _load_approval(approval_dir, op_id, record_sha256)
    with _locked_plan(approval) as plan:
        return _commit(plan)


def verify(approval_dir, op_id, record_sha256=None):
    approval = _load_approval(approval_dir, op_id, record_sha256)
    with _locked_plan(approval) as plan:
        receipt = plan.receipt
        if _read(plan.root, receipt["receipt_path"]) != _json_bytes(receipt):
            raise TransactionError("Receipt disagrees with the independently replayed approval")
        for path, expected in (plan.baselines | plan.writes).items():
            if _read(plan.root, path) != expected:
                raise TransactionError(f"Verified output differs from approved result: {path}")
    return {**receipt, "ok": True, "status": "verified"}


def _section_ids(value, origin):
    if not isinstance(value, list) or not value:
        raise TransactionError(f"Missing ordered sections in {origin}")
    sections = [_identifier(item, f"section ID in {origin}") for item in value]
    if len({item.casefold() for item in sections}) != len(sections):
        raise TransactionError(f"Duplicate section IDs in {origin}")
    return sections


def _file_observation(root, relative):
    try:
        recorded = _path(root, relative).stat()
    except FileNotFoundError:
        return None
    return [recorded.st_mtime_ns, recorded.st_ctime_ns, recorded.st_size]


def section_context_changed(workdir, inspection):
    """Check the locations read by an inspection for changes since that inspection."""
    root = _workdir(workdir)
    observed = _object(inspection, "section inspection").get("file_observations")
    if not isinstance(observed, dict) or not observed:
        return True
    return any(_file_observation(root, relative) != previous for relative, previous in observed.items())


def _receipt_for_inspection(read_file, relative):
    raw = read_file(relative)
    if raw is None:
        return None
    try:
        receipt = _object(json.loads(_text(raw, relative), object_pairs_hook=_unique_object), relative)
    except json.JSONDecodeError as exc:
        raise TransactionError(f"Invalid transaction receipt: {relative}") from exc
    op_id = _require_digest(receipt.get("op_id"), f"op_id in {relative}")
    expected = f"{TRANSACTIONS}/{op_id}/receipt.json"
    if (receipt.get("status") != "written" or receipt.get("receipt_path") != expected
            or relative not in (PENDING, expected)):
        raise TransactionError(f"Transaction receipt identity disagrees with its path: {relative}")
    receipt["sections"] = _section_ids(receipt.get("sections"), relative)
    if _operation_type(receipt) != "partition" and len(receipt["sections"]) != 1:
        raise TransactionError(f"Revision receipt must identify one section: {relative}")
    for path in (*_object(receipt.get("files"), relative), *_object(receipt.get("protected"), relative)):
        _relative(path)
    return receipt


def _ledger_records(read_file, relative):
    raw = read_file(relative)
    if raw is None:
        return []
    records = re.split(r"(?m)^## `([0-9a-f]{64})`[ \t]*\r?$", _text(raw, relative))
    return list(zip(records[1::2], records[2::2]))


def _manifest_partitions(records):
    partitions = []
    for op_id, body in records:
        if not re.search(r"(?m)^- 操作 `partition`[ \t]*\r?$", body):
            continue
        sections = re.findall(r"(?m)^- 章节 ([^\r\n]+)", body)
        sources = re.findall(r"(?m)^- 源稿 `([^`]+)`，SHA256 `([0-9a-f]{64})`[ \t]*\r?$", body)
        partitions.append((op_id, sections, sources))
    return partitions


def _legacy_partition(record):
    op_id, sections, sources = record
    if len(sections) != 1 or len(sources) != 1:
        raise TransactionError(f"Missing or ambiguous partition order in {MANIFEST}")
    section_ids = sections[0].strip().split("、")
    if any(re.fullmatch(r"`[^`]+`", item) is None for item in section_ids):
        raise TransactionError(f"Invalid ordered sections in {MANIFEST}")
    source_path, source_digest = sources[0]
    return (op_id, _section_ids([item[1:-1] for item in section_ids], MANIFEST),
            _relative(source_path), source_digest)


def _partition_source(read_file, partition, records, originals):
    protected = partition["protected"]
    listed = {path for op_id, _, sources in records if op_id == partition["op_id"]
              for path, digest in sources if protected.get(path) == digest}
    if len(listed) == 1:
        return next(iter(listed))
    if len(protected) == 1:
        return next(iter(protected))
    # Legacy receipts omit the source role when they also list protected evidence paths.
    # The source is the only protected path that can be matched by the partition bytes.
    matches = [path for path in protected if originals is not None and read_file(path) == originals]
    return matches[0] if len(matches) == 1 else None


def _revision_snapshot(receipt):
    section_id = receipt["sections"][0]
    op_id, operation_type = receipt["op_id"], receipt["operation_type"]
    pattern = re.compile(rf"revisions/{section_id}/([0-9]{{2,6}})_{operation_type}_{op_id}\.md")
    matches = [path for path, digest in receipt["files"].items()
               if digest is not None and (match := pattern.fullmatch(path)) and int(match[1]) > 0]
    if len(matches) != 1:
        raise TransactionError(f"Revision receipt must identify one committed archive: {op_id}")
    return matches[0]


def _ledger_section_ops(section_id, records):
    ordered = []
    for op_id, body in records:
        lines = body.splitlines()
        if "- 操作 `partition`" in lines:
            continue
        if f"- 章节 `{section_id}`" in lines:
            ordered.append(op_id)
    return ordered


def _ledger_revision_order(section_id, revisions, records):
    ordered = []
    for op_id, body in records:
        if op_id not in revisions:
            continue
        _, receipt = revisions[op_id]
        lines = body.splitlines()
        if f"- 操作 `{receipt['operation_type']}`" in lines and f"- 章节 `{section_id}`" in lines:
            ordered.append(op_id)
    return ordered


def _latest_revision(section_id, revisions, manifest_records, changelog_records):
    if len(revisions) == 1:
        return next(iter(revisions.values()))
    manifest_order = _ledger_revision_order(section_id, revisions, manifest_records)
    changelog_order = _ledger_revision_order(section_id, revisions, changelog_records)
    shared = set(manifest_order) & set(changelog_order)
    if ([op_id for op_id in manifest_order if op_id in shared]
            != [op_id for op_id in changelog_order if op_id in shared]):
        raise TransactionError(f"Manifest and changelog disagree on committed revision order for {section_id}")
    if any(len(ledger) != len(set(ledger)) for ledger in (manifest_order, changelog_order)):
        raise TransactionError(f"Duplicate committed revision order records for {section_id}")
    # Each witness excludes all of its entries before its own latest commit. A
    # receipt absent from both witnesses may still be the latest and cannot be excluded.
    candidates = set(revisions).difference(manifest_order[:-1], changelog_order[:-1])
    if len(candidates) != 1:
        raise TransactionError(f"Ambiguous latest committed revision for {section_id}")
    return revisions[next(iter(candidates))]


def _line_text(line):
    return line.lstrip("\ufeff").strip()


def _section_title(text, section_id):
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if heading := re.fullmatch(r"#{1,6}[ \t]+(.+?)(?:[ \t]+#+)?", _line_text(line)):
            return heading[1]
        if i + 1 < len(lines) and _line_text(line) and re.fullmatch(r"[=-]+", _line_text(lines[i + 1])):
            return _line_text(line)
    return section_id


def _closing_paragraph(text, path):
    lines = text.splitlines(keepends=True)
    lines.append("")
    start = None
    paragraph = None
    fence = None
    math_end = None
    comment = False
    html_block = None
    table = False
    non_prose = re.compile(r"(?:#{1,6}(?:\s|$)|!\[|\|\s*[^|]+\||\[[^\]]+\]:|(?:[-*_]\s*){3,}$|<(?:img|figcaption|hr)\b)", re.I)
    html_open = re.compile(r"<(figure|table|div|pre|script|style)\b", re.I)
    table_rule = re.compile(r"\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?")
    for i, line in enumerate(lines):
        content = _line_text(line)
        indent = len(re.match(r"[ \t]*", line.lstrip("\ufeff"))[0].expandtabs(4))
        if content and indent >= 4 and not (fence or math_end or comment or html_block or table):
            # Indentation starts code after a blank line and can continue an open paragraph.
            continue
        fence_marker = re.match(r"`{3,}|~{3,}", content)
        if math_end is not None:
            if content.endswith(math_end):
                math_end = None
            content = ""
        elif html_block is not None:
            if f"</{html_block}>" in content.lower():
                html_block = None
            content = ""
        elif not comment and fence_marker:
            marker = fence_marker[0]
            if fence is None:
                fence = marker
            elif marker.startswith(fence) and not content[len(marker):].strip():
                fence = None
            content = ""
        elif fence is not None:
            content = ""
        elif comment or content.startswith("<!--"):
            comment = "-->" not in content
            content = ""
        elif match := html_open.match(content):
            tag = match[1].lower()
            if f"</{tag}>" not in content.lower():
                html_block = tag
            content = ""
        elif content.startswith(("$$", r"\[")):
            closer = "$$" if content.startswith("$$") else r"\]"
            if not content[2:].endswith(closer):
                math_end = closer
            content = ""
        elif table and "|" in content:
            content = ""
        else:
            table = ("|" in content and i + 1 < len(lines)
                     and table_rule.fullmatch(_line_text(lines[i + 1])) is not None)
            if table:
                content = ""
        if re.fullmatch(r"(?:=+|-+)", content):
            start = None  # The preceding lines form a Setext heading.
            content = ""
        if content and non_prose.match(content) is None:
            if start is None:
                start = i
        elif start is not None:
            paragraph = {"text": "".join(lines[start:i]), "path": path,
                         "start_line": start + 1, "end_line": i}
            start = None
    return paragraph


def inspect_sections(workdir, section_id=None):
    """Read committed section metadata and the immediate predecessor's closing paragraph."""
    root = _workdir(workdir)
    if section_id is not None:
        _identifier(section_id, "section_id")
    observed = {}

    def read_file(relative):
        if relative not in observed:
            observed[relative] = _file_observation(root, relative)
        return _read(root, relative)

    transactions = _path(root, TRANSACTIONS)
    observed[TRANSACTIONS] = _file_observation(root, TRANSACTIONS)
    pending = _receipt_for_inspection(read_file, PENDING)
    receipts = {}
    if observed[TRANSACTIONS] is not None:
        for child in transactions.iterdir():
            if SHA256.fullmatch(child.name):
                receipt = _receipt_for_inspection(read_file, f"{TRANSACTIONS}/{child.name}/receipt.json")
                if receipt is not None:
                    receipts[child.name] = receipt
    if pending is not None and pending["op_id"] in receipts:
        if pending != receipts[pending["op_id"]]:
            raise TransactionError("Pending transaction disagrees with its committed receipt")
        pending = None  # A crash may leave pending.json after the receipt is committed.
    partitions = [receipt for receipt in receipts.values() if receipt["operation_type"] == "partition"]
    manifest_records = _ledger_records(read_file, MANIFEST)
    changelog_records = _ledger_records(read_file, CHANGELOG)
    manifest = _manifest_partitions(manifest_records)
    if len(partitions) > 1 or (not partitions and len(manifest) > 1):
        raise TransactionError("Ambiguous partition order: found multiple partition records")
    if partitions:
        partition = partitions[0]
        partition_id, order = partition["op_id"], partition["sections"]
        order_source = "partition_receipt"
    elif manifest:
        partition_id, order, source_path, source_digest = _legacy_partition(manifest[0])
        order_source = MANIFEST
    else:
        raise TransactionError(f"Missing ordered section list in partition receipt or {MANIFEST}")
    if section_id is not None and section_id not in order:
        raise TransactionError(f"Unknown section in partition order: {section_id}")

    partition_paths = {item: f"revisions/{item}/00_partition_orig.md" for item in order}
    if partitions and any(partition["files"].get(path) is None for path in partition_paths.values()):
        raise TransactionError("Partition receipt omits one or more original section archives")
    originals = {item: read_file(path) for item, path in partition_paths.items()}
    source_baseline = b"".join(originals.values()) if None not in originals.values() else None
    if partitions:
        source_path = _partition_source(read_file, partition, manifest, source_baseline)
        source_digest = partition["protected"].get(source_path)
    source = read_file(source_path) if source_path is not None else None
    # The receipt or legacy manifest already holds the source checksum. It also detects
    # matching local edits to both the source and its partition archives.
    source_conflict = (source is None or (source_baseline is not None and source != source_baseline)
                       or _digest(source) != source_digest)
    if source is not None:
        _text(source, source_path)

    revisions = {}
    for receipt in receipts.values():
        if receipt["operation_type"] == "partition" or receipt["sections"][0] not in originals:
            continue
        item = receipt["sections"][0]
        revisions.setdefault(item, {})[receipt["op_id"]] = (_revision_snapshot(receipt), receipt)

    predecessor_id = None
    if section_id is not None and (position := order.index(section_id)):
        predecessor_id = order[position - 1]
    sections = []
    predecessor = None
    for item in order:
        current_path = f"parts/{item}.md"
        current = read_file(current_path)
        current_text = _text(current, current_path) if current is not None else ""
        archive_path, archive, op_id, signoff = partition_paths[item], originals[item], partition_id, None
        archive_digest = partition["files"][archive_path] if partitions else None
        ledger_ops = (
            _ledger_section_ops(item, manifest_records),
            _ledger_section_ops(item, changelog_records),
        )
        missing_latest_receipt = any(ops and ops[-1] not in revisions.get(item, {}) for ops in ledger_ops)
        if item in revisions and not missing_latest_receipt:
            archive_path, revision = _latest_revision(item, revisions[item], manifest_records, changelog_records)
            archive = read_file(archive_path)
            archive_digest = revision["files"][archive_path]
            op_id, signoff = revision["op_id"], revision.get("next_step")
        archive_text = _text(archive, archive_path) if archive is not None else ""
        pending_id = pending["op_id"] if pending is not None and item in pending["sections"] else None
        if source_conflict:
            state = "source_conflict"
        elif pending_id is not None:
            state = "pending_tx"
        elif (missing_latest_receipt or archive is None or current != archive
              or (archive_digest is not None and _digest(archive) != archive_digest)):
            state = "manual_drift"
        else:
            state = "committed_clean" if item in revisions else "partition_only"
        row = {"section_id": item, "title": _section_title(current_text or archive_text, item),
               "path": current_path, "state": state, "op_id": op_id, "archive_path": archive_path,
               "archive_digest": archive_digest, "author_signoff": signoff, "pending_op_id": pending_id,
               "baseline_missing": current is None}
        sections.append(row)
        if item == predecessor_id:
            paragraph = _closing_paragraph(archive_text, archive_path) if state in {"committed_clean", "partition_only"} else None
            predecessor = {**row, "paragraph": paragraph}
    visible_ops = {partition_id, *(row["op_id"] for row in sections)}
    latest_receipts = {receipts[op_id]["receipt_path"] for op_id in visible_ops if op_id in receipts}
    observed = {path: marker for path, marker in observed.items()
                if not path.startswith(f"{TRANSACTIONS}/") or path == PENDING or path in latest_receipts}
    return {"order_source": order_source, "source_path": source_path, "sections": sections,
            "predecessor": predecessor, "file_observations": observed}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("preflight", "apply", "verify"))
    parser.add_argument("--approval-dir", type=Path)
    parser.add_argument("--op-id")
    parser.add_argument("--record-sha256", help=argparse.SUPPRESS)
    parser.add_argument("--workdir", type=Path)
    parser.add_argument("--proposal", type=Path, help="JSON file, or - for standard input")
    parser.add_argument("--with-author-input", action="store_true", help="Read a proposal and author_input JSON envelope")
    args = parser.parse_args(argv)
    required = ("workdir", "proposal") if args.command == "preflight" else ("approval_dir", "op_id")
    missing = [f"--{field.replace('_', '-')}" for field in required if getattr(args, field) is None]
    if missing:
        parser.error(f"the following arguments are required: {', '.join(missing)}")
    try:
        if args.command == "preflight":
            contents = sys.stdin.buffer.read() if args.proposal == Path("-") else args.proposal.read_bytes()
            proposal = json.loads(_text(contents, "proposal"), object_pairs_hook=_unique_object)
            if args.with_author_input:
                envelope = _object(proposal, "preflight envelope")
                if envelope.keys() != {"proposal", "author_input"}:
                    raise TransactionError("Preflight envelope requires proposal and author_input")
                result = preflight(args.workdir, envelope["proposal"], author_input=envelope["author_input"])
            else:
                result = preflight(args.workdir, proposal)
        else:
            command = apply if args.command == "apply" else verify
            result = command(args.approval_dir, args.op_id, args.record_sha256)
    except (OSError, ValueError) as exc:
        status = "verification_failed" if args.command == "verify" else "blocked"
        sys.stdout.buffer.write(_json_bytes({"status": status, "ok": False, "error": str(exc)}) + b"\n")
        return 1
    sys.stdout.buffer.write(_json_bytes(result) + b"\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
