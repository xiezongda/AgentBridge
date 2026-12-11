"""Read paper review artifacts and prepare draft payloads for Workbench's paper gate."""

from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3

from .formatter import resolve_card, resolve_review
from .parser import parse_review


FLOW_ID = "paper_iterative_revision_flow"
GATE_ID = "gate_author_decision"
DEFAULT_DB_PATH = Path(os.environ.get("AGENTBRIDGE_WORKBENCH_DB") or (
    Path(__file__).resolve().parents[1] / "workbench.sqlite3"
))
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_JSON_BLOCK = re.compile(r"\s*(?P<fence>`{3,}|~{3,})[ \t]*(?:json)?[ \t]*\r?\n"
                         r"(?P<body>.*?)\r?\n[ \t]*(?P=fence)\s*", re.IGNORECASE | re.DOTALL)
_PROPOSAL_NODES = (
    "route_local_rework", "route_handoff", "route_direct", "final_revision_review",
    "sol_prepare_revision", "sol_prepare_direct",
)


def _object(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _text_value(*values):
    return next((value for value in values if isinstance(value, str)), None)


def _rows(value):
    return value if isinstance(value, list) else []


def _trace_rows(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return _rows(value)


def _row_text(row):
    return (
        _text_value(row.get("before"), row.get("original")),
        _text_value(row.get("after"), row.get("proposed"), row.get("suggested")),
    )


def _display_rows(comparisons, changes, operation):
    rows = []
    for source in comparisons or changes:
        if not isinstance(source, dict):
            continue
        before, after = _row_text(source)
        if before is None or after is None:
            continue
        row = {**source, "before": before, "after": after}
        if "id" not in row and operation == "revise":
            matches = [change.get("id") for change in changes
                       if isinstance(change, dict) and _row_text(change) == (before, after)]
            if len(matches) == 1 and isinstance(matches[0], str):
                row["id"] = matches[0]
        if "evidence" not in row and "source" in row:
            row["evidence"] = row["source"]
        if isinstance(row.get("id"), str):
            row["source_id"] = row["id"]
        if "title" not in row and isinstance(row.get("location"), str):
            row["title"] = row["location"]
        rows.append(row)
    return rows


def _combined(reports, field):
    result = []
    for report in reports:
        value = report.get(field)
        for item in value if isinstance(value, list) else [value]:
            if item is not None and item not in result:
                result.append(item)
    return result


def _has_text(proposal):
    return bool(_rows(proposal.get("comparisons")) or _rows(proposal.get("changes")) or
                _text_value(proposal.get("reference_section"), proposal.get("final_text")) is not None)


def _indexed_patch(rows):
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            return {}
        item = row.get("id")
        before, after = row.get("before"), row.get("after")
        if (not isinstance(item, str) or _ID.fullmatch(item) is None or item in result
                or not isinstance(before, str) or not before or not isinstance(after, str)
                or row.get("proposed", after) != after):
            return {}
        result[item] = (before, after)
    return result


def _find_spans(text, anchors, *, ordered=False):
    spans = []
    for item, anchor in anchors:
        if not anchor:
            return None
        start = text.find(anchor)
        if start < 0 or text.find(anchor, start + 1) >= 0:
            return None
        spans.append((start, start + len(anchor), item))
    if not ordered:
        spans.sort()
    if any(left[1] > right[0] for left, right in zip(spans, spans[1:])):
        return None
    return spans


def _comparison_ids(rows):
    ids = [row.get("id") if isinstance(row, dict) else None for row in rows]
    if any(not isinstance(item, str) or not item.strip() for item in ids) or len(ids) != len(set(ids)):
        return []
    return ids


def _paper_data(proposal, *, candidate=None, intake=None, reports=(), summary=None, allow_rework=False):
    candidate, intake = candidate or {}, intake or {}
    section = _text_value(proposal.get("section_id"), intake.get("section_id"))
    sequence = proposal.get("sequence", intake.get("sequence"))
    operation = _text_value(proposal.get("operation_type"), proposal.get("source_mode"), intake.get("mode"))
    changes = _rows(proposal.get("changes"))
    comparisons = _rows(proposal.get("comparisons")) or _rows(candidate.get("comparisons"))
    default_mode = "section_merge" if operation in {"direct_apply", "section_merge"} else "patch"
    mode = _text_value(proposal.get("mode"), default_mode)
    if mode == "section_merge":
        reference = _text_value(proposal.get("final_text"), proposal.get("reference_section"),
                                candidate.get("final_text"), candidate.get("reference_section"))
    else:
        reference = _text_value(proposal.get("reference_section"), proposal.get("final_text"),
                                candidate.get("reference_section"), candidate.get("final_text"))
    baseline = _object(_object(proposal.get("baselines")).get(f"parts/{section}.md")).get("text")
    baseline = _text_value(baseline)
    author_draft = _text_value(intake.get("author_draft_verbatim"), proposal.get("author_draft_verbatim"))
    display = _display_rows(comparisons, changes, operation)
    patch = _indexed_patch(changes)
    patch_matches = bool(patch) and len(display) == len(patch) and _indexed_patch(display) == patch
    if not display and comparisons:
        display = _display_rows([], changes, operation)
    if patch_matches and baseline is not None:
        patch_matches = _find_spans(baseline, ((item, before) for item, (before, _) in patch.items())) is not None
    raw_proposal_rows = _rows(proposal.get("comparisons", proposal.get("changes")))
    rework_ids = _comparison_ids(raw_proposal_rows) if allow_rework else []
    reports = (*reports, candidate, proposal)
    rework_matches = (bool(rework_ids) and reference is not None and
                      _comparison_ids(display) == rework_ids and len(display) == len(raw_proposal_rows))
    if not display and reference is not None:
        original = baseline if operation == "direct_apply" else _text_value(author_draft, baseline)
        if original is not None:
            display = [{"before": original, "after": reference}]
    data = {
        **(summary or {}), "section_id": section, "sequence": sequence, "operation_type": operation,
        "mode": mode, "comparison_count": len(display), "proposal_status": proposal.get("status"),
        "source": proposal.get("source"), "source_mode": proposal.get("source_mode", operation),
        "evidence": proposal.get("evidence"), "comparisons": comparisons, "changes": changes,
        "reference_section": reference, "final_text": proposal.get("final_text"),
        "final_text_path": proposal.get("final_text_path"), "baseline_text": baseline, "author_draft": author_draft,
        "review_notes": _combined(reports, "review_notes"),
        "protected_items": _combined(reports, "protected_items"),
        "code_trace_notes": _combined(reports, "code_trace_notes"),
        "unresolved": _combined(reports, "unresolved"),
        "can_export_decisions": (mode == "patch" and operation in {None, "revise", "author_polish"}
                                 and proposal.get("status", "ready") == "ready" and patch_matches),
        "can_export_local_rework": rework_matches,
        "rework_comparison_ids": rework_ids,
    }
    return data, display


def _assembly(text, spans):
    parts, card_ids = [], []
    cursor = 0
    for start, stop, card_id in spans:
        parts.append(text[cursor:start])
        card_ids.append(card_id)
        cursor = stop
    parts.append(text[cursor:])
    return {"parts": parts, "card_ids": card_ids}


def _interleave(assembly, replacements):
    fragments = [assembly["parts"][0]]
    for card_id, following_text in zip(assembly["card_ids"], assembly["parts"][1:], strict=True):
        fragments.extend((replacements[card_id], following_text))
    return "".join(fragments)


def _original_section_text(data):
    if data.get("operation_type") == "direct_apply":
        return _text_value(data.get("baseline_text"))
    return _text_value(data.get("author_draft"), data.get("baseline_text"))


def _section_assembly(data, cards):
    baseline, reference = data["baseline_text"], data["reference_section"]
    if not cards:
        return None
    before = [(card["id"], card["before"]) for card in cards]
    if data["can_export_decisions"] and baseline is not None:
        spans = _find_spans(baseline, before)
        if spans is not None:
            return _assembly(baseline, spans)
    original = _original_section_text(data)
    if original is not None and (spans := _find_spans(original, before, ordered=True)) is not None:
        return _assembly(original, spans)
    if reference is None:
        return None
    after = {card["id"]: card["after"] for card in cards}
    spans = _find_spans(reference, after.items(), ordered=True)
    if spans is not None:
        return _assembly(reference, spans)
    return None


def _parse_data(data, display):
    if display:
        result = parse_review({"comparisons": display}, preserve_line_endings=True)
    elif data["reference_section"] is not None:
        result = {"format": "structured", "cards": [], "joiner": "\n\n"}
    else:
        raise ValueError("这个论文记录缺少可显示的对照或参考稿。")
    assembly = _section_assembly(data, result["cards"])
    scope = "section" if assembly is not None else "fragments" if result["cards"] else "reference_only"
    return {**result, "paper": {**data, "final_text_scope": scope}, "assembly": assembly,
            "reference_section": data["reference_section"],
            "review_notes": data["review_notes"], "protected_items": data["protected_items"]}


def parse_paper_review(payload):
    """Import a pasted paper proposal or a read-only copy of its gate preview."""
    if isinstance(payload, str) and (fenced := _JSON_BLOCK.fullmatch(payload)):
        payload = fenced["body"]
    envelope = _object(payload)
    gate = _object(envelope.get("awaiting_gate"))
    proposal = _object(gate.get("preview")) or _object(envelope.get("preview")) or envelope
    if not _has_text(proposal):
        raise ValueError("论文评审记录需要 comparisons、changes、reference_section 或 final_text。")
    data, display = _paper_data(proposal, summary={"pending": False, "status": "imported"})
    return _parse_data(data, display)


def _connect(db_path):
    path = Path(db_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"找不到 Workbench 数据库：{path}")
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


_SESSION_SELECT = """
    SELECT session_id, revision, flow_id, status, checkpoint_id, checkpoint_json,
           workflow_snapshot, trace_json, output_json, updated_at
      FROM v3_sessions
     WHERE (flow_id = ? OR (instr(workflow_snapshot, '"gate_author_decision"') > 0
                            AND instr(workflow_snapshot, '"neon_author_polish"') > 0))
"""


def _history_gate_id(checkpoint, trace_json):
    for events in (_rows(checkpoint.get("trace")), _trace_rows(trace_json)):
        for event in reversed(events):
            if (isinstance(event, dict) and event.get("node_id") == GATE_ID
                    and event.get("event") in ("awaiting_human", "decision")):
                if checkpoint_id := _text_value(event.get("checkpoint_id")):
                    return checkpoint_id
    return None


def _stored_paper(row):
    checkpoint = _object(row["checkpoint_json"])
    outputs = _object(checkpoint.get("outputs"))
    gate = _object(checkpoint.get("awaiting_gate"))
    gate_id = gate.get("node_id", gate.get("gate_id"))
    pending = row["status"] == "awaiting_human"
    stored_output = _object(row["output_json"])
    proposals = [_object(outputs.get(node)) for node in _PROPOSAL_NODES]
    if pending:
        if gate_id != GATE_ID or not row["checkpoint_id"] or gate.get("checkpoint_id") != row["checkpoint_id"]:
            return None
        proposal = _object(gate.get("preview"))
        if not _has_text(proposal) or proposal.get("operation_type") == "partition":
            return None
    else:
        if row["status"] == "running":
            return None
        proposal = next((item for item in [*proposals, stored_output] if _has_text(item)), {})
    intake = _object(outputs.get("sol_intake"))
    operation = proposal.get("operation_type", intake.get("mode"))
    candidate_node = "neon_revise_draft" if operation == "revise" else "neon_author_polish"
    candidate = _object(outputs.get(candidate_node))
    if not _has_text(proposal) and not _has_text(candidate):
        return None
    if operation == "partition":
        return None
    allow_rework = False
    if pending and operation == "author_polish" and "paper_rework" not in checkpoint:
        nodes = _rows(_object(row["workflow_snapshot"]).get("nodes"))
        config = next((_object(node.get("config")) for node in nodes
                       if isinstance(node, dict) and node.get("id") == gate_id), {})
        branch = _object(config.get("paper_local_rework"))
        router = _text_value(branch.get("router"))
        target = _text_value(branch.get("target"))
        allow_rework = bool(router and target and _object(checkpoint.get("route_targets")).get(router) == gate_id)
    round_id = row["checkpoint_id"] if pending else _history_gate_id(checkpoint, row["trace_json"])
    summary = {"id": row["session_id"], "session_id": row["session_id"], "checkpoint_id": row["checkpoint_id"],
               "round_id": round_id, "flow_id": row["flow_id"], "revision": row["revision"], "status": row["status"],
               "pending": pending, "updated_at": row["updated_at"]}
    latest_review = _object(outputs.get("astra_review_r2")) or _object(outputs.get("astra_review_r1"))
    reports = [latest_review, _object(outputs.get("astra_fact_check")), _object(outputs.get("route_facts"))]
    if not pending:
        reports.extend(item for item in proposals if item.get("status") == "preflight_failed")
    data, display = _paper_data(proposal, candidate=candidate, intake=intake, reports=reports,
                                summary=summary, allow_rework=allow_rework)
    if not display and data["reference_section"] is None:
        return None
    section_label = data["section_id"] or "论文章节"
    sequence = data["sequence"]
    round_label = f" · 第 {sequence} 次修订" if sequence is not None else ""
    data["label"] = f"{section_label}{round_label} · {'待确认' if pending else '历史'}"
    return data, display


def list_paper_reviews(db_path=DEFAULT_DB_PATH):
    """List importable paper sessions, with pending gate snapshots first."""
    fields = ("id", "session_id", "checkpoint_id", "round_id", "flow_id", "revision", "status", "pending", "section_id",
              "sequence", "operation_type", "mode", "comparison_count", "updated_at", "label",
              "can_export_decisions", "can_export_local_rework")
    with closing(_connect(db_path)) as connection:
        rows = connection.execute(_SESSION_SELECT + " ORDER BY status = 'awaiting_human' DESC, updated_at DESC, rowid DESC",
                                  (FLOW_ID,))
        reviews = []
        for row in rows:
            if (stored := _stored_paper(row)) is not None:
                paper, _ = stored
                reviews.append({key: paper[key] for key in fields})
        return reviews


def load_paper_review(db_path, review_id, checkpoint_id=None):
    """Load a paper session and optionally require the pending checkpoint ID selected in the list."""
    with closing(_connect(db_path)) as connection:
        row = connection.execute(_SESSION_SELECT + " AND session_id = ?", (FLOW_ID, review_id)).fetchone()
    if row is None:
        raise KeyError(f"找不到论文评审会话 {review_id}。")
    if checkpoint_id is not None and (row["status"] != "awaiting_human" or row["checkpoint_id"] != checkpoint_id):
        raise ValueError("这轮待确认记录已更新，请从列表重新选择。")
    if (stored := _stored_paper(row)) is None:
        raise ValueError("这个会话缺少可导入的论文对照或参考稿。")
    return _parse_data(*stored)


def _waive_reason(card_state, overall):
    states = [card_state, *_object(card_state.get("segments")).values()]
    notes = [state["note"] for state in states if isinstance(state, dict)
             and isinstance(state.get("note"), str) and state["note"].strip()]
    if not notes and overall.get("status") == "reject" and isinstance(overall.get("note"), str):
        notes.append(overall["note"])
    return "\n".join(dict.fromkeys(notes))


def _card_is_rejected(card, card_state, default_status):
    card_state = _object(card_state)
    card_status = card_state.get("status")
    if card_status == "edit":
        return False
    effective_default = card_status if card_status in ("accept", "reject") else default_status
    segments = [seg for seg in card.get("segments", []) if seg.get("kind") != "equal"]
    if not segments:
        return effective_default == "reject"
    seg_states = _object(card_state.get("segments"))
    for seg in segments:
        sub = _object(seg_states.get(seg.get("id")))
        sub_status = sub.get("status")
        if sub_status == "edit":
            return False
        effective = sub_status if sub_status in ("accept", "reject") else effective_default
        if effective != "reject":
            return False
    return True


def resolve_paper_text_with_scope(review, state=None):
    """Produce the selected section and its effective scope ('section', 'fragments', or 'reference_only')."""
    paper = _object(review.get("paper"))
    if not review["cards"]:
        if paper.get("mode") == "section_merge" and isinstance(paper.get("final_text"), str):
            return paper["final_text"], paper.get("final_text_scope") or "reference_only"
        return review.get("reference_section") or "", "reference_only"
    state = _object(state)
    overall = _object(state.get("overall"))
    default = "reject" if overall.get("status") == "reject" else "accept"
    card_states = _object(state.get("cards"))
    replacements = {card["id"]: resolve_card(card, card_states.get(card["id"]), default)
                    for card in review["cards"]}
    original = _original_section_text(paper)
    all_before = original is not None and all(replacements[card["id"]] == card["before"] for card in review["cards"])
    if all_before and all(_card_is_rejected(card, card_states.get(card["id"]), default) for card in review["cards"]):
        return original, "section"
    if paper.get("mode") == "section_merge" and isinstance(paper.get("final_text"), str) and all(
        replacements[card["id"]] == card["after"] for card in review["cards"]
    ):
        return paper["final_text"], "section"
    if all_before:
        return original, "section"
    assembly = review.get("assembly")
    if assembly is None:
        return resolve_review(review, state), "fragments"
    return _interleave(assembly, replacements), "section"


def resolve_paper_text(review, state=None):
    """Produce the selected section when exact anchors provide its surrounding text."""
    return resolve_paper_text_with_scope(review, state)[0]


def build_decisions(review, state=None):
    """Translate exactly matched patch selections to author decisions without submitting them."""
    paper = _object(review.get("paper"))
    if not paper.get("can_export_decisions"):
        raise ValueError("逐项决定需要逐字匹配补丁的对照和完整的改动编号。")
    state = _object(state)
    overall = _object(state.get("overall"))
    if overall.get("status") == "edit":
        raise ValueError("逐项决定需要每条改动的定稿。请在对应条目中编辑。")
    default = "reject" if overall.get("status") == "reject" else "accept"
    cards = {card.get("source_id"): card for card in review["cards"]}
    changes = _indexed_patch(paper["changes"])
    if cards.keys() != changes.keys() or len(cards) != len(review["cards"]):
        raise ValueError("对照编号与补丁编号不一致。请重新导入。")
    decisions = []
    for item, (before, after) in changes.items():
        card = cards[item]
        if (card["before"], card["after"]) != (before, after):
            raise ValueError(f"条目 {item} 与冻结补丁的文字不一致。请重新导入。")
        card_state = _object(_object(state.get("cards")).get(card["id"]))
        final = resolve_card(card, card_state, default_status=default)
        if final == after:
            decision = {"decision": "ACCEPT"}
        elif final == before:
            reason = _waive_reason(card_state, overall)
            if not reason.strip():
                raise ValueError(f"条目 {card['id']} 保留原文时，请填写理由。")
            decision = {"decision": "WAIVE", "reason": reason}
        else:
            decision = {"decision": "MERGE", "text": final}
        decisions.append({"id": item, **decision})
    return {"decisions": decisions}


def build_local_rework(review, state=None, *, rework_items=None, instruction=None):
    """Prepare the first author-polish gate's local rework request without submitting it."""
    paper = _object(review.get("paper"))
    if not paper.get("can_export_local_rework"):
        raise ValueError("局部重改适用于作者润色流程首次待确认的对照。")
    state = _object(state)
    if rework_items is None:
        rework_items = state.get("rework_items")
    if instruction is None:
        instruction = state.get("rework_instruction")
    if not isinstance(rework_items, (list, tuple)) or not rework_items:
        raise ValueError("请选择至少一条需要局部重改的对照。")
    if not isinstance(instruction, str) or not instruction.strip():
        raise ValueError("请填写局部重改要求。")
    by_display = {card["id"]: card.get("source_id") for card in review["cards"]}
    ids = paper["rework_comparison_ids"]
    selected = []
    for item in rework_items:
        if not isinstance(item, str):
            raise ValueError("局部重改条目需要有效的对照编号。")
        source_id = by_display.get(item, item)
        if source_id not in ids or source_id in selected:
            raise ValueError(f"请选择有效且不重复的对照编号，当前为 {item}。")
        selected.append(source_id)
    return {"action": "local_rework", "locked_items": [item for item in ids if item not in selected],
            "rework_items": selected, "instruction": instruction}
