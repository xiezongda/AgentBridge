import json
import re
from bisect import bisect_right
from itertools import accumulate

from .diff_engine import _escaped, diff_segments, number_segments, protected_spans


_HEADING = re.compile(r"^ {0,3}(?:#{1,6}[ \t]+)?(?:修改点[ \t]*)?#[ \t]*(\d+)[ \t]*[：:、.．]?[ \t]*(.*)$")
_REASON = re.compile(r"^ {0,3}(?:>[ \t]*)?(?:[-*+][ \t]+)?(?:\*\*|__)?"
                     r"(?:修改理由|理由)(?:\*\*|__)?[ \t]*[：:](?:\*\*|__)?[ \t]*(.*)$")
_FENCED = re.compile(
    r"\A[ \t]*(?P<fence>`{3,}|~{3,})[ \t]*(?P<info>markdown|md|text|criticmarkup|json)?[ \t]*\r?\n"
    r"(?P<body>.*?)\r?\n[ \t]*(?P=fence)[ \t]*(?:\r?\n)?\Z",
    re.IGNORECASE | re.DOTALL,
)
_MARKERS = {
    "{++": "++}",
    "{--": "--}",
    "{~~": "~~}",
    "{==": "==}",
    "{>>": "<<}",
    "~~": "~~",
    "【": "】",
}
_OPEN_MARKER = re.compile("|".join(re.escape(marker) for marker in _MARKERS))


def _normalize_text(value, preserve_line_endings):
    if not isinstance(value, str):
        raise ValueError("原文和修改稿必须是文本")
    if preserve_line_endings:
        return value
    return value.replace("\r\n", "\n").replace("\r", "\n")


def _card(card_id, before, after, *, source_id=None, title="", reason="",
          evidence=None, protected_item_ids=None, review_notes=None, segments=None):
    return {
        "id": card_id,
        "source_id": card_id if source_id is None else source_id,
        "title": title,
        "before": before,
        "after": after,
        "reason": reason,
        "evidence": [] if evidence is None else evidence,
        "protected_item_ids": [] if protected_item_ids is None else protected_item_ids,
        "review_notes": [] if review_notes is None else review_notes,
        "segments": diff_segments(before, after, card_id) if segments is None else segments,
    }


def _covering_span(spans, starts, position):
    index = bisect_right(starts, position) - 1
    if index >= 0 and position < spans[index][1]:
        return spans[index]
    return None


def _marker_at(text, pattern, position, spans, starts):
    while match := pattern.search(text, position):
        position = match.end()
        covering = _covering_span(spans, starts, match.start())
        if covering:
            position = covering[1]
        elif not _escaped(text, match.start()):
            return match
    return None


def _marked_parts(text):
    spans = list(protected_spans(text))
    starts = [start for start, _ in spans]
    parts, notes, markups = [], [], set()
    cursor = position = 0
    while match := _marker_at(text, _OPEN_MARKER, position, spans, starts):
        marker = match[0]
        position = match.end()
        closing_pattern = r"[【】]" if marker == "【" else re.escape(_MARKERS[marker])
        closing = _marker_at(text, re.compile(closing_pattern), position, spans, starts)
        if marker == "【":
            depth = 1
            while closing:
                depth += 1 if closing[0] == "【" else -1
                if depth == 0:
                    break
                closing = _marker_at(text, re.compile(closing_pattern), closing.end(), spans, starts)
        if closing is None:
            continue

        content = text[position:closing.start()]
        if marker == "{~~":
            separator = _marker_at(text, re.compile("~>"), position, spans, starts)
            if separator is None or separator.start() >= closing.start():
                position = closing.end()
                continue
            original = text[position:separator.start()]
            proposed = text[separator.end():closing.start()]
        elif marker in ("~~", "{--"):
            original, proposed = content, ""
        elif marker in ("【", "{++"):
            original, proposed = "", content
        elif marker == "{==":
            original = proposed = content
        else:
            notes.append(content)
            original = proposed = ""

        shared = text[cursor:match.start()]
        parts.extend(((shared, shared), (original, proposed)))
        cursor = position = closing.end()
        markups.add("criticmarkup" if marker.startswith("{") else "marked_markdown")

    shared = text[cursor:]
    parts.append((shared, shared))
    return _merge_markup_parts(parts), notes, markups


def _merge_markup_parts(parts):
    merged = []
    for before, after in parts:
        if not before and not after:
            continue
        previous_before, previous_after = merged[-1] if merged else ("", "")
        if merged and before == after and previous_before == previous_after:
            merged[-1] = (previous_before + before, previous_after + after)
        elif previous_before and not previous_after and not before:
            merged[-1] = (previous_before, after)
        else:
            merged.append((before, after))
    return merged


def _cuts_protected_text(parts, text):
    boundaries = list(accumulate(map(len, parts)))
    for start, end in protected_spans(text):
        first = bisect_right(boundaries, start)
        if first < len(boundaries) and boundaries[first] < end:
            return True
    return False


def _sections(text):
    spans = list(protected_spans(text))
    starts = [start for start, _ in spans]
    position = 0
    for line in text.splitlines(keepends=True):
        heading = _HEADING.fullmatch(line.rstrip("\r\n"))
        if heading and not _covering_span(spans, starts, position + heading.start(1)):
            yield position, position + len(line), heading
        position += len(line)


def _parse_marked_card(card_id, body, title, *, strip_blank_boundaries):
    spans = list(protected_spans(body))
    starts = [start for start, _ in spans]
    reason = ""
    position = 0
    for line in body.splitlines(keepends=True):
        match = _REASON.fullmatch(line.rstrip("\r\n"))
        label_offset = line.find("理由")
        if match and not _covering_span(spans, starts, position + label_offset):
            reason = (match[1] + line[len(line.rstrip("\r\n")):] + body[position + len(line):]).strip()
            body = body[:position].rstrip("\r\n")
            break
        position += len(line)
    if strip_blank_boundaries:
        body = body.strip("\r\n")
    parts, notes, markups = _marked_parts(body)
    original = [before for before, _ in parts]
    proposed = [after for _, after in parts]
    before, after = "".join(original), "".join(proposed)
    cuts_math = _cuts_protected_text(original, before) or _cuts_protected_text(proposed, after)
    segments = None if cuts_math else number_segments(parts, card_id)
    return _card(card_id, before, after, title=title, reason=reason, review_notes=notes, segments=segments), markups


def _parse_marked(text):
    code_block = _FENCED.fullmatch(text)
    if code_block and (code_block["info"] or "").lower() != "json":
        body = code_block["body"]
        if list(_sections(body)) or _marked_parts(body)[2]:
            text = body
    headings = list(_sections(text))
    cards, markups, used_ids = [], set(), set()
    if not headings:
        card, markups = _parse_marked_card("#1", text, "", strip_blank_boundaries=False)
        cards.append(card)
    for index, (_, body_start, heading) in enumerate(headings):
        stop = headings[index + 1][0] if index + 1 < len(headings) else len(text)
        card_id = f"#{int(heading[1])}"
        if card_id in used_ids:
            raise ValueError(f"修改点编号重复 {card_id}")
        used_ids.add(card_id)
        title = heading[2].strip()
        body = text[body_start:stop]
        if _marked_parts(title)[2]:
            title, body = "", title + ("\n" + body if body else "")
        card, formats = _parse_marked_card(card_id, body, title, strip_blank_boundaries=True)
        markups.update(formats)
        cards.append(card)
    source_format = "criticmarkup" if markups == {"criticmarkup"} else "marked_markdown"
    return {
        "format": source_format,
        "has_markup": bool(markups),
        "joiner": "\n\n",
        "review_notes": [],
        "cards": cards,
    }


def _parse_structured(source, preserve_line_endings):
    source = {"comparisons": source} if isinstance(source, list) else source
    rows = source.get("comparisons", source.get("cards", source.get("changes")))
    if rows is None and ("before" in source or "after" in source):
        rows = [source]
    if not isinstance(rows, list):
        raise ValueError("需要原文和修改稿，或结构化 comparisons 列表")
    cards = []
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict) or "before" not in row or "after" not in row:
            raise ValueError(f"第 {index} 项修改需要 before 和 after 文本")
        cards.append(_card(
            f"#{index}",
            _normalize_text(row["before"], preserve_line_endings),
            _normalize_text(row["after"], preserve_line_endings),
            source_id=row.get("source_id", row.get("id")),
            title=row.get("title", ""),
            reason=row.get("reason", ""),
            evidence=row.get("evidence"),
            protected_item_ids=row.get("protected_item_ids"),
            review_notes=row.get("review_notes"),
        ))
    return {
        "format": "structured",
        "joiner": _normalize_text(source.get("joiner", "\n\n"), preserve_line_endings),
        "review_notes": source.get("review_notes", []),
        "cards": cards,
    }


def decode_structured_source(text):
    """Decode a JSON object or array, or leave a marked text source intact."""
    fenced = _FENCED.fullmatch(text)
    fenced_json = fenced is not None and (fenced["info"] or "").lower() == "json"
    candidate = fenced["body"] if fenced_json else text
    stripped = candidate.lstrip()
    if fenced_json or stripped.startswith(("{", "[")):
        try:
            decoded = json.loads(candidate)
        except json.JSONDecodeError as error:
            if fenced_json or re.match(r'^(?:\{\s*"|\[\s*\{)', stripped):
                raise ValueError("结构化审阅 JSON 格式无效") from error
        else:
            if isinstance(decoded, (dict, list)):
                return decoded
            if fenced_json:
                raise ValueError("结构化审阅 JSON 需要一个对象或列表")
    return text


def parse_review(source=None, before=None, after=None, *, preserve_line_endings=False):
    """Parse marked Markdown, CriticMarkup, or structured before/after comparisons."""
    if before is not None or after is not None:
        if source is not None:
            raise ValueError("请提供审阅内容，或提供 before 和 after")
        source = {"before": before, "after": after}
    if isinstance(source, str):
        source = decode_structured_source(_normalize_text(source, preserve_line_endings))
        if isinstance(source, str):
            return _parse_marked(source)
    if isinstance(source, (dict, list)):
        return _parse_structured(source, preserve_line_endings)
    raise ValueError("请提供要审阅的文本或结构化修改")
