import re
from itertools import chain


_HAN = "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af"
_PLAIN = re.compile(rf"[{_HAN}]|(?:(?![{_HAN}])[^\W_])+|\s+|.", re.DOTALL)
_SPECIAL = re.compile(r"`+|~{3,}|\${1,2}|\\(?:begin\{[^{}\r\n]+\}|[\[(])")
_ENVIRONMENT = re.compile(r"\\(begin|end)\{([^{}\r\n]+)\}")
_BACKTICKS = re.compile(r"`+")
_DOLLARS = re.compile(r"\$+")
_HORIZONTAL_SPACE = re.compile(r"[^\S\r\n\v\f\x85\u2028\u2029]+")
_ATTACHED_EDGE = re.compile(r"[ \t,.;:，。；：、]*")
_MATH_SPACE_STRIP = re.compile(r"(?<![A-Za-z]) +| +(?![A-Za-z])")


def _escaped(text, position):
    left = position
    while left and text[left - 1] == "\\":
        left -= 1
    return (position - left) % 2 == 1


def _fence_end(text, marker):
    start, end = marker.span()
    line_start = text.rfind("\n", 0, start) + 1
    indent = text[line_start:start]
    if len(indent) > 3 or indent.strip(" "):
        return None
    line_end = text.find("\n", end)
    if line_end == -1:
        return None
    char = marker[0][0]
    if char == "`" and "`" in text[end:line_end]:
        return None
    closing = re.compile(rf"(?m)^ {{0,3}}{char}{{{end - start},}}[ \t]*\r?$")
    match = closing.search(text, line_end + 1)
    return match.end() if match else None


def _backtick_end(text, start, width):
    for match in _BACKTICKS.finditer(text, start):
        if len(match[0]) == width:
            return match.end()
    return None


def _dollar_end(text, start, delimiter):
    limit = len(text)
    if delimiter == "$":
        if start == limit or text[start].isspace():
            return None
        newline = text.find("\n", start)
        if newline != -1:
            limit = newline
    for match in _DOLLARS.finditer(text, start, limit):
        if match[0] != delimiter or _escaped(text, match.start()):
            continue
        if delimiter == "$$" or (
            not text[match.start() - 1].isspace()
            and (match.end() == len(text) or not text[match.end()].isdigit())
        ):
            return match.end()
    return None


def _environment_end(text, marker):
    stack = [marker[0][7:-1]]
    for match in _ENVIRONMENT.finditer(text, marker.end()):
        if _escaped(text, match.start()):
            continue
        command, name = match.groups()
        if command == "begin":
            stack.append(name)
        elif name == stack[-1]:
            stack.pop()
            if not stack:
                return match.end()
    return None


def protected_spans(text):
    """Yield slices for complete inline code, fenced code, and LaTeX math."""
    position = 0
    while marker := _SPECIAL.search(text, position):
        start, position = marker.span()
        if _escaped(text, start):
            continue
        value = marker[0]
        end = None
        if value[0] in "`~":
            if len(value) >= 3:
                end = _fence_end(text, marker)
            if end is None and value[0] == "`":
                end = _backtick_end(text, position, len(value))
        elif value.startswith("$"):
            end = _dollar_end(text, position, value)
        elif value.startswith(r"\begin"):
            end = _environment_end(text, marker)
        else:
            closer = r"\)" if value == r"\(" else r"\]"
            match = text.find(closer, position)
            while match != -1 and _escaped(text, match):
                match = text.find(closer, match + 1)
            if match != -1:
                end = match + len(closer)
        if end is not None:
            yield start, end
            position = end


def tokenize(text):
    """Split prose into words, Han characters and punctuation without discarding text."""
    tokens = []
    position = 0
    for start, end in protected_spans(text):
        tokens.extend(match[0] for match in _PLAIN.finditer(text, position, start))
        tokens.append(text[start:end])
        position = end
    tokens.extend(match[0] for match in _PLAIN.finditer(text, position))
    return tokens


def _lcs_lengths(left, right):
    """Compute LCS length for each prefix of right using a bit-vector row."""
    masks = {}
    for index, token in enumerate(right):
        masks[token] = masks.get(token, 0) | (1 << index)
    row = 0
    for token in left:
        candidates = row | masks.get(token, 0)
        row = candidates & ~(candidates - ((row << 1) | 1))
    result = [0]
    packed = row.to_bytes((len(right) + 7) // 8, "little")
    for index in range(len(right)):
        result.append(result[-1] + ((packed[index // 8] >> (index % 8)) & 1))
    return result


def _matches(left, right, left_start=0, right_start=0):
    """Yield deterministic LCS token pairs using Hirschberg's split."""
    prefix = 0
    limit = min(len(left), len(right))
    while prefix < limit and left[prefix] == right[prefix]:
        yield left_start + prefix, right_start + prefix
        prefix += 1
    suffix = 0
    while suffix < limit - prefix and left[-1 - suffix] == right[-1 - suffix]:
        suffix += 1
    left_end = len(left) - suffix
    right_end = len(right) - suffix
    if prefix < left_end and prefix < right_end:
        left_middle = left[prefix:left_end]
        right_middle = right[prefix:right_end]
        if len(left_middle) == 1:
            if left_middle[0] in right_middle:
                yield left_start + prefix, right_start + prefix + right_middle.index(left_middle[0])
        else:
            split = len(left_middle) // 2
            forward = _lcs_lengths(left_middle[:split], right_middle)
            backward = _lcs_lengths(left_middle[split:][::-1], right_middle[::-1])
            width = len(right_middle)
            best = max(range(width + 1), key=lambda index: forward[index] + backward[width - index])
            yield from _matches(left_middle[:split], right_middle[:best], left_start + prefix, right_start + prefix)
            yield from _matches(
                left_middle[split:], right_middle[best:], left_start + prefix + split, right_start + prefix + best
            )
    for index in range(suffix):
        yield left_start + left_end + index, right_start + right_end + index


def number_segments(parts, card_id):
    segments = []
    changed = 0
    for before, after in parts:
        if before == after:
            if before:
                segments.append({"id": "", "kind": "equal", "before": before, "after": after})
            continue
        changed += 1
        kind = "replace" if before and after else "delete" if before else "insert"
        segments.append({"id": f"{card_id}.{changed}", "kind": kind, "before": before, "after": after})
    return segments


def _single_math_signature(text):
    """Return a whitespace-normalized signature if text is one math span with optional horizontal/punct edges."""
    if not text:
        return None
    spans = list(protected_spans(text))
    if len(spans) != 1:
        return None
    start, end = spans[0]
    span = text[start:end]
    if not span.startswith(("$", r"\(", r"\[", r"\begin{")):
        return None
    if not _ATTACHED_EDGE.fullmatch(text[:start]) or not _ATTACHED_EDGE.fullmatch(text[end:]):
        return None
    if span.startswith("$$") and span.endswith("$$"):
        kind, body = "display", span[2:-2]
    elif span.startswith("$") and span.endswith("$"):
        kind, body = "inline", span[1:-1]
    elif span.startswith(r"\[") and span.endswith(r"\]"):
        kind, body = "display", span[2:-2]
    elif span.startswith(r"\(") and span.endswith(r"\)"):
        kind, body = "inline", span[2:-2]
    else:
        kind, body = "display", span
    collapsed = " ".join(body.split())
    normalized = _MATH_SPACE_STRIP.sub("", collapsed)
    return (kind, normalized) if normalized else None


def _coalesce_formula_pairs(parts):
    """Pair a uniquely matched formula delete/insert separated only by shared horizontal space."""
    del_counts = {}
    ins_counts = {}
    for before, after in parts:
        if before and not after:
            sig = _single_math_signature(before)
            if sig is not None:
                del_counts[sig] = del_counts.get(sig, 0) + 1
        elif after and not before:
            sig = _single_math_signature(after)
            if sig is not None:
                ins_counts[sig] = ins_counts.get(sig, 0) + 1

    merged = []
    index = 0
    while index < len(parts):
        if index + 2 < len(parts):
            b1, a1 = parts[index]
            gb, ga = parts[index + 1]
            b2, a2 = parts[index + 2]
            if gb == ga and _HORIZONTAL_SPACE.fullmatch(gb):
                if b1 and not a1 and not b2 and a2:
                    sig1, sig2 = _single_math_signature(b1), _single_math_signature(a2)
                    if sig1 is not None and sig1 == sig2 and del_counts.get(sig1) == 1 and ins_counts.get(sig1) == 1:
                        merged.append((b1 + gb, ga + a2))
                        index += 3
                        continue
                elif not b1 and a1 and b2 and not a2:
                    sig1, sig2 = _single_math_signature(a1), _single_math_signature(b2)
                    if sig1 is not None and sig1 == sig2 and del_counts.get(sig1) == 1 and ins_counts.get(sig1) == 1:
                        merged.append((gb + b2, a1 + ga))
                        index += 3
                        continue
        merged.append(parts[index])
        index += 1
    return merged


def _coalesce_changes(parts):
    """Keep changed words on either side of a shared space in one decision."""
    index = 0
    while index < len(parts):
        before, after = parts[index]
        if before == after or _contains_protected(parts[index]):
            yield before, after
            index += 1
            continue
        original, proposed = [before], [after]
        while index + 2 < len(parts):
            gap_before, gap_after = parts[index + 1]
            next_before, next_after = parts[index + 2]
            if (gap_before != gap_after or not _HORIZONTAL_SPACE.fullmatch(gap_before)
                    or next_before == next_after or _contains_protected(parts[index + 2])):
                break
            original.extend((gap_before, next_before))
            proposed.extend((gap_after, next_after))
            index += 2
        yield "".join(original), "".join(proposed)
        index += 1


def _contains_protected(part):
    return any(next(protected_spans(side), None) is not None for side in part)


def diff_segments(before, after, card_id="#1"):
    """Return ordered segments whose sides reconstruct the original and proposal."""
    if before == after:
        return [{"id": "", "kind": "equal", "before": before, "after": after}] if before else []
    left, right = tokenize(before), tokenize(after)
    parts = []
    left_index = right_index = 0
    equal = []
    for left_match, right_match in chain(_matches(left, right), [(len(left), len(right))]):
        if left_match > left_index or right_match > right_index:
            if equal:
                shared = "".join(equal)
                parts.append((shared, shared))
                equal.clear()
            original = "".join(left[left_index:left_match])
            proposed = "".join(right[right_index:right_match])
            parts.append((original, proposed))
        if left_match < len(left):
            equal.append(left[left_match])
        left_index, right_index = left_match + 1, right_match + 1
    if equal:
        shared = "".join(equal)
        parts.append((shared, shared))
    return number_segments(_coalesce_changes(_coalesce_formula_pairs(parts)), card_id)
