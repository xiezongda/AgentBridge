"""Read and apply a journal writing style profile scoped to one paper project."""

from __future__ import annotations

import re
import stat
import unicodedata

from .workflow_v3 import _paper_tx


_transaction = _paper_tx()
PROFILE_FILENAME = "journal_style_profile.md"
SECTION_TYPES = ("abstract", "introduction", "methods", "results", "discussion", "conclusion", "supplement")

_META = "meta & samples"
_GLOBAL = "global & anti-ai"
_MAP = "section map"
_HEADINGS = frozenset((_META, _GLOBAL, _MAP, *(f"section: {kind}" for kind in SECTION_TYPES)))
_HEADING = re.compile(r" {0,3}(#{1,6})(?:[ \t]+(.*)|$)")
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
_MAP_ROW = re.compile(r"(?:[-*+]\s+)?(`?)([A-Za-z0-9][A-Za-z0-9_-]{0,63})\1\s*(?:->|→)\s*(.+)")
_LIST_ITEM = re.compile(r"^( *)(?:[-*+] |[0-9]+[.)] +)")
_THEMATIC_BREAK = re.compile(r"(?:\*\s*){3,}|(?:-\s*){3,}|(?:_\s*){3,}")
_NUMBER_PREFIX = re.compile(r"^(?:(?:s(?:ec(?:tion)?)?[ ._-]*)?[0-9]+(?:\.[0-9]+)*[.：:、) _-]+|第?[一二三四五六七八九十]+[章节、.：: ]+)")
_STYLE_HEADING = re.compile(r"^(\*\*|__)(.+?)\1")
_SETEXT = re.compile(r" {0,3}(?:=+|-+)\s*")
_COVERAGE_GAP = re.compile(r"(?i)(?:[-*+]\s+)?(?:覆盖缺口|coverage gap)\s*[:：]")
_OTHER = ("other", "global", "global only", "unclassified", "references", "reference", "bibliography")
_ALIASES = {
    "abstract": ("abstract", "abstracts", "摘要", "概要", "要旨", "résumé", "resumen", "abstracto", "zusammenfassung"),
    "introduction": ("introduction", "intro", "引言", "前言", "绪论", "序論", "introducción", "einleitung"),
    "methods": (
        "materials and methods", "materials & methods", "material and methods", "methods and materials",
        "methodology", "methods", "method", "experimental methods", "experimental procedures",
        "experimental", "experiments", "computational methods", "materials methods",
        "材料与方法", "材料和方法", "实验材料与方法", "方法与材料", "实验方法", "计算方法",
        "方法", "实验", "実験方法", "matériaux et méthodes", "méthodes", "métodos", "methoden",
    ),
    "results": (
        "experimental results", "experimental result", "simulation results", "numerical results",
        "computational results", "results", "result",
        "实验结果", "试验结果", "模拟结果", "仿真结果", "计算结果", "数值结果",
        "结果", "実験結果", "結果", "résultats", "resultados", "ergebnisse",
    ),
    "discussion": ("discussion", "discussions", "discuss", "讨论", "考察", "discusión", "diskussion"),
    "conclusion": ("conclusions", "conclusion", "summary", "结论", "結論", "总结", "conclusiones", "schlussfolgerungen"),
    "supplement": (
        "supplement", "supplementary information", "supplementary material", "supplementary",
        "supplemental material", "supplemental information", "supporting information", "appendix",
        "附录", "附件", "补充材料", "补充信息", "補足資料", "附録", "annexe", "apéndice",
    ),
}
_GLOBAL_ONLY = (
    *_OTHER, "acknowledgements", "acknowledgments", "author contributions", "funding", "conflicts of interest",
    "data availability", "参考文献", "文献目录", "文献", "致谢", "参考資料", "referencias", "literaturverzeichnis",
)
_GROUP_ALIASES = (
    "experimental results and discussion", "experimental results and discussions",
    "experimental results & discussion", "experimental results/discussion", "experimental results / discussion",
    "experimental results discussion", "simulation results and discussion", "numerical results and discussion",
    "computational results and discussion",
    "results and discussion", "results and discussions", "results & discussion", "results discussion",
    "result and discussion", "results/discussion", "results / discussion", "results, discussion",
    "results–discussion", "results—discussion", "result discussion",
    "实验结果与讨论", "实验结果和讨论", "实验结果及讨论", "实验结果讨论",
    "试验结果与讨论", "模拟结果与讨论", "仿真结果与讨论", "计算结果与讨论", "数值结果与讨论",
    "结果与讨论", "结果和讨论", "结果及讨论", "结果讨论", "結果と考察",
    "résultats et discussion", "resultados y discusión", "ergebnisse und diskussion",
)
_GROUP = ("results", "discussion")
_LABELS = tuple(
    sorted(
        [(alias, (section,)) for section, aliases in _ALIASES.items() for alias in aliases]
        + [(alias, _GROUP) for alias in _GROUP_ALIASES]
        + [(alias, ()) for alias in _GLOBAL_ONLY],
        key=lambda item: -len(item[0]),
    )
)


def _diagnostic(code, message, *, line=None, severity="error"):
    result = {"code": code, "message": message, "severity": severity}
    if line is not None:
        result["line"] = line
    return result


def _name(value):
    return unicodedata.normalize("NFKC", value).casefold().strip()


def _heading(line):
    match = _HEADING.fullmatch(line)
    if match:
        return len(match[1]), re.sub(r"[ \t]+#+[ \t]*$", "", match[2] or "").strip()
    return None


def _markdown_lines(text):
    """Retain source line numbers and mark fenced code and block comments as opaque."""
    fence = comment = None
    for number, line in enumerate(text.removeprefix("\ufeff").splitlines(), 1):
        hidden = fence is not None or comment is not None
        if fence is not None:
            close = _FENCE.fullmatch(line)
            if close and close[1].startswith(fence) and not close[2].strip():
                fence = None
        elif comment is not None:
            if "-->" in line:
                comment = None
        elif line.lstrip().startswith("<!--"):
            hidden = True
            if "-->" not in line:
                comment = True
        elif opening := _FENCE.fullmatch(line):
            if not (opening[1].startswith("`") and "`" in opening[2]):
                hidden = True
                fence = opening[1]
        yield number, line, hidden


def _blocks(text, diagnostics):
    blocks = {}
    duplicates = set()
    active = None
    for number, line, hidden in _markdown_lines(text):
        heading = None if hidden else _heading(line)
        if heading and heading[0] <= 2:
            active = None
            if heading[0] == 1:
                continue
            label = _name(heading[1])
            if label not in _HEADINGS:
                diagnostics.append(_diagnostic(
                    "unknown_heading", f"Ignored profile heading {heading[1]!r}.", line=number, severity="warning",
                ))
            elif label in blocks:
                duplicates.add(label)
                diagnostics.append(_diagnostic("duplicate_heading", f"Duplicate profile heading {heading[1]!r}.", line=number))
            else:
                active = label
                blocks[active] = []
        elif active is not None:
            blocks[active].append((number, line, hidden))
    for label in duplicates:
        del blocks[label]
    for label, title in ((_META, "Meta & Samples"), (_GLOBAL, "Global & Anti-AI")):
        if label not in blocks and label not in duplicates:
            diagnostics.append(_diagnostic("missing_heading", f"Missing required profile heading '## {title}'."))
    return blocks


def _rule_units(lines):
    units = []
    current = []
    list_indent = None
    for _, line, hidden in lines:
        stripped = line.strip()
        marker = _LIST_ITEM.match(line)
        separator = (hidden or not stripped or _heading(line) or _THEMATIC_BREAK.fullmatch(stripped)
                     or _COVERAGE_GAP.match(stripped))
        new_item = marker and (list_indent is None or len(marker[1]) <= list_indent)
        if separator or new_item:
            if current:
                units.append("\n".join(current).strip())
                current = []
            list_indent = None
        if not separator:
            current.append(line.rstrip())
            if new_item:
                list_indent = len(marker[1])
    if current:
        units.append("\n".join(current).strip())
    return units


def _type_values(value):
    if isinstance(value, str):
        label = _name(value).replace("_", " ").strip("`")
        if label in SECTION_TYPES:
            return (label,)
        if label in _GLOBAL_ONLY:
            return ()
        if label in _GROUP_ALIASES:
            return _GROUP
        if "," in label or "/" in label or "+" in label:
            value = re.split(r"[,/+]", label)
        else:
            return next((kinds for alias, kinds in _LABELS if label == alias), None)
    if not isinstance(value, (list, tuple)) or not value or any(not isinstance(item, str) for item in value):
        return None
    kinds = tuple(_name(item) for item in value)
    if len(kinds) == len(set(kinds)) and all(item in SECTION_TYPES for item in kinds):
        return kinds
    return None


def _section_map(lines, diagnostics):
    mapping = {}
    seen = set()
    for number, line, hidden in lines:
        if hidden or not line.strip():
            continue
        match = _MAP_ROW.fullmatch(line.strip())
        if not match:
            diagnostics.append(_diagnostic(
                "invalid_map_row", "Section Map rows must use 'section_id -> section_type'.", line=number,
            ))
            continue
        section_id = match[2]
        if section_id in seen:
            mapping.pop(section_id, None)
            diagnostics.append(_diagnostic("duplicate_map_id", f"Duplicate Section Map ID {section_id!r}.", line=number))
            continue
        seen.add(section_id)
        kinds = _type_values(match[3])
        if kinds is None:
            diagnostics.append(_diagnostic("invalid_map_type", f"Unknown Section Map type {match[3]!r}.", line=number))
            continue
        mapping[section_id] = kinds[0] if len(kinds) == 1 else list(kinds)
    return mapping


def parse_profile(text):
    """Parse the fixed Markdown sections and return source-located diagnostics."""
    if not isinstance(text, str):
        raise ValueError("Journal style profile must be Markdown text.")
    diagnostics = []
    blocks = _blocks(text, diagnostics)
    section_map = _section_map(blocks.get(_MAP, ()), diagnostics)
    status = "invalid" if any(item["severity"] == "error" for item in diagnostics) else "ready"
    return {
        "status": status,
        "meta_samples": "\n".join(line for _, line, _ in blocks.get(_META, ())).strip(),
        "section_map": section_map,
        "global_rules": _rule_units(blocks.get(_GLOBAL, ())),
        "section_rules": {
            kind: _rule_units(blocks[f"section: {kind}"]) for kind in SECTION_TYPES if f"section: {kind}" in blocks
        },
        "diagnostics": diagnostics,
    }


def _infer_label(value, *, section_id=False, paragraph=False):
    if not isinstance(value, str):
        return None
    label = _name(value)
    if section_id:
        label = re.sub(r"(?<=\w)[_/.-]+(?=\w)", " ", label)
    label = _NUMBER_PREFIX.sub("", label).lstrip()
    if bold := _STYLE_HEADING.match(label):
        label = bold[2].rstrip(":：.。—- ")
        return next((kinds for alias, kinds in _LABELS if label == alias), None)
    for alias, kinds in _LABELS:
        if label == alias:
            return kinds
        if label.startswith(alias):
            following = label[len(alias):]
            if paragraph:
                if following.lstrip().startswith((":", "：", "—", "–", ".", "。")):
                    return kinds
            elif "\u3000" <= alias[-1] <= "\u9fff":
                return kinds
            elif following[0] in " \t:：.。—–-/(&":
                return kinds
    return None


def _opening_blocks(text):
    """Return an opening heading and first prose paragraph without scanning the body for labels."""
    if not isinstance(text, str):
        return None, None
    lines = ["" if hidden else line for _, line, hidden in _markdown_lines(text)]
    title = None
    paragraph = []
    underline = None
    for index, line in enumerate(lines):
        if index == underline:
            continue
        if not line.strip():
            if paragraph:
                break
            continue
        if heading := _heading(line):
            if paragraph:
                break
            if title is None:
                title = heading[1]
            continue
        if not paragraph and index + 1 < len(lines) and _SETEXT.fullmatch(lines[index + 1]):
            if title is None:
                title = line.strip()
            underline = index + 1
            continue
        if _THEMATIC_BREAK.fullmatch(line.strip()):
            if paragraph:
                break
            continue
        paragraph.append(line.strip())
    return title, " ".join(paragraph) or None


def _selection(profile, kinds, source, *, fallback=None, diagnostics=()):
    if kinds and any(not profile["section_rules"].get(kind) for kind in kinds):
        fallback = {"missing": "missing_profile", "invalid": "invalid_profile"}.get(
            profile["status"], "missing_section_rules",
        )
    return {"section_types": list(kinds), "source": source, "fallback": fallback, "diagnostics": list(diagnostics)}


def resolve_section(profile, section_id, *, explicit=None, title=None, text=None):
    """Resolve explicit type, then the profile map, then semantic section labels."""
    if explicit is not None:
        kinds = _type_values(explicit)
        if kinds is None:
            diagnostic = _diagnostic("invalid_section_type", f"Unknown explicit section type {explicit!r}.")
            return _selection(profile, (), "explicit", fallback="invalid_explicit_section_type", diagnostics=[diagnostic])
        return _selection(profile, kinds, "explicit", fallback=None if kinds else "non_writing_section")
    key = section_id if isinstance(section_id, str) else None
    if key in profile["section_map"]:
        value = profile["section_map"][key]
        kinds = (value,) if isinstance(value, str) else value
        return _selection(profile, kinds, "map", fallback=None if kinds else "non_writing_section")
    opening_title, paragraph = _opening_blocks(text)
    for value, is_id, is_paragraph in (
        (title, False, False), (opening_title, False, False), (section_id, True, False), (paragraph, False, True),
    ):
        kinds = _infer_label(value, section_id=is_id, paragraph=is_paragraph)
        if kinds:
            return _selection(profile, kinds, "inferred")
        if kinds == ():
            return _selection(profile, (), "global_only", fallback="non_writing_section")
    return _selection(profile, (), "global_only", fallback="unrecognized_section")


def applicable_rules(profile, section_id, *, explicit=None, title=None, text=None):
    """Return only the global rules and the rules for the selected section types."""
    selection = resolve_section(profile, section_id, explicit=explicit, title=title, text=text)
    global_rules = profile["global_rules"]
    section_rules = {kind: profile["section_rules"][kind] for kind in selection["section_types"]
                     if kind in profile["section_rules"]}
    diagnostics = [*profile["diagnostics"], *selection["diagnostics"]]
    if profile["status"] == "ready":
        for kind in selection["section_types"]:
            if not section_rules.get(kind):
                diagnostics.append(_diagnostic(
                    "missing_section_rules", f"No style rules for section type {kind!r}.", severity="warning",
                ))
    return {
        **selection, "status": profile["status"], "diagnostics": diagnostics,
        "global_rules": global_rules, "section_rules": section_rules,
        "rules": [*global_rules, *(rule for units in section_rules.values() for rule in units)],
    }


def _profile_path(workdir):
    return _transaction._workdir(workdir) / PROFILE_FILENAME


def _profile_bytes(path):
    # Check the entry before reading so a dangling symlink is distinct from a missing file.
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    is_redirect = (getattr(info, "st_reparse_tag", 0) or 0) & 0x20000000  # Windows name-surrogate reparse point.
    if stat.S_ISLNK(info.st_mode) or is_redirect or info.st_nlink > 1:
        raise ValueError(f"{PROFILE_FILENAME} must not be a link or junction.")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"{PROFILE_FILENAME} must be a regular file.")
    return path.read_bytes()


def _empty_profile(path, status, diagnostic):
    return {
        "path": str(path), "original_content": None, "status": status, "meta_samples": "", "section_map": {},
        "global_rules": [], "section_rules": {}, "diagnostics": [diagnostic],
    }


def load_profile(workdir):
    """Read the fixed UTF-8 profile. Missing files have no applicable rules."""
    path = _profile_path(workdir)
    data = _profile_bytes(path)
    if data is None:
        return _empty_profile(path, "missing", _diagnostic(
            "missing_profile", f"No {PROFILE_FILENAME} is present in the paper project.", severity="info",
        ))
    try:
        original = data.decode("utf-8")
    except UnicodeDecodeError:
        return _empty_profile(path, "invalid", _diagnostic("invalid_utf8", f"{PROFILE_FILENAME} requires UTF-8."))
    return {"path": str(path), "original_content": original, **parse_profile(original)}


def _has_coverage_gap(lines):
    for _, line, hidden in lines:
        if hidden:
            continue
        stripped = line.strip()
        if match := _COVERAGE_GAP.match(stripped):
            if stripped[match.end():].strip():
                return True
    return False


def _proposed_bytes(content):
    parsed = parse_profile(content)
    errors = [item["message"] for item in parsed["diagnostics"] if item["severity"] == "error"]
    if not parsed["meta_samples"]:
        errors.append("Required section '## Meta & Samples' must not be empty.")
    if not parsed["global_rules"]:
        errors.append("Required section '## Global & Anti-AI' must contain at least one rule.")
    blocks = _blocks(content, [])
    for kind in SECTION_TYPES:
        title = kind.capitalize()
        block_key = f"section: {kind}"
        if block_key not in blocks:
            errors.append(f"Missing required profile heading '## Section: {title}'.")
        elif not parsed["section_rules"].get(kind) and not _has_coverage_gap(blocks[block_key]):
            errors.append(
                f"Section '## Section: {title}' must contain at least one rule or an explicit coverage gap statement."
            )
    if errors:
        raise ValueError("Invalid journal style profile. " + " ".join(errors))
    try:
        return content.encode("utf-8"), parsed["diagnostics"]
    except UnicodeEncodeError as exc:
        raise ValueError(f"{PROFILE_FILENAME} requires UTF-8.") from exc


def preview_profile(workdir, proposed_content):
    """Freeze the exact original and proposed Markdown with a human-readable diff."""
    path = _profile_path(workdir)
    proposed, diagnostics = _proposed_bytes(proposed_content)
    original = _profile_bytes(path)
    return {
        "path": str(path), "basename": PROFILE_FILENAME, "action": "create" if original is None else "update",
        "original_content": None if original is None else _transaction._text(original, PROFILE_FILENAME),
        "proposed_content": proposed_content,
        "diff": _transaction._unified_diff(PROFILE_FILENAME, original or b"", proposed, legacy_format=False),
        "diagnostics": diagnostics,
    }


def _restore_after_failed_verification(path, baseline, proposed):
    current = _profile_bytes(path)
    if current == baseline:
        return
    if current != proposed:
        raise ValueError(f"{PROFILE_FILENAME} changed during verification.")
    if baseline is None:
        path.unlink()
    else:
        _transaction._atomic_write(path, baseline)
    if _profile_bytes(path) != baseline:
        raise ValueError(f"Could not verify restoration of {PROFILE_FILENAME}.")


def apply_profile(workdir, preview):
    """Apply a Workbench-approved preview under the paper project's existing file lock."""
    path = _profile_path(workdir)
    if not isinstance(preview, dict) or preview.get("path") != str(path) or "original_content" not in preview:
        raise ValueError("Approved journal style preview must match the fixed paper project path.")
    original = preview["original_content"]
    if original is not None and not isinstance(original, str):
        raise ValueError("Approved journal style preview requires the exact original Markdown or null.")
    baseline = None if original is None else original.encode("utf-8")
    proposed, _ = _proposed_bytes(preview.get("proposed_content"))
    with _transaction._project_lock(path.parent):
        # Recheck canonical scope after acquiring the lock as well as when comparing the baseline.
        path = _profile_path(workdir)
        current = _profile_bytes(path)
        if current == proposed:
            return {"path": str(path), "status": "written", "changed": False}
        if current != baseline:
            raise ValueError(f"{PROFILE_FILENAME} changed after preview. Create a new preview before applying.")
        try:
            _transaction._atomic_write(path, proposed)
            if _profile_bytes(path) != proposed:
                raise ValueError(f"Written content differs from the approved {PROFILE_FILENAME}.")
        except (OSError, ValueError) as exc:
            try:
                _restore_after_failed_verification(path, baseline, proposed)
            except (OSError, ValueError) as restoration_error:
                raise ValueError(
                    f"Profile write could not be verified or restored. {exc} Restoration error: {restoration_error}"
                ) from exc
            raise ValueError(f"Profile write could not be verified. The original state was restored. {exc}") from exc
    return {"path": str(path), "status": "written", "changed": True}
