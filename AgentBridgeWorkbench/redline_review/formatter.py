DEFAULT_PREFIX = "修改意见：没有意见的默认同意修改。"
_REJECT_PREFIX = "修改意见：没有意见的默认保留原文。"

_DEFAULT_LABELS = {"accept": "默认同意修改。", "reject": "默认保留原文。"}


def _default_status(state, inherited):
    status = state.get("status")
    return status if status in ("accept", "reject") else inherited


def _resolve_part(part, state, inherited):
    if state.get("status") == "edit":
        return state.get("edited_text", "")
    return part["before"] if _default_status(state, inherited) == "reject" else part["after"]


def resolve_card(card, card_state=None, default_status="accept"):
    """Apply whole-card choices and explicit exceptions on individual changes."""
    card_state = card_state or {}
    segment_states = card_state.get("segments") or {}
    if card_state.get("status") == "edit" or not segment_states:
        return _resolve_part(card, card_state, default_status)
    inherited = _default_status(card_state, default_status)
    return "".join(
        _resolve_part(segment, segment_states.get(segment["id"], {}), inherited)
        if segment["id"] else segment["after"]
        for segment in card["segments"]
    )


def resolve_review(review, state=None):
    """Compose the final text, taking the proposed version by default."""
    state = state or {}
    inherited = _default_status(state.get("overall") or {}, "accept")
    card_states = state.get("cards") or {}
    return review.get("joiner", "\n\n").join(
        resolve_card(card, card_states.get(card["id"]), inherited)
        for card in review["cards"]
    )


def _quoted(text):
    return f"“{text}”"


def _change_response(status, part, edited_text):
    before, after = part["before"], part["after"]
    if status == "reject":
        if not before and after:
            return f"{_quoted(after)}不添加。"
        if before and not after:
            return f"保留{_quoted(before)}。"
        return f"保留{_quoted(before)}，取消改为{_quoted(after)}。"
    if status == "accept":
        if not before and after:
            return f"同意添加{_quoted(after)}。"
        if before and not after:
            return f"同意删除{_quoted(before)}。"
        return f"同意改为{_quoted(after)}。"
    label, original = ("拟新增文字", after) if not before else (
        ("拟删除文字", before) if not after else ("拟替换文字", after)
    )
    replacement = _quoted(edited_text) if edited_text else "空文本"
    return f"{label}{_quoted(original)}改为{replacement}。"


def _feedback_line(label, state, mode, inherited, *, part=None, show_status=True, has_exceptions=False):
    status = state.get("status", "pending")
    note = state.get("note", "").strip()
    report_status = show_status and (
        mode == "full" or status in ("reject", "edit") or (status == "accept" and inherited == "reject")
    )
    entries = []
    if report_status:
        if status == "pending":
            entries.append(_DEFAULT_LABELS[inherited])
        elif part is None or has_exceptions:
            entries.append(_DEFAULT_LABELS[status])
        else:
            entries.append(_change_response(status, part, state.get("edited_text", "")))
    if note:
        entries.append(f"意见：{note}")
    return f"{label}：{' '.join(entries)}" if entries else ""


def format_feedback(review, state=None, *, mode="incremental", prefix=DEFAULT_PREFIX):
    """Create Chinese feedback from decisions and notes in manuscript order."""
    if mode not in ("incremental", "full"):
        raise ValueError("反馈模式应为 incremental 或 full")
    state = state or {}
    overall = state.get("overall") or {}
    card_states = state.get("cards") or {}
    inherited = _default_status(overall, "accept")
    if prefix == DEFAULT_PREFIX and inherited == "reject":
        prefix = _REJECT_PREFIX
    lines = [prefix, _feedback_line("总评", overall, mode, "accept", show_status=overall.get("status") != "edit")]
    for card in review["cards"]:
        card_id = card["id"]
        card_state = card_states.get(card_id, {})
        segment_states = card_state.get("segments") or {}
        local_default = _default_status(card_state, inherited)
        card_edit = card_state.get("status") == "edit"
        has_exceptions = not card_edit and any(
            segment_state.get("status") in ("edit", "reject" if local_default == "accept" else "accept")
            for segment_state in segment_states.values()
        )
        lines.append(_feedback_line(
            card_id, card_state, mode, inherited, part=card, has_exceptions=has_exceptions,
        ))
        for segment in card["segments"]:
            segment_id = segment["id"]
            if segment_id:
                subnumber = segment_id.rsplit(".", 1)[-1]
                lines.append(_feedback_line(
                    f"{card_id}({subnumber})", segment_states.get(segment_id, {}), mode, local_default,
                    part=segment, show_status=not card_edit,
                ))
    return "\n".join(line for line in lines if line)
