"""Per-turn, opt-in references. A preview never grants permissions or runs a model."""

from heapq import nlargest
import json
import math

from .context_notes import change_note, identity, notes
from .context_rank import Ranker, flag_conflicts, instant
from .history_api import history_path
from .project_memory import confirmed_for_project, context_history, source_text
from .projects import project_for_run


# Existing API clients choose an explicit history project and receive up to five
# matching confirmed notes. The project centre chooses individual, versioned items.
PROJECT_REFERENCE_LIMIT = 5
DEFAULT_BUDGET = 6000
HISTORY_LIMIT = 20
_PROFILE = {"goal": ("knowledge", "项目目标"), "progress": ("state", "进展"),
            "next_step": ("state", "下一步"), "decisions": ("decision", "项目决策")}
_LAYER = {"decision": "decision", "todo": "state", "result": "state",
          "failure": "knowledge", "requirement": "knowledge"}
_HOSTS = ("codex", "antigravity", "antigravity-cli")
_STALE = "条目已变更、过期或不属于该项目，请重新预览。"


def _profile(store, project_id):
    if not isinstance(project_id, str) or not (profile := project_for_run(store, project_id)):
        raise ValueError("请选择已登记的项目。")
    return profile


def _positive(n, label):
    if type(n) is not int or n < 1:
        raise ValueError(f"{label}需要正整数。")
    return n


def _request_text(value):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    if "\0" in text:
        raise ValueError("检索词不能包含空字符。")
    return text.strip()


def _entry(key, revision, layer, text, updated_at, **extra):
    return dict(key=key, revision=revision, layer=layer, text=text, updated_at=updated_at,
                status="active", pinned=False, expires_at="", editable=False, **extra)


def _local(store, profile):
    for name, (layer, title) in _PROFILE.items():
        text = profile.get(name, "").strip()
        if text:
            yield _entry(f"profile:{profile['id']}:{name}", profile["revision"], layer,
                         text, profile["updated_at"], kind=title)
    yield from notes(store, profile["id"])


def _evidence(item):
    source = {k: item[k] for k in ("cid", "line", "snapshot", "host", "created_at", "role")}
    suffix = f"{item['mid']}:{item['snapshot']}"
    if "memory_id" in item:
        return _entry(f"confirmed:{suffix}:{item['memory_id']}", item["revision"], _LAYER[item["kind"]],
                      item["text"], item["created_at"], source=source, kind=item["kind"],
                      memory_id=item["memory_id"])
    return _entry("raw:" + suffix, 1, "history", item["text"], item["created_at"],
                  source=source, kind=item["role"])


def _reference(row):
    label = row.get("kind", row["layer"])
    source = row.get("source")
    where = f"{source['cid']} L{source['line']}" if source else row["layer"]
    return f"[Project memory, reference only | {label} | {where}] {row['text']}"


def _prepare(store, rows):
    # Redact captured model credentials before preview, measurement and execution.
    if not rows:
        return
    texts = store._redact_thread_data([row["text"] for row in rows])
    for row, text in zip(rows, texts):
        row.update(text=text, conflicts=[], selected=False)
        encoded = json.dumps(_reference(row), ensure_ascii=False) + ","
        ascii_chars = sum(c.isascii() for c in encoded)
        row["cost_chars"] = len(encoded)
        row["tokens"] = len(encoded) - ascii_chars + math.ceil(ascii_chars / 4)
    flag_conflicts(rows)


def _sort_key(row):
    return (row["status"] == "active", row["pinned"], row["score"], row["updated_at"], row["key"])


def _candidates(store, profile, data, ranker, notices):
    hosts = data.get("hosts", [])
    if not isinstance(hosts, list) or any(host not in _HOSTS for host in hosts):
        raise ValueError("无效的历史来源。")
    raw = data.get("include_history", False)
    if type(raw) is not bool:
        raise ValueError("检索历史消息需要布尔值。")
    limit = _positive(data.get("history_limit", HISTORY_LIMIT), "历史展示条数")
    since = instant(data["since"]) if data.get("since", "") != "" else None
    until = instant(data["until"], end=True) if data.get("until", "") != "" else None
    if since and until and since > until:
        raise ValueError("开始时间不得晚于截止时间。")
    rows = []
    filtered = clipped = matches = 0

    def consider(row, exact=None):
        nonlocal filtered
        row["score"], row["reason"] = ranker.rank(row["text"], row["updated_at"], exact=exact)
        if not row["score"] and ranker.query and row["layer"] == "history":
            filtered += 1
            return False
        return True

    for row in _local(store, profile):
        stamp = instant(row["updated_at"])
        if (since and stamp < since) or (until and stamp > until):
            continue
        if consider(row):
            rows.append(row)

    db = history_path(store)
    project = profile.get("history_project") or profile["id"]

    def historical():
        nonlocal clipped, matches
        for item in context_history(db, project, hosts=hosts, raw=raw, query=ranker.query,
                                    since=since.isoformat() if since else "", until=until.isoformat() if until else ""):
            if item.get("clipped"):
                clipped += 1
                continue
            row = _evidence(item)
            if not consider(row, item.get("exact")):
                continue
            if row["layer"] == "history":
                matches += 1
                yield row
            else:
                rows.append(row)

    if db and db.is_file() and project != "未归类":
        rows.extend(nlargest(limit, historical(), key=_sort_key))
    else:
        notices.append("未找到已归类的项目历史库，仅列出手工记忆和项目资料。")
    if hosts:
        notices.append("来源筛选仅适用于历史原文及从原文确认的记忆。")
    if clipped:
        notices.append(f"历史库中有 {clipped} 条原文已截断，未作为引用候选。")
    if matches > limit:
        notices.append(f"原文匹配 {matches} 条，仅显示排名前 {limit} 条，可缩小检索范围或调整 history_limit。")
    if matches:
        notices.append("历史消息需手动选择，发送前请核对是否含敏感信息。")
    return rows, max(0, matches - limit) + filtered + clipped


def _preview(store, profile, data):
    if data.keys() - {"action", "query", "user_input", "hosts", "since", "until", "include_history",
                      "budget_chars", "history_limit"} or not isinstance(data.get("query", ""), str):
        raise ValueError("上下文预览参数无效。")
    budget = _positive(data.get("budget_chars", DEFAULT_BUDGET), "字符预算")
    query = data.get("query", "").strip() or data.get("user_input", "")
    ranker = Ranker(_request_text(query))
    notices = []
    rows, omitted = _candidates(store, profile, data, ranker, notices)
    _prepare(store, rows)
    if data.get("query", "").strip():
        # Show contrary notes even if only one side matched. Filtering them out
        # before detecting conflicts would silently pick a side.
        matching = {row["key"] for row in rows if row["score"]}
        visible = [row for row in rows if row["score"] or matching.intersection(row["conflicts"])]
        omitted += len(rows) - len(visible)
        rows = visible
    if omitted:
        notices.append(f"有 {omitted} 条内容未列入候选，包含无关或未展示的消息。")
    rows.sort(key=_sort_key, reverse=True)
    spent = tokens = over = 0
    items = []
    for row in rows:
        if row["status"] != "active":
            row["reason"] = "已失效，不能引用"
        elif row["layer"] == "history":
            row["reason"] += "，原文需手动选择"
        elif row["conflicts"]:
            row["reason"] += "，内容冲突，请核对后选一条"
        elif row["pinned"] or row["score"]:
            if row["pinned"]:
                row["reason"] = "已置顶，" + row["reason"]
            if spent + row["cost_chars"] > budget:
                over += 1
                row["reason"] += "，超出预算未选"
            else:
                row["selected"] = True
                items.append({k: row[k] for k in ("key", "revision")})
                spent += row["cost_chars"]
                tokens += row["tokens"]
    if over:
        notices.append(f"预算为 {budget} 字符，{over} 条候选未能完整放入，均未截断。")
    if any(row["conflicts"] for row in rows):
        notices.append("疑似冲突项未预选。请核对原文，选用其中一项或停用旧记忆。")
    notices.append("字符数含引用标签，token 数为估算。节点禁用上下文或提示长度不足时可能省略整条引用。")
    selection = dict(project_id=profile["id"], project_revision=profile["revision"], items=items,
                     budget_chars=budget)
    return dict(rows=rows, selection=selection, budget_chars=budget, selected_chars=spent,
                estimated_tokens=tokens, omitted=omitted + len(rows) - len(items), notices=notices)


def _load_items(store, profile, items):
    if not isinstance(items, list):
        raise ValueError("引用条目需要列表。")
    pairs = [identity(item) for item in items]
    wanted = dict(pairs)
    if len(wanted) != len(pairs):
        raise ValueError("请勿重复选择同一条内容。")
    found = {row["key"]: row for row in _local(store, profile) if row["key"] in wanted}
    mids = set()
    for key in wanted.keys() - found.keys():
        if not key.startswith(("raw:", "confirmed:")):
            raise ValueError(_STALE)
        try:
            mid = int(key.split(":", 2)[1])
            if not 0 < mid < 2**63:
                raise ValueError
        except ValueError:
            raise ValueError(_STALE) from None
        mids.add(mid)
    if mids:
        project = profile.get("history_project") or profile["id"]
        for item in context_history(history_path(store), project, raw=any(k.startswith("raw:") for k in wanted),
                                    mids=tuple(mids)):
            row = _evidence(item)
            if row["key"] in wanted and not item.get("clipped"):
                found[row["key"]] = row
    if any(key not in found or found[key]["revision"] != rev or found[key]["status"] != "active"
           for key, rev in pairs):
        raise ValueError(_STALE)
    rows = [found[key] for key in wanted]
    confirmed_ids = [row["memory_id"] for row in rows if "memory_id" in row]
    if len(set(confirmed_ids)) != len(confirmed_ids):
        raise ValueError("同一条已确认记忆只需选择一个来源。")
    _prepare(store, rows)
    if any(row["conflicts"] for row in rows):
        raise ValueError("所选上下文包含相互冲突的记忆，请核对后选一条。")
    return rows


def _resolve(store, project_id, selection):
    profile = _profile(store, project_id)
    if (not isinstance(selection, dict) or set(selection) != {"items", "project_id", "project_revision", "budget_chars"}
            or selection["project_id"] != project_id or type(selection["project_revision"]) is not int
            or selection["project_revision"] != profile["revision"]):
        raise ValueError("上下文所属项目或版本不符，请重新预览。")
    budget = _positive(selection["budget_chars"], "字符预算")
    rows = _load_items(store, profile, selection["items"])
    if sum(row["cost_chars"] for row in rows) > budget:
        raise ValueError(f"所选上下文超出 {budget} 字符预算，请减少条目或提高预算。")
    return profile, rows


def resolve_selection(store, project_id, selection, *, citations=None):
    """Re-read by identity and revision. Never trust text supplied by a browser."""
    _, rows = _resolve(store, project_id, selection)
    if citations is not None:
        citations.extend(row["source"] for row in rows if row.get("source"))
    return [_reference(row) for row in rows]


def context_request(store, project_id, data):
    profile = _profile(store, project_id)
    action = data.get("action")
    if action == "preview":
        return _preview(store, profile, data)
    if action in ("save", "retire"):
        return change_note(store, project_id, data)
    if action == "read":
        row, = _load_items(store, profile, [{k: v for k, v in data.items() if k != "action"}])
        text = row["text"]
        source = row.get("source")
        if source:
            project = profile.get("history_project") or profile["id"]
            text = store._redact_thread_data(source_text(history_path(store), project, source))
        return dict(text=text, source=source)
    raise ValueError("未知的上下文操作。")


def project_references(store, workflow, project, user_input, *, selection=None, project_id=None):
    if selection is None and project is None:
        return {}
    if not workflow or workflow.get("format_version") != 3 or not any(
        node["type"] == "model" and node["config"].get("include_thread_context") is not False
        for node in workflow["nodes"]
    ):
        raise ValueError("此流程没有接受项目背景的 V3 模型节点，请取消引用项目记忆。")
    if selection is not None:
        if project is not None:
            raise ValueError("请勿同时使用项目自动检索与逐条引用。")
        profile, chosen = _resolve(store, project_id, selection)
        if not chosen:
            return {}
        project = profile.get("history_project") or profile["id"]
        total = len(chosen)
    else:
        profile = project_for_run(store, project_id)
        if profile and profile["history_project"] != project:
            raise ValueError("所选记忆不属于当前项目。")
        rows = confirmed_for_project(history_path(store), project)
        if not rows:
            raise ValueError("该项目还没有已确认的记忆。请先在历史检索中确认，或取消本轮引用。")
        total = len(rows)
        ranker = Ranker(_request_text(user_input))
        candidates = []
        for item in rows:
            score, _ = ranker.rank(item["text"], item["created_at"])
            source = {k: item[k] for k in ("cid", "line", "snapshot")}
            candidates.append(dict(item, source=source, key=str(item["memory_id"]), score=score,
                                   status="active", layer=_LAYER[item["kind"]], conflicts=[]))
        flag_conflicts(candidates)
        chosen = nlargest(PROJECT_REFERENCE_LIMIT,
                          (r for r in candidates if r["score"] and not r["conflicts"]), key=lambda r: r["score"])
    return {
        "memory_project": project, "memory_total": total, "memory_count": len(chosen),
        "memory_sources": [dict(**row.get("source", {}), **{k: row[k] for k in
                            ("memory_id", "revision", "kind", "key", "layer") if k in row}) for row in chosen],
        "memory_references": [_reference(row) for row in chosen],
    }
