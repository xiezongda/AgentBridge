"""Project references for one explicitly selected V3 turn, independent of approvals."""

import json
import re

from .history_api import history_path
from .project_memory import confirmed_for_project


# The UI and MCP describe this selection. Never shorten the stored notes or replace a gate's input.
PROJECT_REFERENCE_LIMIT = 5


def _terms(text):
    words = set()
    for token in re.findall(r"[a-z0-9_][a-z0-9_.-]*|[\u3400-\u9fff]+", text.casefold()):
        if token[0].isascii():
            words.add(token.strip(".-"))
        else:
            words.update(token[i:i+2] for i in range(len(token)-1))
    return words


def project_references(store, workflow, project, user_input):
    if project is None:
        return {}
    if workflow.get("format_version") != 3 or not any(
        node["type"] == "model" and node["config"].get("include_thread_context") is not False
        for node in workflow["nodes"]
    ):
        raise ValueError("此流程没有接受项目背景的 V3 模型节点，请取消引用项目记忆。")
    rows = confirmed_for_project(history_path(store), project)
    if not rows:
        raise ValueError("该项目还没有已确认的记忆。请先在历史检索中确认，或取消本轮引用。")
    request = user_input if isinstance(user_input, str) else json.dumps(user_input, ensure_ascii=False)
    terms = _terms(request)
    # Input is newest first. Stable ordering keeps that order for tied or unmatched notes.
    rows.sort(key=lambda row: len(terms & _terms(row["text"])), reverse=True)
    chosen = rows[:PROJECT_REFERENCE_LIMIT]
    return {
        "memory_project": project, "memory_total": len(rows), "memory_count": len(chosen),
        "memory_sources": [
            {k: row[k] for k in ("memory_id", "revision", "snapshot", "cid", "line", "kind")}
            for row in chosen
        ],
        "memory_references": [
            f"[Project memory, reference only | {row['kind']} | {row['cid']} L{row['line']}] {row['text']}"
            for row in chosen
        ],
    }
