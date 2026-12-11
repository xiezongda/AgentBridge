"""Review marked text and read Workbench paper checkpoints through a separate draft store."""

from pathlib import Path

from .formatter import format_feedback, resolve_review
from .paper_bridge import (
    build_decisions, build_local_rework, list_paper_reviews, load_paper_review, parse_paper_review,
    resolve_paper_text, resolve_paper_text_with_scope,
)
from .parser import decode_structured_source, parse_review
from .store import ReviewStore


class RedlineReview:
    def __init__(self, database):
        self.database = Path(database).resolve()
        self.store = ReviewStore(self.database.parent / "data" / "redline_review" / self.database.name)

    def open(self, *, session_id=None, markdown=None, comparisons=None, paper=None, title=None, before=None,
             after=None, paper_session_id=None, checkpoint_id=None):
        if checkpoint_id is not None and paper_session_id is None:
            raise ValueError("checkpoint_id 需要与 paper_session_id 一同提供。")
        inputs = [session_id, paper_session_id, markdown, comparisons, paper, before if before is not None else after]
        if sum(value is not None for value in inputs) > 1:
            raise ValueError("请选择一种审阅来源，或传入一个已有会话 ID。")
        if session_id is not None:
            return self.read(session_id)
        if paper_session_id is not None:
            return self.import_paper(paper_session_id, checkpoint_id=checkpoint_id)
        if all(value is None for value in inputs):
            return {"session": None, "sessions": []}
        if paper is not None:
            review = parse_paper_review(paper)
        elif markdown is not None:
            return self.import_source(markdown, title)
        elif comparisons is not None:
            review = parse_review(comparisons, preserve_line_endings=True)
        else:
            if before is None or after is None:
                raise ValueError("请同时提供 before 和 after，可用空字符串表示新增或删除。")
            review = parse_review(None, before=before, after=after, preserve_line_endings=True)
        return self._create(review, title)

    def import_source(self, source, title=None):
        source = decode_structured_source(source)
        paper_fields = {"reference_section", "changes", "operation_type", "awaiting_gate"}
        preview = source.get("preview") if isinstance(source, dict) else None
        if isinstance(source, dict) and (paper_fields & source.keys() or isinstance(preview, dict)):
            review = parse_paper_review(source)
        else:
            review = parse_review(source, preserve_line_endings=not isinstance(source, str))
        return self._create(review, title)

    def _create(self, review, title=None, *, paper_key=None):
        if not review["cards"] and review.get("reference_section") is None:
            raise ValueError("未找到修订对照。请粘贴带标注的修订文本或 before/after 对照。")
        session = self.store.create(review, title, paper_key=paper_key)
        return self.read(session["session_id"])

    def read(self, session_id=None):
        result = self.store.snapshot(session_id)
        if result["session"] is not None:
            result["session"].update(self._preview(result["session"]))
        return result

    def list_paper(self, limit):
        return {"sessions": list_paper_reviews(self.database)[:limit]}

    def import_paper(self, session_id, checkpoint_id=None):
        review = load_paper_review(self.database, session_id, checkpoint_id=checkpoint_id)
        paper = review["paper"]
        round_id = paper.get("round_id") or f"revision:{paper['revision']}"
        key = [session_id, round_id, paper.get("sequence")]
        return self._create(review, paper.get("label"), paper_key=key)

    @staticmethod
    def _preview(session):
        state = session["state"]
        review = session["review"]
        generated = format_feedback(review, state, mode=state["mode"], prefix=state["prefix"])
        draft = state["feedback_draft"]
        final_text = resolve_paper_text(review, state) if "paper" in review else resolve_review(review, state)
        return {"generated_feedback": generated, "feedback": generated if draft is None else draft, "final_text": final_text}

    def save(self, session_id, state, revision):
        session = self.store.save(session_id, state, revision)
        return {"revision": session["revision"], "updated_at": session["updated_at"], **self._preview(session)}

    def export(self, session_id, *, rework_items=None, instruction=None):
        session = self.store.get(session_id)
        review = session["review"]
        state = session["state"]
        result = {"session_id": session_id, "revision": session["revision"], **self._preview(session),
                  "decisions": None, "local_rework": None}
        paper = review.get("paper", {})
        if paper:
            provenance = ("session_id", "checkpoint_id", "section_id", "sequence", "status", "mode",
                          "final_text_scope", "can_export_decisions", "can_export_local_rework")
            result["paper"] = {key: paper[key] for key in provenance if key in paper}
            _, effective_scope = resolve_paper_text_with_scope(review, state)
            result["paper"]["final_text_scope"] = effective_scope
            if paper.get("can_export_decisions"):
                try:
                    result["decisions"] = build_decisions(review, state)["decisions"]
                except ValueError as exc:
                    result["decisions_error"] = str(exc)
        if rework_items is None:
            rework_items = state["rework_items"]
        if instruction is None:
            instruction = state["rework_instruction"]
        if rework_items or instruction:
            try:
                if paper.get("can_export_local_rework"):
                    current = load_paper_review(self.database, paper["session_id"], checkpoint_id=paper["checkpoint_id"])
                    if not current["paper"]["can_export_local_rework"]:
                        raise ValueError("这轮待确认记录已更新，请从论文会话重新载入。")
                result["local_rework"] = build_local_rework(review, state, rework_items=rework_items,
                                                             instruction=instruction)
            except (KeyError, ValueError, OSError) as exc:
                result["local_rework_error"] = str(exc)
        return result
