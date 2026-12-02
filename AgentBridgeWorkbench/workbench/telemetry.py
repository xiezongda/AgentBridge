"""Token, latency, and optimization telemetry for workflow executions."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import re


_LIGHTWEIGHT_ROLES = frozenset({"screen", "extractor", "planner", "router", "summarizer"})
_COMPLETED_STATUSES = frozenset({"completed", "success", "successful", "succeeded", "ok"})
_FAILED_STATUSES = frozenset({"failed", "error", "cancelled", "interrupted", "timed_out"})
_TERMINAL_STATUSES = _COMPLETED_STATUSES | _FAILED_STATUSES | {"partial"}
_MODEL_TRACE_STATUSES = _TERMINAL_STATUSES | {"running", "skipped"}
_SECRET_PATTERNS = (
    (re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{6,}"), r"\1[redacted]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"), "[redacted]"),
    (re.compile(r"(?i)\b((?:api[_-]?key|access[_-]?token|auth[_-]?token|secret)\s*[:=]\s*['\"]?)([^\s'\",;}{]+)"), r"\1[redacted]"),
)


def sanitize_error_text(text) -> str:
    """Mask common inline credential patterns before persisting diagnostic errors."""
    value = str(text or "")
    for pattern, replacement in _SECRET_PATTERNS:
        value = pattern.sub(replacement, value)
    return value


def _non_negative_int(value) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float) and value >= 0:
        return int(value)
    return 0


def normalize_usage(raw_usage) -> dict[str, int]:
    """Translate provider-specific usage objects into one canonical token shape."""
    if not isinstance(raw_usage, Mapping):
        return {
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "uncached_input_tokens": 0,
            "output_tokens": 0,
            "reasoning_tokens": 0,
            "total_tokens": 0,
        }

    prompt_details = raw_usage.get("prompt_tokens_details")
    prompt_details = prompt_details if isinstance(prompt_details, Mapping) else {}
    completion_details = raw_usage.get("completion_tokens_details")
    completion_details = completion_details if isinstance(completion_details, Mapping) else {}

    input_tokens = _non_negative_int(
        raw_usage.get("input_tokens")
        if raw_usage.get("input_tokens") is not None
        else raw_usage.get("prompt_tokens")
        if raw_usage.get("prompt_tokens") is not None
        else raw_usage.get("prompt_eval_count")
    )
    cached_input_tokens = _non_negative_int(
        raw_usage.get("cached_input_tokens")
        if raw_usage.get("cached_input_tokens") is not None
        else raw_usage.get("cache_read_tokens")
        if raw_usage.get("cache_read_tokens") is not None
        else prompt_details.get("cached_tokens")
    )
    if cached_input_tokens > input_tokens > 0:
        cached_input_tokens = input_tokens
    uncached_input_tokens = max(0, input_tokens - cached_input_tokens)

    output_tokens = _non_negative_int(
        raw_usage.get("output_tokens")
        if raw_usage.get("output_tokens") is not None
        else raw_usage.get("completion_tokens")
        if raw_usage.get("completion_tokens") is not None
        else raw_usage.get("eval_count")
    )
    reasoning_tokens = _non_negative_int(
        raw_usage.get("reasoning_tokens")
        if raw_usage.get("reasoning_tokens") is not None
        else raw_usage.get("reasoning_output_tokens")
        if raw_usage.get("reasoning_output_tokens") is not None
        else raw_usage.get("thinking_tokens")
        if raw_usage.get("thinking_tokens") is not None
        else completion_details.get("reasoning_tokens")
    )
    total_tokens = _non_negative_int(raw_usage.get("total_tokens"))
    if total_tokens == 0 and (input_tokens or output_tokens):
        total_tokens = input_tokens + output_tokens

    return {
        "input_tokens": input_tokens,
        "cached_input_tokens": cached_input_tokens,
        "uncached_input_tokens": uncached_input_tokens,
        "output_tokens": output_tokens,
        "reasoning_tokens": reasoning_tokens,
        "total_tokens": total_tokens,
    }


def _empty_bucket() -> dict:
    return {
        "calls": 0,
        "running": 0,
        "completed": 0,
        "failed": 0,
        "interrupted": 0,
        "partial": 0,
        "skipped": 0,
        "unknown": 0,
        "terminal_calls": 0,
        "terminal_latency_ms": 0,
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "uncached_input_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "total_tokens": 0,
        "prompt_chars": 0,
        "output_chars": 0,
        "total_latency_ms": 0,
    }


def _add_metric(bucket: dict, row: Mapping) -> None:
    status = row.get("status")
    if status in {"running", "partial", "skipped"}:
        bucket[status] += 1
    elif status in _COMPLETED_STATUSES:
        bucket["completed"] += 1
    elif status in _FAILED_STATUSES:
        bucket["failed"] += 1
        if status == "interrupted":
            bucket["interrupted"] += 1
    else:
        bucket["unknown"] += 1
    if status == "skipped":
        return
    bucket["calls"] += 1
    for field in (
        "input_tokens",
        "cached_input_tokens",
        "uncached_input_tokens",
        "output_tokens",
        "reasoning_tokens",
        "total_tokens",
        "prompt_chars",
        "output_chars",
    ):
        bucket[field] += _non_negative_int(row.get(field))
    latency = _non_negative_int(row.get("latency_ms"))
    bucket["total_latency_ms"] += latency
    if status in _TERMINAL_STATUSES:
        bucket["terminal_calls"] += 1
        bucket["terminal_latency_ms"] += latency


def _finalize_bucket(bucket: dict) -> dict:
    terminal_calls = bucket["terminal_calls"]
    inp = bucket["input_tokens"]
    cached = bucket["cached_input_tokens"]
    return {
        **bucket,
        "cache_hit_rate": round((cached / inp) * 100.0, 1) if inp > 0 else 0.0,
        "avg_latency_ms": round(bucket["terminal_latency_ms"] / terminal_calls) if terminal_calls else 0,
    }


def _timestamp_ms(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        timestamp = datetime.fromisoformat(value)
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        return round(timestamp.timestamp() * 1000)
    except (ValueError, OSError, OverflowError):
        return None


def metric_elapsed_ms(started_at, finished_at, latency_ms):
    start, finish = _timestamp_ms(started_at), _timestamp_ms(finished_at)
    recorded = _non_negative_int(latency_ms)
    return max(recorded, finish - start) if start is not None and finish is not None else recorded


def _with_elapsed(row, now_ms):
    started_at = str(row.get("started_at") or row.get("created_at") or "")
    latency_ms = _non_negative_int(row.get("latency_ms"))
    if row.get("status") == "running":
        started_ms = _timestamp_ms(started_at)
        if started_ms is not None:
            latency_ms = max(latency_ms, now_ms - started_ms)
    return {**row, "started_at": started_at, "latency_ms": latency_ms}


def _wall_clock(nodes):
    intervals = []
    for node in nodes:
        if node.get("status") == "skipped":
            continue
        started_at = node["started_at"]
        start = _timestamp_ms(started_at)
        if start is None:
            return {}
        intervals.append((start, start + node["latency_ms"], started_at))
    if not intervals:
        return {}
    start, _, started_at = min(intervals)
    result = {
        "started_at": started_at,
        "wall_clock_latency_ms": max(end for _, end, _ in intervals) - start,
    }
    finished_times = [node["finished_at"] for node in nodes if node.get("finished_at")]
    if finished_times and not any(node.get("status") == "running" for node in nodes):
        result["finished_at"] = max(finished_times)
    return result


def _session_status(bucket):
    session_status = next((node.get("session_status") for node in bucket["nodes"] if node.get("session_status")), None)
    if session_status in {"cancelled", "interrupted"}:
        return session_status
    if any(node["status"] == "running" for node in bucket["nodes"]):
        return "running"
    for status in ("cancelled", "interrupted"):
        if any(node["status"] == status for node in bucket["nodes"]):
            return status
    if bucket["partial"] or (bucket["completed"] and bucket["failed"]):
        return "partial"
    if bucket["failed"]:
        return "failed"
    if bucket["unknown"]:
        return next(
            (
                node["status"] for node in bucket["nodes"]
                if node.get("status") and node["status"] not in _MODEL_TRACE_STATUSES
            ),
            "unknown",
        )
    if bucket["completed"]:
        return "completed"
    return next((node["status"] for node in bucket["nodes"] if node["status"]), "")


def summarize_trace_usage(trace, *, now=None) -> dict:
    """Compute a lightweight usage summary directly from a session trace."""
    totals = _empty_bucket()
    now_ms = round((now if now is not None else datetime.now(timezone.utc)).timestamp() * 1000)
    by_metric = {}
    for event in trace or ():
        if not isinstance(event, Mapping) or event.get("type") != "model":
            continue
        if event.get("model_launched") is False:
            continue
        status = event.get("event")
        if status not in _MODEL_TRACE_STATUSES:
            continue
        usage = normalize_usage(event.get("usage"))
        binding = event.get("binding") if isinstance(event.get("binding"), Mapping) else {}
        row = {
            "node_id": str(event.get("node_id") or ""),
            "role": str(binding.get("role") or ""),
            "card_id": str(binding.get("card_id") or ""),
            "model_id": str(binding.get("model_id") or ""),
            "provider": str(binding.get("provider") or ""),
            "effort": str(binding.get("effort") or ""),
            "status": status,
            **usage,
            "prompt_chars": _non_negative_int(event.get("prompt_chars")),
            "output_chars": _non_negative_int(event.get("output_chars")),
            "latency_ms": _non_negative_int(event.get("latency_ms")),
            "started_at": str(event.get("started_at") or ""),
            "finished_at": event.get("finished_at"),
        }
        metric_id = event.get("metric_id") or len(by_metric)
        previous = by_metric.get(metric_id)
        if previous and previous["status"] in _TERMINAL_STATUSES:
            continue
        by_metric[metric_id] = _with_elapsed(row, now_ms)
    nodes = list(by_metric.values())
    for row in nodes:
        _add_metric(totals, row)
    return {**_finalize_bucket(totals), **_wall_clock(nodes), "nodes": nodes}


def _build_hints(model_rows: list[Mapping], by_model: list[dict], by_node: list[dict]) -> list[dict]:
    hints = []
    ultra_light = [
        item for item in by_node
        if item["effort"] == "ultra"
        and (item["role"] in _LIGHTWEIGHT_ROLES or any(k in item["node_id"] for k in ("screen", "plan", "extract")))
    ]
    if ultra_light:
        names = "、".join(item["node_label"] or item["node_id"] for item in ultra_light[:3])
        hints.append({
            "level": "warning",
            "title": "轻量节点使用了 ultra 推理强度",
            "detail": f"节点 {names} 当前以 ultra 运行；筛选、规划或提取类节点改用 medium/high 通常可减少 30%～50% 思考 token 与耗时。",
        })

    timed_out = [row for row in model_rows if row.get("status") != "completed" and "timed out" in str(row.get("error_message") or "").lower()]
    if timed_out:
        hints.append({
            "level": "warning",
            "title": f"检测到 {len(timed_out)} 次节点超时失败",
            "detail": "超时会浪费已消耗的模型调用并中断整条流程。建议在模型卡片中适当提高 timeout_s，或降低该节点的推理强度。",
        })

    huge_prompts = [row for row in model_rows if _non_negative_int(row.get("prompt_chars")) >= 30_000]
    if huge_prompts:
        max_chars = max(_non_negative_int(row.get("prompt_chars")) for row in huge_prompts)
        hints.append({
            "level": "info",
            "title": "存在超大上下文提示词",
            "detail": f"共 {len(huge_prompts)} 次调用单次输入超过 3 万字符（最高 {max_chars:,} 字符）。可调低流程的 max_context_chars 或关闭中间节点的 include_history。",
        })

    verbose_outputs = [
        row for row in model_rows
        if row.get("status") == "completed"
        and _non_negative_int(row.get("output_tokens")) >= 5_000
        and (row.get("role") in ("coordinator", "reviewer") or any(k in str(row.get("node_id") or "") for k in ("plan", "review")))
    ]
    if verbose_outputs:
        max_out = max(_non_negative_int(row.get("output_tokens")) for row in verbose_outputs)
        hints.append({
            "level": "info",
            "title": "规划或审查节点单次输出偏长",
            "detail": f"最高单次输出 {max_out:,} tokens，下游节点会重复消化这些文本。建议在节点系统提示词中要求输出精简要点清单，可显著节省输入与输出 Token。",
        })

    zero_cache_agy = [
        item for item in by_model
        if item["provider"] == "agy_cli" and item["calls"] >= 2 and item["input_tokens"] > 0 and item["cache_hit_rate"] == 0.0
    ]
    if zero_cache_agy:
        hints.append({
            "level": "info",
            "title": "agy_cli 节点当前未命中提示词缓存",
            "detail": "每次新开 agy_cli 进程都会重复计入基础系统上下文，可将高频轻任务合并步骤或交给命中缓存的节点处理。",
        })

    return hints


def summarize_metrics(rows: list[Mapping], *, now=None) -> dict:
    """Aggregate persisted node_metrics rows for the Workbench monitor UI and MCP."""
    now_ms = round((now if now is not None else datetime.now(timezone.utc)).timestamp() * 1000)
    node_rows = [_with_elapsed(row, now_ms) for row in rows]
    model_rows = [row for row in node_rows if row.get("node_type") == "model"]
    active_runs = [
        {
            "id": str(row.get("id") or ""),
            "session_id": str(row.get("session_id") or ""),
            "flow_id": str(row.get("flow_id") or ""),
            "flow_name": str(row.get("flow_name") or row.get("flow_id") or ""),
            "node_id": str(row.get("node_id") or ""),
            "node_label": str(row.get("node_label") or row.get("node_id") or ""),
            "node_type": str(row.get("node_type") or ""),
            "role": str(row.get("role") or ""),
            "card_id": str(row.get("card_id") or ""),
            "model_id": str(row.get("model_id") or ""),
            "provider": str(row.get("provider") or ""),
            "effort": str(row.get("effort") or ""),
            "status": "running",
            "input_tokens": _non_negative_int(row.get("input_tokens")),
            "cached_input_tokens": _non_negative_int(row.get("cached_input_tokens")),
            "uncached_input_tokens": _non_negative_int(row.get("uncached_input_tokens")),
            "output_tokens": _non_negative_int(row.get("output_tokens")),
            "reasoning_tokens": _non_negative_int(row.get("reasoning_tokens")),
            "total_tokens": _non_negative_int(row.get("total_tokens")),
            "prompt_chars": _non_negative_int(row.get("prompt_chars")),
            "latency_ms": _non_negative_int(row.get("latency_ms")),
            "started_at": row["started_at"],
            "created_at": str(row.get("created_at") or ""),
            **{key: row.get(key) for key in ("worker_pid", "worker_host", "worker_start_id")},
        }
        for row in node_rows
        if row.get("status") == "running"
    ]
    totals = _empty_bucket()
    by_model_map: dict[tuple[str, str, str], dict] = {}
    by_flow_map: dict[tuple[str, str], dict] = {}
    by_node_map: dict[tuple[str, str, str, str, str, str], dict] = {}
    by_session_map: dict[str, dict] = {}

    for row in model_rows:
        _add_metric(totals, row)

        model_key = (str(row.get("card_id") or ""), str(row.get("model_id") or ""), str(row.get("provider") or ""))
        if model_key not in by_model_map:
            by_model_map[model_key] = {
                **_empty_bucket(),
                "card_id": model_key[0],
                "model_id": model_key[1],
                "provider": model_key[2],
            }
        _add_metric(by_model_map[model_key], row)

        flow_key = (str(row.get("flow_id") or ""), str(row.get("flow_name") or row.get("flow_id") or ""))
        if flow_key not in by_flow_map:
            by_flow_map[flow_key] = {
                **_empty_bucket(),
                "flow_id": flow_key[0],
                "flow_name": flow_key[1],
            }
        _add_metric(by_flow_map[flow_key], row)

        node_key = (
            flow_key[0],
            str(row.get("node_id") or ""),
            str(row.get("node_label") or row.get("node_id") or ""),
            str(row.get("role") or ""),
            model_key[0],
            str(row.get("effort") or ""),
        )
        if node_key not in by_node_map:
            by_node_map[node_key] = {
                **_empty_bucket(),
                "flow_id": node_key[0],
                "flow_name": flow_key[1],
                "node_id": node_key[1],
                "node_label": node_key[2],
                "role": node_key[3],
                "card_id": node_key[4],
                "model_id": model_key[1],
                "effort": node_key[5],
            }
        _add_metric(by_node_map[node_key], row)

    for row in node_rows:
        flow_id = str(row.get("flow_id") or "")
        sid = str(row.get("session_id") or "")
        if sid not in by_session_map:
            by_session_map[sid] = {
                **_empty_bucket(),
                "session_id": sid,
                "flow_id": flow_id,
                "flow_name": str(row.get("flow_name") or flow_id),
                "last_at": str(row.get("created_at") or ""),
                "nodes": [],
            }
        sess = by_session_map[sid]
        if row.get("node_type") == "model":
            _add_metric(sess, row)
        if row.get("session_status") in {"cancelled", "interrupted"} and row.get("session_finished_at"):
            sess["finished_at"] = row["session_finished_at"]
        if str(row.get("created_at") or "") > sess["last_at"]:
            sess["last_at"] = str(row.get("created_at") or "")
        sess["nodes"].append({
            "node_id": str(row.get("node_id") or ""),
            "node_label": str(row.get("node_label") or row.get("node_id") or ""),
            "node_type": row.get("node_type"),
            "session_status": row.get("session_status"),
            "role": str(row.get("role") or ""),
            "card_id": str(row.get("card_id") or ""),
            "model_id": str(row.get("model_id") or ""),
            "effort": str(row.get("effort") or ""),
            "status": str(row.get("status") or ""),
            "input_tokens": _non_negative_int(row.get("input_tokens")),
            "cached_input_tokens": _non_negative_int(row.get("cached_input_tokens")),
            "uncached_input_tokens": _non_negative_int(row.get("uncached_input_tokens")),
            "output_tokens": _non_negative_int(row.get("output_tokens")),
            "reasoning_tokens": _non_negative_int(row.get("reasoning_tokens")),
            "total_tokens": _non_negative_int(row.get("total_tokens")),
            "prompt_chars": _non_negative_int(row.get("prompt_chars")),
            "output_chars": _non_negative_int(row.get("output_chars")),
            "latency_ms": _non_negative_int(row.get("latency_ms")),
            "started_at": row["started_at"],
            "finished_at": row.get("finished_at"),
            "error_message": str(row.get("error_message") or ""),
            "created_at": str(row.get("created_at") or ""),
        })

    by_model = sorted(
        (_finalize_bucket(bucket) for bucket in by_model_map.values()),
        key=lambda item: (item["total_tokens"], item["calls"]),
        reverse=True,
    )
    by_flow = sorted(
        (_finalize_bucket(bucket) for bucket in by_flow_map.values()),
        key=lambda item: (item["total_tokens"], item["calls"]),
        reverse=True,
    )
    by_node = sorted(
        (_finalize_bucket(bucket) for bucket in by_node_map.values()),
        key=lambda item: (item["total_tokens"], item["total_latency_ms"]),
        reverse=True,
    )
    recent_sessions = sorted(
        (
            {
                **_wall_clock([node for node in bucket["nodes"] if node["node_type"] == "model"]),
                **_finalize_bucket(bucket),
                "status": _session_status(bucket),
            }
            for bucket in by_session_map.values()
        ),
        key=lambda item: item["last_at"],
        reverse=True,
    )

    return {
        "totals": _finalize_bucket(totals),
        "active_runs": active_runs,
        "by_model": by_model,
        "by_flow": by_flow,
        "by_node": by_node,
        "recent_sessions": recent_sessions,
        "optimization_hints": _build_hints(model_rows, by_model, by_node),
        "metrics": node_rows,
    }
