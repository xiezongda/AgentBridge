"""Read-only merged manuscript preview and safe exports/*.md writer for paper projects."""

from __future__ import annotations

from pathlib import Path
import re
import stat

from .workflow_v3 import _paper_tx


EXPORT_DIR = "exports"
DEFAULT_EXPORTS = {
    "committed": "committed_merged.md",
    "full": "full_merged.md",
}
_STATE_LABELS = {
    "committed_clean": "已定稿",
    "partition_only": "原稿待修",
    "manual_drift": "磁盘有改动",
    "pending_tx": "事务待完成",
    "source_conflict": "原稿冲突",
}
_SAFE_FILENAME = re.compile(r"[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff._ -]{0,119}\.md")
_WINDOWS_RESERVED = frozenset({
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
})
_STYLE_PROFILE_NAME = "journal_style_profile.md"


def _is_link_or_junction(info):
    is_redirect = (getattr(info, "st_reparse_tag", 0) or 0) & 0x20000000
    return bool(stat.S_ISLNK(info.st_mode) or is_redirect)


def _read_regular_utf8(path: Path, label: str) -> str | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if _is_link_or_junction(info):
        raise ValueError(f"{label} must not be a symbolic link or junction.")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"{label} must be a regular file.")
    data = path.read_bytes()
    try:
        return data.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{label} is not valid UTF-8.") from exc


def _char_count(text: str) -> int:
    return len(re.sub(r"\s+", "", text))


def _join_sections(chunks: list[str]) -> str:
    cleaned = [chunk.strip("\r\n") for chunk in chunks if chunk and chunk.strip()]
    if not cleaned:
        return ""
    return "\n\n".join(cleaned) + "\n"


def _validate_mode(mode: str | None) -> str:
    value = "committed" if mode is None else mode
    if value not in ("committed", "full"):
        raise ValueError("mode must be 'committed' or 'full'.")
    return value


def _validate_export_filename(filename: str | None, mode: str) -> str:
    if filename is None or not str(filename).strip():
        return DEFAULT_EXPORTS[mode]
    name = str(filename).strip()
    if "/" in name or "\\" in name or ".." in name or "\x00" in name:
        raise ValueError("Export filename must be a single .md filename without path separators.")
    if not _SAFE_FILENAME.fullmatch(name):
        raise ValueError("Export filename must end with .md and use only letters, digits, CJK characters, '.', '_', '-' or spaces.")
    stem = Path(name).stem.strip().rstrip(".").casefold()
    if not stem or stem in _WINDOWS_RESERVED:
        raise ValueError(f"Export filename {name!r} uses a reserved name.")
    return name


def _has_style_profile(root: Path) -> bool:
    path = root / _STYLE_PROFILE_NAME
    try:
        info = path.lstat()
    except OSError:
        return False
    return not _is_link_or_junction(info) and stat.S_ISREG(info.st_mode)


def _extract_workdir(record: dict) -> tuple[str | None, str]:
    workdir = record.get("workdir")
    if not workdir and isinstance(record.get("checkpoint"), dict):
        workdir = record["checkpoint"].get("workdir")
    stamp = record.get("updated_at") or record.get("created_at") or ""
    return (workdir if isinstance(workdir, str) and workdir.strip() else None), str(stamp)


def discover_paper_projects(store, *, limit: int = 30) -> list[dict]:
    """Find paper projects referenced by recent Workbench sessions and threads."""
    tx = _paper_tx()
    candidates: dict[str, str] = {}

    def consider(raw_path: str | None, stamp: str):
        if not raw_path:
            return
        try:
            path = Path(raw_path).expanduser().resolve()
        except OSError:
            return
        if not path.is_dir():
            return
        if not ((path / "paper_manifest.md").is_file() or (path / "revisions" / ".transactions").is_dir()):
            return
        key = str(path)
        if key not in candidates or stamp > candidates[key]:
            candidates[key] = stamp

    try:
        sessions = store.list_sessions(limit=200)
    except Exception:
        sessions = []
    for session in sessions:
        if isinstance(session, dict):
            consider(*_extract_workdir(session))

    try:
        threads = store.list_threads()
    except Exception:
        threads = []
    for thread in threads:
        if isinstance(thread, dict):
            consider(*_extract_workdir(thread))

    projects = []
    for key, stamp in sorted(candidates.items(), key=lambda item: (item[1], item[0]), reverse=True):
        if len(projects) >= max(1, limit):
            break
        try:
            inspection = tx.inspect_sections(key)
        except Exception:
            continue
        rows = inspection.get("sections", [])
        committed = sum(1 for row in rows if row.get("state") == "committed_clean")
        drift = sum(1 for row in rows if row.get("state") == "manual_drift")
        projects.append({
            "workdir": key,
            "name": Path(key).name or key,
            "total_sections": len(rows),
            "committed_sections": committed,
            "pending_sections": sum(1 for row in rows if row.get("state") == "partition_only"),
            "drift_sections": drift,
            "has_style_profile": _has_style_profile(Path(key)),
            "last_active_at": stamp,
        })
    return projects


def build_manuscript_preview(workdir: str | Path, *, mode: str = "committed") -> dict:
    """Build a read-only merged preview of committed and full paper sections."""
    view_mode = _validate_mode(mode)
    tx = _paper_tx()
    root = tx._workdir(workdir)
    inspection = tx.inspect_sections(root)

    sections = []
    committed_chunks: list[str] = []
    full_chunks: list[str] = []

    for row in inspection["sections"]:
        section_id = row["section_id"]
        rel_path = row["path"]
        archive_path = row["archive_path"]
        state = row["state"]
        text = _read_regular_utf8(root / rel_path, rel_path)
        if text is None and archive_path:
            text = _read_regular_utf8(root / archive_path, archive_path)
        text = text or ""
        is_committed = state == "committed_clean"
        if is_committed:
            committed_chunks.append(text)
        full_chunks.append(text)
        sections.append({
            "section_id": section_id,
            "title": row.get("title") or section_id,
            "path": rel_path,
            "state": state,
            "state_label": _STATE_LABELS.get(state, state),
            "is_committed": is_committed,
            "op_id": row.get("op_id"),
            "archive_path": archive_path,
            "char_count": _char_count(text),
            "line_count": len(text.splitlines()) if text else 0,
            "text": text,
        })

    committed_markdown = _join_sections(committed_chunks)
    full_markdown = _join_sections(full_chunks)
    return {
        "workdir": str(root),
        "project_name": root.name or str(root),
        "order_source": inspection["order_source"],
        "source_path": inspection.get("source_path"),
        "mode": view_mode,
        "has_style_profile": _has_style_profile(root),
        "summary": {
            "total_sections": len(sections),
            "committed_sections": sum(1 for s in sections if s["is_committed"]),
            "pending_sections": sum(1 for s in sections if s["state"] == "partition_only"),
            "drift_sections": sum(1 for s in sections if s["state"] == "manual_drift"),
            "committed_chars": _char_count(committed_markdown),
            "full_chars": _char_count(full_markdown),
        },
        "sections": sections,
        "committed_markdown": committed_markdown,
        "full_markdown": full_markdown,
        "default_export_filenames": {
            key: f"{EXPORT_DIR}/{name}" for key, name in DEFAULT_EXPORTS.items()
        },
    }


def export_merged_manuscript(workdir: str | Path, *, mode: str = "committed", filename: str | None = None) -> dict:
    """Atomically write the merged Markdown snapshot strictly inside <workdir>/exports/."""
    view_mode = _validate_mode(mode)
    name = _validate_export_filename(filename, view_mode)
    tx = _paper_tx()
    root = tx._workdir(workdir)
    preview = build_manuscript_preview(root, mode=view_mode)

    if view_mode == "committed":
        content = preview["committed_markdown"]
        included = [s["section_id"] for s in preview["sections"] if s["is_committed"]]
        if not included or not content.strip():
            raise ValueError("当前还没有已定稿的章节，无法导出「仅已定稿」合并文件。可先切换为「全稿合体」再导出。")
    else:
        content = preview["full_markdown"]
        included = [s["section_id"] for s in preview["sections"] if s["text"].strip()]
        if not included or not content.strip():
            raise ValueError("当前项目没有可导出的章节正文。")

    export_dir = root / EXPORT_DIR
    try:
        dir_info = export_dir.lstat()
    except FileNotFoundError:
        export_dir.mkdir(parents=False, exist_ok=True)
    else:
        if _is_link_or_junction(dir_info) or not stat.S_ISDIR(dir_info.st_mode):
            raise ValueError(f"{EXPORT_DIR} must be a regular directory inside the paper project.")

    target = export_dir / name
    try:
        file_info = target.lstat()
    except FileNotFoundError:
        pass
    else:
        if _is_link_or_junction(file_info) or file_info.st_nlink > 1 or not stat.S_ISREG(file_info.st_mode):
            raise ValueError(f"{EXPORT_DIR}/{name} must be a regular file and not a link or junction.")

    resolved_dir = export_dir.resolve()
    resolved_target = target.resolve()
    if not resolved_dir.is_relative_to(root) or resolved_target.parent != resolved_dir:
        raise ValueError("Export target must stay inside <workdir>/exports/.")

    payload = content.encode("utf-8")
    tx._atomic_write(target, payload)

    # Read back to verify exact bytes written and guard against concurrent swap.
    after_info = target.lstat()
    if _is_link_or_junction(after_info) or after_info.st_nlink > 1 or not stat.S_ISREG(after_info.st_mode):
        raise ValueError(f"{EXPORT_DIR}/{name} changed into an unsafe entry after write.")
    if target.read_bytes() != payload:
        raise ValueError(f"Export verification failed for {EXPORT_DIR}/{name}.")

    return {
        "ok": True,
        "workdir": str(root),
        "path": str(target),
        "relative_path": f"{EXPORT_DIR}/{name}",
        "mode": view_mode,
        "section_count": len(included),
        "section_ids": included,
        "bytes_written": len(payload),
        "char_count": _char_count(content),
    }
