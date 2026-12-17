"""Invoke CLI and HTTP providers and translate their output to one response shape."""

from __future__ import annotations

from collections.abc import Mapping
import ctypes
from ctypes import wintypes
from email.utils import parsedate_to_datetime
import errno
from http.client import HTTPConnection, HTTPException, HTTPSConnection, IncompleteRead, RemoteDisconnected
import inspect
import json
import math
import os
from queue import Empty, Queue
import re
import signal
import socket
import ssl
import subprocess
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPHandler, HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener

from . import task_control

from .models import _validate_base_url, cli_path_mode, resolve_cli_executable
from .network_recovery import NetworkRecoveryTimeout, ROUTE_CHECK_S, guard_for
from .telemetry import normalize_usage


def _env_timeout_seconds(name, default):
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if math.isfinite(value) and value > 0 else default


_HTTP_READ_IDLE_S = _env_timeout_seconds("AGENTBRIDGE_HTTP_READ_IDLE_S", 900)
_PROBE_TIMEOUT_S = 3
_CODEX_RECONNECT_GRACE_S = _env_timeout_seconds("AGENTBRIDGE_CODEX_RECONNECT_GRACE_S", 300)
_CODEX_THINKING_IDLE_S = _env_timeout_seconds("AGENTBRIDGE_CODEX_THINKING_IDLE_S", 3600)
_CODEX_TOOL_IDLE_S = _env_timeout_seconds("AGENTBRIDGE_CODEX_TOOL_IDLE_S", 3600)
_PROCESS_CLEANUP_S = 1
_TEMPORARY_HTTP_CODES = {429, 502, 503, 504}
_AGY_ARGV_LIMIT = 15_000
_TRUNCATION_MARKER = "[context truncated]"
_AGY_UNSUPPORTED_STDIN_RE = re.compile(
    r"(?:flag provided but not defined|unknown|unrecognized|unsupported)[^\r\n]*\binput-format\b",
    re.IGNORECASE,
)

# AGY print mode cannot ask a human to approve tool calls: terminal commands are
# auto-denied, and a turn that only attempted a denied command ends with an
# empty response.  Read-only ("plan") nodes therefore get an explicit text-only
# instruction, and one automatic retry with a stronger reminder.
AGY_TEXT_ONLY_NOTE = (
    "\n\n[运行约束] 当前为非交互打印模式：终端命令和需要审批的工具调用都会被自动拒绝。"
    "请不要调用工具或执行命令，直接基于以上信息输出结构清晰、精炼聚焦的文本答复（避免冗余铺陈以节约上下文）。"
)
AGY_TEXT_ONLY_RETRY_NOTE = (
    "\n\n[重要] 上一次尝试因请求执行命令被拒绝而没有产出任何文字。本次禁止调用任何工具或命令，"
    "请立即以纯文本给出完整答复；信息不足之处请明确写出你的假设。"
)


class AgyQuotaExceededError(ValueError):
    """AGY explicitly reported model quota exhaustion."""


class AgyTemporaryRateLimitError(ValueError):
    """AGY reported HTTP 429 without a model quota diagnosis."""


class AgyServiceUnavailableError(ValueError):
    """AGY reported an unavailable provider service."""


class AgyConversationUnavailableError(ValueError):
    """AGY explicitly rejected the saved conversation."""


class AgyNetworkError(ValueError):
    """AGY reported a temporary network failure."""


_QUOTA_ERROR_RE = re.compile(
    r"\b(?:insufficient[_ -]quota|quota[_ -](?:exhausted|exceeded|reached)|"
    r"exceeded (?:your |the |current )?quota|billing[_ -]hard[_ -]limit(?:[_ -]reached)?|"
    r"usage[_ -]limit[_ -]reached|out of credits|credit balance (?:is )?too low|"
    r"quota.{0,40}resets? in)\b",
    re.IGNORECASE,
)
_NETWORK_ERROR_RE = re.compile(
    r"\b(?:econnreset|econnrefused|econnaborted|etimedout|ehostunreach|enetunreach|"
    r"eai_again|enotfound|temporary failure in name resolution|"
    r"connection (?:reset|closed|refused|aborted|lost|timed out)|"
    r"failed to connect|network (?:error|unreachable|request failed)|"
    r"socket hang up|stream disconnected|transport error|error sending request|"
    r"falling back from websockets|workspace routing discovery failed)\b",
    re.IGNORECASE,
)
_CODEX_RECONNECT_RE = re.compile(r"^reconnecting(?:\.{1,3}|\s)\s*\d+\s*/\s*\d+\b", re.IGNORECASE)
_DETERMINISTIC_STATUS_RE = re.compile(
    r"\b(?:status(?: code)?|http)[ :=]+(?:400|401|403|404|422)\b|"
    r"\b(?:invalid[_ ]argument|permission[_ ]denied|unauthenticated|failed[_ ]precondition|"
    r"bad[_ ]request|invalid[_ ]request(?:[_ ]error)?|invalid[_ ]parameter|unknown[_ ]parameter|"
    r"unsupported[_ ]parameter|invalid[_ ]model|model[_ ]not[_ ]found|"
    r"context[_ ]length[_ ]exceeded|maximum context length|prompt(?: is)? too long|"
    r"too many tokens|exceeds? (?:the )?(?:context|token) (?:limit|window|budget)|"
    r"invalid api key|authentication failed|authorization failed)\b",
    re.IGNORECASE,
)
_DETERMINISTIC_STATUS_CODES = frozenset({
    "400", "401", "403", "404", "422",
    "INVALID_ARGUMENT", "PERMISSION_DENIED", "UNAUTHENTICATED",
    "FAILED_PRECONDITION", "BAD_REQUEST", "INVALID_REQUEST_ERROR",
    "CONTEXT_LENGTH_EXCEEDED", "MODEL_NOT_FOUND",
})
_TRANSIENT_STATUS_CODES = frozenset({
    "502", "503", "504", "BAD_GATEWAY", "SERVICE_UNAVAILABLE", "GATEWAY_TIMEOUT",
})
_VALID_SESSION_ID_RE = re.compile(r"^[^\s\x00-\x1f]{1,256}$")


_QUOTA_RESET_RE = re.compile(r"Resets in\s+([0-9a-zA-Z\s]+?)(?:\.|\"|$)", re.IGNORECASE)
_AGY_HTTP_ERROR_RE = re.compile(
    r"\b(?:http(?:error)?(?:/\d+(?:\.\d+)?)?(?: status)?(?: code)?|"
    r"status(?: code)?|(?:error )?code|error)[\s:=]+(429|503)\b",
    re.IGNORECASE,
)
_AGY_CONVERSATION_ERROR_RE = re.compile(
    r"\b(?:(?:invalid|stale|expired|unknown)[ _-]+(?:conversation|session)"
    r"(?:[ _-]+id)?(?=$|[\s.:;,!?)\]}'\"])"
    r"(?![ _-]+(?:token|cookie|key|credentials|parameter|argument|option|flag|"
    r"format|configuration|path|timeout|limit|value|duration|budget|mode|state|"
    r"type|header|setting|settings|file|dir|directory|url|uri)\b)"
    r"|no such (?:conversation|session)"
    r"|no (?:conversation|session) (?:was )?found"
    r"|(?:conversation|session)(?:[ _-]+id)?"
    r"(?: +(?:['\"][^'\"]+['\"]|[a-f0-9-]{6,}|(?:conv|session)[-_.][\w.-]+))?"
    r"[ _:-]+(?:(?:is|was|has been) +)?(?:not[ _-]+found|does not exist|doesn't exist|invalid|stale|expired))\b",
    re.IGNORECASE,
)
_AGY_ERROR_CODE_FIELDS = ("code", "status", "status_code", "statusCode", "http_status", "httpStatus", "reason", "type")
_AGY_RESULT_FIELDS = ("result", "response", "output", "data")


def _format_agy_quota_error(text):
    raw = str(text or "")
    low = raw.lower()
    if not (
        "resource_exhausted" in low
        or _QUOTA_ERROR_RE.search(raw)
    ):
        return None
    match = _QUOTA_RESET_RE.search(raw)
    reset_hint = f"（预计 {match.group(1).strip()} 后重置）" if match else ""
    return (
        f"AGY 模型配额已用尽{reset_hint}。"
        "可在会话详情中点击「从失败节点重试」并临时切换其他可用模型（如 neon / sol / astra）继续，已完成节点不会重复消耗 Token。"
    )


def _agy_error_signals(report):
    if isinstance(report, Mapping):
        for key in _AGY_ERROR_CODE_FIELDS:
            value = report.get(key)
            if type(value) in (int, str):
                yield str(value)
        for key in ("error", "message", "detail", "details"):
            yield from _agy_error_signals(report.get(key))
    elif isinstance(report, list):
        for item in report:
            yield from _agy_error_signals(item)
    elif isinstance(report, str):
        yield report


def _classify_agy_error(*reports, detail):
    signals = tuple(signal for report in reports for signal in _agy_error_signals(report))
    statuses = {signal.strip().upper() for signal in signals}
    statuses.update(code for signal in signals for code in _AGY_HTTP_ERROR_RE.findall(signal))
    if quota_message := _format_agy_quota_error("\n".join(signals)):
        return AgyQuotaExceededError(quota_message)
    if statuses.intersection({"404", "NOT_FOUND"}) and any(
        _AGY_CONVERSATION_ERROR_RE.search(signal) for signal in signals
    ):
        return AgyConversationUnavailableError(detail)
    if statuses & _DETERMINISTIC_STATUS_CODES or any(
        _DETERMINISTIC_STATUS_RE.search(signal) for signal in signals
    ):
        return None
    if statuses & {"503", "SERVICE_UNAVAILABLE", "UNAVAILABLE"} or any(
        re.search(r"\b503\s+service unavailable\b", signal, re.IGNORECASE) for signal in signals
    ):
        return AgyServiceUnavailableError(f"AGY service unavailable (HTTP 503): {detail}")
    if statuses & {"429", "TOO_MANY_REQUESTS", "RATE_LIMITED"} or any(
        re.search(r"\b429\s+too many requests\b", signal, re.IGNORECASE) for signal in signals
    ):
        return AgyTemporaryRateLimitError(f"AGY temporary rate limit (HTTP 429): {detail}")
    if any(_AGY_CONVERSATION_ERROR_RE.search(signal) for signal in signals):
        return AgyConversationUnavailableError(detail)
    if any(_NETWORK_ERROR_RE.search(signal) for signal in signals):
        return AgyNetworkError(detail)
    return None


def _agy_process_failure(stdout, stderr, detail):
    output = _as_text(stdout).strip()
    reports = []
    malformed_output = False
    for raw in (_as_text(stderr).strip(), output):
        if not raw:
            continue
        try:
            report = json.loads(raw)
        except json.JSONDecodeError:
            if raw.startswith(("{", "[")):
                malformed_output = True
            else:
                reports.append(raw)
        else:
            reports.append(str(report) if isinstance(report, int) else report)
            if isinstance(report, dict):
                reports.extend(report[key] for key in _AGY_RESULT_FIELDS if isinstance(report.get(key), dict))
    error = _classify_agy_error(*reports, detail=detail or "AGY exited with an error")
    if malformed_output and (error is None or isinstance(error, AgyConversationUnavailableError)):
        return ValueError("Invalid AGY JSON output")
    return error


class AgyDeniedActionsError(ValueError):
    """AGY denied the model's tool/command requests and no text was produced."""

    def __init__(self, denied_actions, usage=None):
        names = []
        for item in denied_actions:
            if isinstance(item, Mapping):
                label = item.get("display_name") or item.get("action")
            else:
                label = item
            if isinstance(label, str) and label and label not in names:
                names.append(label)
        self.denied_actions = names
        self.usage = usage if isinstance(usage, Mapping) else {}
        summary = "、".join(names) or "unknown"
        super().__init__(
            f"AGY denied the model's tool requests ({summary}) in non-interactive print mode, "
            "and the model produced no text response"
        )


def _merge_usage(first, second):
    merged = dict(first or {})
    for key, value in (second or {}).items():
        if type(value) is int and type(merged.get(key)) is int:
            merged[key] = merged[key] + value
        elif isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = _merge_usage(merged[key], value)
        elif key not in merged:
            merged[key] = value
    return merged


def _windows_command_length(argv):
    command_line = subprocess.list2cmdline(argv)
    return len(command_line.encode("utf-16-le", errors="surrogatepass")) // 2


def _agy_command_parts(
    executable, model_id, prompt, timeout_s, *, agy_project=None, extra_dirs=None,
    agy_mode="plan", enable_plugins_and_skills=False, effort=None, agy_agent=None,
    resume_conversation_id=None,
):
    args = [os.fspath(executable), "--model", model_id, "--mode", agy_mode]
    if resume_conversation_id:
        args.extend(("--resume", str(resume_conversation_id)))
    if agy_mode == "plan":
        # AGY implements `--mode plan` via slash-command expansion; passing
        # `--disable-slash-commands` disables plan mode altogether. Use
        # `--sandbox` for CLI-level terminal restrictions and neutralize any
        # leading slash in the prompt when plugins/skills are disabled.
        args.append("--sandbox")
        if not enable_plugins_and_skills and prompt.lstrip().startswith("/"):
            prompt = f"[input]\n{prompt}"
    elif not enable_plugins_and_skills:
        args.append("--disable-slash-commands")
    if agy_project:
        args.extend(("--project", os.fspath(agy_project)))
    for directory in extra_dirs or ():
        args.extend(("--add-dir", os.fspath(directory)))
    if effort:
        args.extend(("--effort", effort))
    if agy_agent:
        args.extend(("--agent", agy_agent))
    args.extend(("--print-timeout", f"{timeout_s}s"))
    return args, prompt


def _agy_print_command(args, prompt=None):
    if prompt is None:
        return [*args, "--input-format", "stream-json", "--output-format", "stream-json", "--print="]
    return [*args, "--output-format", "json", "--print", prompt]


def _agy_command_fits(args, prompt):
    return (
        len(prompt) < _AGY_ARGV_LIMIT
        and "\0" not in prompt
        and _windows_command_length(_agy_print_command(args, prompt)) < _AGY_ARGV_LIMIT
    )


def _agy_card_options(card, effort, resume_conversation_id):
    return {
        "agy_project": card.get("agy_project"),
        "extra_dirs": card.get("extra_dirs"),
        "agy_mode": card.get("agy_mode") or "plan",
        "enable_plugins_and_skills": card.get("enable_plugins_and_skills", False),
        "effort": effort,
        "agy_agent": card.get("agy_agent"),
        "resume_conversation_id": resume_conversation_id,
    }


def _agy_prompt_note(card):
    is_plan = (card.get("agy_mode") or "plan") == "plan"
    return AGY_TEXT_ONLY_NOTE if card.get("agy_text_only", is_plan) else ""


def agy_prompt_fits(card, prompt, *, effort, timeout_s, resume_conversation_id=None, max_chars=None, argv_only=False):
    """Check the prompt budget and available command space, including the text-only retry."""
    args, prompt = _agy_command_parts(
        card["executable"], card["model_id"], prompt, timeout_s,
        **_agy_card_options(card, effort, resume_conversation_id),
    )
    note = _agy_prompt_note(card)
    if note:
        note += AGY_TEXT_ONLY_RETRY_NOTE
    full_prompt = prompt + note
    return (max_chars is None or len(full_prompt) <= max_chars) and (
        _agy_command_fits(args, full_prompt)
        or (not argv_only and _windows_command_length(_agy_print_command(args)) < _AGY_ARGV_LIMIT)
    )


def build_agy_command(
    executable, model_id, prompt, timeout_s, *, agy_project=None, extra_dirs=None,
    agy_mode="plan", enable_plugins_and_skills=False, effort=None, agy_agent=None,
    prompt_note="", resume_conversation_id=None, truncate_prompt=True,
):
    """Bound the full Windows command line while keeping the final CLI note intact."""
    args, prompt = _agy_command_parts(
        executable, model_id, prompt, timeout_s, agy_project=agy_project,
        extra_dirs=extra_dirs, agy_mode=agy_mode, enable_plugins_and_skills=enable_plugins_and_skills,
        effort=effort, agy_agent=agy_agent, resume_conversation_id=resume_conversation_id,
    )
    note = prompt_note or ""
    full_prompt = prompt + note
    if _agy_command_fits(args, full_prompt):
        return _agy_print_command(args, full_prompt)
    if not truncate_prompt:
        raise ValueError("AGY prompt exceeds the escaped Windows command limit (strict prompt mode)")

    suffix = f"\n{_TRUNCATION_MARKER}{note}"
    if _windows_command_length(_agy_print_command(args, suffix)) >= _AGY_ARGV_LIMIT:
        raise ValueError("AGY executable and model arguments leave no room for the prompt")

    low, high = 0, min(max(0, len(prompt) - 1), _AGY_ARGV_LIMIT - 1)
    while low < high:
        middle = (low + high + 1) // 2
        bounded_prompt = prompt[:middle] + suffix
        if _agy_command_fits(args, bounded_prompt):
            low = middle
        else:
            high = middle - 1
    return _agy_print_command(args, prompt[:low] + suffix)


def build_codex_command(
    executable, model_id, effort, sandbox_mode="read-only", workdir=".", *,
    extra_dirs=None, codex_profile=None, codex_trust=False, extra_cli_config=None,
):
    """Supply the prompt through stdin and keep each chat call ephemeral."""
    args = [
        os.fspath(executable), "exec", "-m", model_id, "-c",
        f"model_reasoning_effort={effort}", "-s", sandbox_mode, "-C",
        os.fspath(workdir), "--ephemeral", "--skip-git-repo-check", "--json",
    ]
    for directory in extra_dirs or ():
        args.extend(("--add-dir", os.fspath(directory)))
    if codex_profile:
        args.extend(("-p", codex_profile))
    if codex_trust:
        args.append("--trust")
    for entry in extra_cli_config or ():
        args.extend(("-c", entry))
    return [*args, "-"]


def _as_text(value):
    if isinstance(value, bytes):
        return value.decode("utf-8-sig", errors="replace")
    return (value or "").lstrip("\ufeff")


def _error_text(error, fallback):
    if isinstance(error, Mapping):
        error = error.get("message") or error.get("detail")
    return error if isinstance(error, str) and error else fallback


def _first_field(objects, names, default=None):
    for obj in objects:
        for name in names:
            value = obj.get(name)
            if value is not None:
                return value
    return default


def _raise_agy_reported_error(payload):
    marked_error = (
        payload.get("error") or payload.get("success") is False
        or payload.get("is_error") is True
        or str(payload.get("status") or "").lower() in ("error", "failed", "failure")
    )
    if not marked_error:
        codes = {key: payload[key] for key in _AGY_ERROR_CODE_FIELDS if key in payload}
        if not _classify_agy_error(codes, detail=""):
            return
    detail = _error_text(payload.get("error"), _error_text(payload, "AGY reported an error"))
    err = _classify_agy_error(payload, detail=detail) or ValueError(detail)
    sid = _valid_session_id(_first_field((payload,), ("session_id", "sessionId", "conversation_id")))
    if sid and not getattr(err, "session_id", None):
        err.session_id = sid
    raise err


def parse_agy_stdout(stdout):
    """Read the JSON print result, preserving provider usage details."""
    raw = _as_text(stdout).strip()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        if not raw.startswith(("{", "[", '"')):
            if error := _classify_agy_error(raw, detail=raw):
                raise error from exc
        raise ValueError("Invalid AGY JSON output") from exc
    if not isinstance(payload, dict):
        if type(payload) in (int, str):
            if error := _classify_agy_error(str(payload), detail=raw):
                raise error
        raise ValueError("Invalid AGY JSON result")
    _raise_agy_reported_error(payload)

    body = payload
    for key in _AGY_RESULT_FIELDS:
        if isinstance(payload.get(key), dict):
            body = payload[key]
            _raise_agy_reported_error(body)
            break

    output_text = next(
        (
            obj[key]
            for obj in (body, payload)
            for key in ("output_text", "response", "output", "text", "result", "content", "message")
            if isinstance(obj.get(key), str) and obj[key].strip()
        ),
        None,
    )
    if output_text is None:
        denied = payload.get("denied_actions") or body.get("denied_actions")
        if isinstance(denied, list) and denied:
            raise AgyDeniedActionsError(
                denied,
                usage=_first_field((body, payload), ("usage", "token_usage", "tokenUsage", "stats"), {}),
            )
        raise ValueError("AGY JSON output did not contain non-empty response text")
    return {
        "output_text": output_text,
        "session_id": _first_field((body, payload), ("session_id", "sessionId", "conversation_id")),
        "usage": _first_field((body, payload), ("usage", "token_usage", "tokenUsage", "stats"), {}),
    }


def _agy_stream_result(stdout):
    """Return the terminal envelope for a single streamed turn."""
    result = None
    for line in _as_text(stdout).split("\n"):
        if not line.strip():
            continue
        event = _json_object(line)
        if not event:
            return None
        if event.get("event") == "result":
            if result is not None or not isinstance(event.get("result"), Mapping):
                return None
            result = line
    return result


def _extract_agy_usage(*streams):
    for stream in streams:
        try:
            payload = json.loads(_as_text(stream))
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, Mapping):
            continue
        result = next(
            (payload[key] for key in _AGY_RESULT_FIELDS if isinstance(payload.get(key), Mapping)),
            {},
        )
        error = payload.get("error")
        error = error if isinstance(error, Mapping) else {}
        usage = _first_field((result, payload, error), ("usage", "token_usage", "tokenUsage", "stats"), {})
        if isinstance(usage, Mapping) and usage:
            return usage
    return {}


def _valid_session_id(value):
    if isinstance(value, str):
        candidate = value.strip()
        if candidate and _VALID_SESSION_ID_RE.match(candidate):
            return candidate
    return None


def _extract_agy_session_id(*streams):
    for stream in streams:
        try:
            payload = json.loads(_as_text(stream))
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, Mapping):
            continue
        result = next(
            (payload[key] for key in _AGY_RESULT_FIELDS if isinstance(payload.get(key), Mapping)),
            {},
        )
        error = payload.get("error")
        error = error if isinstance(error, Mapping) else {}
        sid = _valid_session_id(_first_field((result, payload, error), ("session_id", "sessionId", "conversation_id")))
        if sid:
            return sid
    return None


def _codex_error_kind(report):
    signals = tuple(_agy_error_signals(report))
    statuses = {signal.strip().upper() for signal in signals}
    text = "\n".join(signals)
    if (
        _format_agy_quota_error(text)
        or _DETERMINISTIC_STATUS_RE.search(text)
        or bool(statuses & _DETERMINISTIC_STATUS_CODES)
    ):
        return "terminal"
    if any(_CODEX_RECONNECT_RE.search(line.strip()) for line in text.splitlines()):
        return "reconnect"
    if (
        bool(statuses & _TRANSIENT_STATUS_CODES)
        or _NETWORK_ERROR_RE.search(text)
        or re.search(r"\b(?:status(?: code)?|http|code|error)[ :=]+(?:502|503|504)\b", text, re.I)
    ):
        return "network"
    return None


class _CodexTransientError(ValueError):
    """Codex reported a transport failure."""


class _CodexStalledError(subprocess.TimeoutExpired):
    """A live Codex process stopped making progress."""

    def __init__(self, executable, timeout, reason, idle_s=None):
        super().__init__([executable], timeout)
        self.reason = reason
        self.idle_s = idle_s

    def __str__(self):
        if self.reason == "deadline":
            return super().__str__()
        detail = f"{self.reason} after {self.idle_s:g}s idle" if self.idle_s is not None else self.reason
        return f"Command {self.cmd!r} stalled ({detail}; node timeout {self.timeout:g}s)"


class _CodexUsage:
    def __init__(self):
        self.completed = {}
        self.current = {}

    def observe(self, event):
        if not isinstance(event, Mapping):
            return
        kind = event.get("type")
        usage = event.get("usage")
        if isinstance(usage, Mapping) and kind in {"turn.updated", "turn.completed", "turn.failed", "usage"}:
            self.current.update(usage)
        if kind in {"turn.completed", "turn.failed"}:
            self.completed = _merge_usage(self.completed, self.current)
            self.current = {}

    def total(self):
        return _merge_usage(self.completed, self.current)


def parse_codex_stdout(stdout):
    """Read Codex JSONL events and return the completed assistant response."""
    session_id = None
    usage = _CodexUsage()
    last_text = None
    final_text = None
    pending_error = None

    for line_number, line in enumerate(_as_text(stdout).split("\n"), 1):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid Codex JSON event on line {line_number}") from exc
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            raise ValueError(f"Invalid Codex event on line {line_number}")

        event_type = event["type"]
        usage.observe(event)
        if event_type in {"turn.failed", "error"}:
            report = event.get("error") or event
            detail = _error_text(report, "Codex reported an error")
            error_kind = _codex_error_kind(report)
            if error_kind == "terminal" or (event_type == "turn.failed" and error_kind not in ("reconnect", "network")):
                raise ValueError(detail)
            pending_error = _CodexTransientError(detail) if error_kind in ("reconnect", "network") else ValueError(detail)
            if event_type == "turn.failed":
                raise pending_error
        if event_type == "thread.started":
            session_id = event.get("thread_id") or event.get("session_id")
        if event_type == "turn.completed":
            pending_error = None
        if event_type == "item.completed":
            item = event.get("item")
            if not isinstance(item, dict) or not isinstance(item.get("type"), str):
                raise ValueError(f"Invalid Codex item on line {line_number}")
            if item["type"] == "error":
                detail = _error_text(item, "Codex reported an error")
                error_kind = _codex_error_kind(item)
                if error_kind == "terminal":
                    raise ValueError(detail)
                pending_error = _CodexTransientError(detail) if error_kind in ("reconnect", "network") else ValueError(detail)
            if item["type"] == "agent_message":
                if not isinstance(item.get("text"), str):
                    raise ValueError(f"Invalid Codex agent message on line {line_number}")
                last_text = item["text"]
                if item.get("phase") == "final":
                    final_text = last_text

    if pending_error is not None:
        raise pending_error
    output_text = final_text if final_text is not None else last_text
    if output_text is None:
        raise ValueError("Codex returned no completed agent message")
    return {"output_text": output_text, "session_id": session_id, "usage": usage.total()}


def _extract_partial_codex_usage(stdout):
    """Recover cumulative token usage from partial or complete Codex JSONL stdout."""
    usage = _CodexUsage()
    for line in _as_text(stdout).split("\n"):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        usage.observe(event)
    return usage.total()


_CODEX_TOOL_TYPES = {
    "command_execution", "file_change", "mcp_tool_call", "dynamic_tool_call",
    "collab_agent_tool_call", "web_search",
}
_CODEX_SIDE_EFFECT_TYPES = _CODEX_TOOL_TYPES - {"command_execution", "web_search"}


def _json_object(line):
    try:
        event = json.loads(line)
    except (TypeError, ValueError):
        return {}
    return event if isinstance(event, Mapping) else {}


def _codex_error_report(event):
    if event.get("type") in {"error", "turn.failed"}:
        return event.get("error") or event
    item = event.get("item")
    if isinstance(item, Mapping) and item.get("type") == "error":
        return item
    return None


def _codex_replay_is_safe(stdout):
    for line in _as_text(stdout).splitlines():
        item = _json_object(line).get("item")
        if isinstance(item, Mapping) and item.get("type") in _CODEX_SIDE_EFFECT_TYPES:
            return False
    return True


def _codex_replay_allowed(card, sandbox_mode):
    if sandbox_mode != "read-only":
        return False
    for entry in card.get("extra_cli_config") or ():
        key, _, value = entry.partition("=")
        key = re.sub(r"""[\s'"]""", "", key).lower()
        if key == "sandbox_mode" and value.strip().strip("'\"") != "read-only":
            return False
        if key.startswith(("sandbox_workspace_write", "permissions")) or "network_access" in key:
            return False
    return True


def _codex_terminal_stderr(stderr):
    for line in reversed(_as_text(stderr).splitlines()):
        report = _codex_error_report(_json_object(line)) or line
        if _codex_error_kind(report) == "terminal":
            return _error_text(report, line).strip()
    return None


def _codex_exit_failure(stdout, stderr):
    if _codex_terminal_stderr(stderr):
        return None
    progress_after_error = False
    for line in reversed(_as_text(stdout).splitlines()):
        event = _json_object(line)
        if event.get("type") == "turn.completed":
            progress_after_error = True
        report = _codex_error_report(event)
        if report is not None:
            if progress_after_error or _codex_error_kind(report) not in ("reconnect", "network"):
                return None
            return _CodexTransientError(_error_text(report, "Codex transport failed"))
    last_line = next((line for line in reversed(_as_text(stderr).splitlines()) if line.strip()), "")
    if not progress_after_error and _codex_error_kind(last_line) in ("reconnect", "network"):
        return _CodexTransientError(last_line)
    return None


def _process_group_options():
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {"start_new_session": True}


class _WindowsJobAccounting(ctypes.Structure):
    _fields_ = [
        ("total_user_time", ctypes.c_int64),
        ("total_kernel_time", ctypes.c_int64),
        ("period_user_time", ctypes.c_int64),
        ("period_kernel_time", ctypes.c_int64),
        ("total_page_faults", wintypes.DWORD),
        ("total_processes", wintypes.DWORD),
        ("active_processes", wintypes.DWORD),
        ("terminated_processes", wintypes.DWORD),
    ]


class _WindowsJobLimits(ctypes.Structure):
    # JOBOBJECT_EXTENDED_LIMIT_INFORMATION (winnt.h). Only LimitFlags is set.
    _fields_ = [
        ("cpu_limits", ctypes.c_int64 * 2),
        ("flags", wintypes.DWORD),
        ("working_set", ctypes.c_size_t * 2),
        ("active_limit", wintypes.DWORD),
        ("affinity", ctypes.c_size_t),
        ("priority", wintypes.DWORD),
        ("scheduling", wintypes.DWORD),
        ("io", ctypes.c_uint64 * 6),
        ("memory", ctypes.c_size_t * 4),
    ]


def _windows_job_api():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    for name, result, arguments in (
        ("CreateJobObjectW", wintypes.HANDLE, (ctypes.c_void_p, wintypes.LPCWSTR)),
        ("AssignProcessToJobObject", wintypes.BOOL, (wintypes.HANDLE, wintypes.HANDLE)),
        ("TerminateJobObject", wintypes.BOOL, (wintypes.HANDLE, wintypes.UINT)),
        ("SetInformationJobObject", wintypes.BOOL, (
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
        )),
        ("QueryInformationJobObject", wintypes.BOOL, (
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
        )),
        ("CloseHandle", wintypes.BOOL, (wintypes.HANDLE,)),
    ):
        function = getattr(kernel, name)
        function.restype = result
        function.argtypes = arguments
    return kernel


class _WindowsJob:
    def __init__(self, kernel, handle):
        self.kernel = kernel
        self.handle = handle

    @classmethod
    def attach(cls, proc):
        """Track the owned CLI and its descendants when Windows permits assignment."""
        process_handle = getattr(proc, "_handle", None)
        if process_handle is None:
            return None
        kernel = _windows_job_api()
        handle = kernel.CreateJobObjectW(None, None)
        if not handle:
            return None
        if task_control.active():
            # If the owning worker itself is lost, Windows closes its job handle.
            limits = _WindowsJobLimits(flags=0x2000)  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not kernel.SetInformationJobObject(handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                kernel.CloseHandle(handle)
                return None
        if not kernel.AssignProcessToJobObject(handle, int(process_handle)):
            kernel.CloseHandle(handle)
            return None
        return cls(kernel, handle)

    def terminate(self, deadline):
        if not self.kernel.TerminateJobObject(self.handle, 1):
            return False
        accounting = _WindowsJobAccounting()
        basic_accounting_information = 1
        while self.kernel.QueryInformationJobObject(
            self.handle, basic_accounting_information, ctypes.byref(accounting), ctypes.sizeof(accounting), None,
        ):
            if not accounting.active_processes:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.01, remaining))
        return False

    def close(self):
        # Managed job handles are private to this worker process.
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None


def _start_process(argv, *, model_cli=False, **options):
    # Only a failed Popen permits a second launch. A CLI that started may
    # already have written to the project or consumed a model request.
    try:
        proc = subprocess.Popen(argv, **options, **_process_group_options())
    except (FileNotFoundError, NotADirectoryError) as exc:
        if not model_cli:
            raise  # Other subprocesses (e.g. project verification) keep their own errors.
        if options.get("cwd") and not os.path.isdir(options["cwd"]):
            raise FileNotFoundError("CLI 工作目录不存在，请检查项目绑定或工作目录。") from exc
        if cli_path_mode("codex_cli", argv[0]) != "desktop" or argv[1:2] != ["exec"]:
            raise FileNotFoundError("无法启动 CLI 程序。请在模型库检查可执行文件，"
                                    "或清空路径后保存以自动查找。") from exc
        # The client may have updated between resolution and CreateProcess.
        replacement = resolve_cli_executable("codex_cli", argv[0], launching=True)
        if replacement == argv[0]:
            raise
        task_control.check(force=True)
        try:
            proc = subprocess.Popen([replacement, *argv[1:]], **options, **_process_group_options())
        except (FileNotFoundError, NotADirectoryError) as retry:
            raise FileNotFoundError("Codex 桌面端路径再次失效。请在更新完成后重新检测。") from retry
    if os.name == "nt":
        proc._workbench_job = _WindowsJob.attach(proc)
        if task_control.active() and proc._workbench_job is None:
            _kill_process_tree(proc, time.monotonic() + _PROCESS_CLEANUP_S)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream:
                    stream.close()
            raise RuntimeError("无法将任务子进程纳入工作台管理，已请求停止。")
    return proc


def _write_process_stdin(stream, input_text):
    if stream is None:
        return
    try:
        with stream:
            if input_text is not None:
                stream.reconfigure(newline="\n")
                stream.write(input_text)
    except (OSError, ValueError):
        pass


def _close_process_job(proc):
    job = getattr(proc, "_workbench_job", None)
    if job is not None:
        job.close()


def _cleanup_start(deadline):
    remaining = max(0, deadline - time.monotonic())
    return deadline - min(_PROCESS_CLEANUP_S, remaining / 10)


def _kill_process_tree(proc, deadline):
    """Request termination of the entire process tree within the cleanup budget."""
    if os.name == "nt":
        job = getattr(proc, "_workbench_job", None)
        if job is not None:
            if job.terminate(deadline):
                try:
                    proc.wait(timeout=max(0, deadline - time.monotonic()))
                except (OSError, subprocess.TimeoutExpired):
                    return False
                return True
            if time.monotonic() >= deadline:
                return False
        if proc.poll() is not None:
            return False
        tree_killed = False
        try:
            killer = subprocess.Popen(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                **_process_group_options(),
            )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            tree_killed = killer.wait(timeout=remaining) == 0
        except subprocess.TimeoutExpired:
            return False  # taskkill continues cleanup, so replay cannot start yet.
        except OSError:
            pass
        if not tree_killed and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            tree_killed = True
        except ProcessLookupError:
            tree_killed = True
        except OSError:
            tree_killed = False
    remaining = deadline - time.monotonic()
    if remaining > 0:
        try:
            proc.wait(timeout=remaining)
        except (OSError, subprocess.TimeoutExpired):
            pass
    return tree_killed and proc.poll() is not None


def _notify(callback, payload):
    if callback is not None:
        try:
            callback(payload)
        except Exception:
            pass


class _Invocation:
    def __init__(self, card, timeout_s, deadline, max_attempts, before_attempt, on_usage, on_recovery):
        self.provider = card["provider"]
        now = time.monotonic()
        local_deadline = now + timeout_s
        self.deadline = min(local_deadline, deadline) if deadline is not None else local_deadline
        self.timeout_s = max(0, min(timeout_s, self.deadline - now))
        self.executable = card.get("executable")
        cap = 3 if self.provider in ("openai_compat", "ollama") else 2
        self.max_attempts = min(cap, max_attempts) if max_attempts is not None else cap
        self.before_attempt = before_attempt
        self.on_usage = on_usage
        self.on_recovery = on_recovery
        self.attempt = 0
        self.completed_usage = {}
        self.completed_totals = {}
        self.attempt_usage = {}
        self.last_reported_usage = {}
        self.recovering = False
        self.failed_attempt = None
        self.guard = None
        self.tool_seen = False

    def emit(self, event, **details):
        _notify(self.on_recovery, {"event": event, "provider": self.provider, "attempt": self.attempt, **details})

    def remaining(self):
        return max(0, self.deadline - time.monotonic())

    def expired(self):
        if self.executable is not None:
            return subprocess.TimeoutExpired([os.fspath(self.executable)], self.timeout_s)
        return RuntimeError(f"{self.provider} timed out after {self.timeout_s:g} seconds")

    def require_time(self):
        remaining = self.remaining()
        if not remaining:
            raise self.expired()
        return remaining

    def start_attempt(self):
        task_control.check(force=True)
        if self.attempt:
            task_control.boundary()
        if self.guard:
            self.guard.check(force=True)
        self.require_time()
        if self.attempt >= self.max_attempts:
            raise RuntimeError(f"{self.provider} model attempt limit reached")
        if self.before_attempt is not None:
            self.before_attempt()
        self.require_time()
        if self.attempt_usage:
            self.completed_totals = _merge_usage(self.completed_totals, normalize_usage(self.attempt_usage))
            self.completed_usage = _merge_usage(self.completed_usage, self.attempt_usage)
        self.attempt += 1
        self.attempt_usage = {}
        self.emit("attempt_started")

    def usage(self):
        if not self.completed_totals and not self.attempt_usage:
            return {}
        usage = _merge_usage(self.completed_usage, self.attempt_usage)
        if self.completed_totals:
            totals = (
                _merge_usage(self.completed_totals, normalize_usage(self.attempt_usage))
                if self.attempt_usage else dict(self.completed_totals)
            )
            usage.update(totals)
        return usage

    def report_usage(self, usage):
        if isinstance(usage, Mapping) and usage:
            self.attempt_usage = {**self.attempt_usage, **usage}
            cumulative = self.usage()
            if cumulative != self.last_reported_usage:
                self.last_reported_usage = cumulative
                _notify(self.on_usage, dict(cumulative))

    def can_retry(self, reason):
        if self.attempt and self.failed_attempt != self.attempt:
            self.failed_attempt = self.attempt
            self.emit("attempt_failed", reason=reason)
        return self.attempt < self.max_attempts

    def defer(self, delay, reason):
        if delay >= self.require_time():
            raise self.expired()
        self.recovering = True
        self.emit("retry_scheduled", reason=reason, delay_s=delay)
        if delay:
            if self.guard:
                end = time.monotonic() + delay
                while time.monotonic() < end:
                    self.guard.check()
                    task_control.delay(max(0, min(ROUTE_CHECK_S, end-time.monotonic())))
            else:
                task_control.delay(delay)
        self.require_time()

    def finish(self, result):
        self.report_usage(result.get("usage"))
        self.require_time()
        result["usage"] = self.usage()
        if self.attempt > 1 or self.recovering:
            self.emit("recovered")
            result["recovery"] = {"attempts": self.attempt, "status": "recovered"}
        return result


class _NoProviderRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Send credentials only to the endpoint configured on the model card.
        return None


class _HttpAttemptError(RuntimeError):
    def __init__(self, message, reason, *, transient=False, status=None, retry_after=0, usage=None):
        super().__init__(message)
        self.reason = reason
        self.transient = transient
        self.status = status
        self.retry_after = retry_after
        self.usage = usage or {}


def _retry_after(value):
    if not value:
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        try:
            return max(0, parsedate_to_datetime(value).timestamp() - time.time())
        except (AttributeError, OverflowError, TypeError, ValueError):
            return 0


def _http_usage(body, is_openai):
    if not isinstance(body, Mapping):
        return {}
    if is_openai:
        return body.get("usage")
    return {
        field: body[field] for field in ("prompt_eval_count", "eval_count")
        if type(body.get(field)) is int
    }


class _HttpExchange:
    """Bound an entire HTTP exchange, including slowly arriving headers or body."""

    def __init__(self, guard=None):
        self.guard = guard
        self.cancelled = False
        self.sock = None
        self.lock = threading.Lock()

    def connected(self, sock):
        with self.lock:
            if self.cancelled:
                sock.close()
                raise TimeoutError("HTTP request deadline elapsed")
            self.sock = sock

    def cancel(self):
        with self.lock:
            self.cancelled = True
            if self.sock is not None:
                try:
                    self.sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def opener(self):
        exchange = self

        class Connected:
            def connect(self):
                super().connect()
                exchange.connected(self.sock)

        class Plain(Connected, HTTPConnection):
            pass

        class Secure(Connected, HTTPSConnection):
            pass

        class PlainHandler(HTTPHandler):
            def http_open(self, request):
                return self.do_open(Plain, request)

        class SecureHandler(HTTPSHandler):
            def https_open(self, request):
                return self.do_open(Secure, request, context=self._context)

        handlers = [ProxyHandler({})] if self.guard else []
        return build_opener(_NoProviderRedirects, *handlers, PlainHandler(), SecureHandler())

    def run(self, request, *, deadline, read_json):
        task_control.check(force=True)
        if self.guard:
            route = self.guard.launching() if read_json else self.guard.check(force=True)
            # Never consult NO_PROXY or inherit a bypass for a protected remote service.
            request = Request(request.full_url, data=request.data, headers=request.headers.copy(),
                              method=request.get_method())
            request.set_proxy(urlsplit(route.proxy_url).netloc, "http")
            task_control.check(force=True)
        completed = threading.Event()
        body = None
        failure = None

        def exchange():
            nonlocal body, failure
            try:
                timeout = min(_HTTP_READ_IDLE_S, deadline - time.monotonic())
                if timeout <= 0:
                    raise TimeoutError
                with self.opener().open(request, timeout=timeout) as response:
                    if read_json:
                        body = json.load(response)
            except HTTPError as exc:
                try:
                    # Error responses may carry a structured quota code, plaintext quota text, or partial usage.
                    try:
                        raw_body = _as_text(exc.read(65536)).strip()
                    except (HTTPException, OSError, ValueError):
                        raw_body = ""
                    if raw_body:
                        try:
                            body = json.loads(raw_body)
                        except ValueError:
                            body = raw_body
                    failure = exc
                finally:
                    exc.close()
            except Exception as exc:
                failure = exc
            finally:
                completed.set()

        worker = threading.Thread(target=exchange, daemon=True)
        worker.start()
        try:
            while True:
                remaining = max(0, deadline - time.monotonic())
                interval = min(task_control.POLL_S, remaining) if task_control.active() or self.guard else remaining
                if completed.wait(interval):
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError
                task_control.check(force=True)
                if self.guard:
                    self.guard.check()
        except BaseException:
            self.cancel()
            raise
        return body, failure


def _http_exchange(request, invocation, *, read_json, limit=None):
    deadline = invocation.deadline
    if limit is not None:
        deadline = min(deadline, time.monotonic() + limit)
    provider = invocation.provider
    try:
        body, failure = _HttpExchange(invocation.guard).run(request, deadline=deadline, read_json=read_json)
    except TimeoutError as exc:
        body, failure = None, exc
    if failure is None:
        return body
    if isinstance(failure, HTTPError):
        status = failure.code
        usage = _http_usage(body, provider == "openai_compat")
        reports = tuple(_agy_error_signals(body))
        quota = status in (402, 429, 503) and _format_agy_quota_error("\n".join(reports))
        raise _HttpAttemptError(
            f"{provider} returned HTTP {status}" + (" (quota exhausted)" if quota else ""),
            "quota" if quota else f"http_{status}",
            transient=status in _TEMPORARY_HTTP_CODES and not quota,
            status=status, retry_after=_retry_after(failure.headers.get("Retry-After")) if failure.headers else 0,
            usage=usage,
        )
    reason = failure.reason if isinstance(failure, URLError) else failure
    if isinstance(reason, TimeoutError):
        raise _HttpAttemptError(
            f"{provider} timed out after {invocation.timeout_s:g} seconds", "read_timeout", transient=True,
        )
    temporary = (
        isinstance(reason, (ConnectionError, IncompleteRead, RemoteDisconnected, ssl.SSLEOFError))
        or isinstance(reason, OSError) and reason.errno in {
            errno.ECONNRESET, errno.ECONNREFUSED, errno.ECONNABORTED, errno.EHOSTUNREACH,
            errno.ENETUNREACH, errno.EPIPE, socket.EAI_AGAIN, socket.EAI_NONAME,
        }
        or isinstance(failure, URLError) and not isinstance(reason, (ssl.SSLError, socket.gaierror, PermissionError))
        and not re.search(r"unknown url type|no host given|invalid url", str(reason), re.I)
    )
    if temporary:
        raise _HttpAttemptError(f"Could not connect to {provider}", "network", transient=True)
    raise _HttpAttemptError(f"{provider} request failed or returned invalid JSON", "invalid_response")


def _wait_for_http_provider(probe, invocation, failure):
    if invocation.guard and failure.reason in {"network", "read_timeout", "http_502", "http_503", "http_504"}:
        invocation.guard.disconnected()
    delay = 2 ** (invocation.attempt - 1)
    invocation.defer(max(delay, failure.retry_after), failure.reason)
    while True:
        invocation.emit("probe")
        try:
            _http_exchange(probe, invocation, read_json=False, limit=_PROBE_TIMEOUT_S)
            return
        except _HttpAttemptError as exc:
            if exc.status in (404, 405, 501) or (invocation.guard and exc.status in (401, 403)):
                # Some compatible proxies only implement the chat route.
                return
            if not exc.transient:
                raise
            delay = min(15, delay * 2)
            invocation.defer(max(delay, exc.retry_after), exc.reason)


def _wait_for_cli_provider(card, invocation, reason):
    if invocation.guard:
        if reason in {"network", "reconnect_stalled", "http_503"}:
            return invocation.guard.wait_until_ready()
        # A rate limit does not need an unpinned HEAD request to a card URL.
        if reason == "http_429":
            invocation.defer(2, reason)
            invocation.guard.check(force=True)
            return True
        return False
    # The CLI can obtain its endpoint from user state that the Workbench cannot
    # resolve. Probe only the card's explicit endpoint (with no credentials).
    # When a network outage occurs without a verifiable endpoint to confirm
    # recovery, stop instead of blindly re-submitting prompts.
    base_url = card.get("base_url")
    probe = None
    if base_url:
        try:
            probe = Request(_validate_base_url(base_url), method="HEAD")
        except (TypeError, ValueError):
            probe = None
    if probe is None:
        if reason in {"network", "reconnect_stalled"}:
            return False
        invocation.defer(2, reason)
        return True
    delay = 2
    invocation.defer(delay, reason)
    while True:
        invocation.emit("probe")
        try:
            _http_exchange(probe, invocation, read_json=False, limit=_PROBE_TIMEOUT_S)
            return True
        except _HttpAttemptError as exc:
            # An unauthenticated probe can legitimately get 401/403/404.
            if exc.status is not None and exc.status not in _TEMPORARY_HTTP_CODES:
                return True
            if not exc.transient:
                raise
            delay = min(15, delay * 2)
            invocation.defer(max(delay, exc.retry_after), exc.reason)


def _invoke_http(card, prompt, invocation):
    provider = card["provider"]
    is_openai = provider == "openai_compat"
    endpoint = "/chat/completions" if is_openai else "/api/chat"
    payload = {
        "model": card["model_id"],
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
    }
    options = {}
    for source, target in (
        ("temperature", "temperature"), ("max_tokens", "max_tokens" if is_openai else "num_predict"),
    ):
        if card.get(source) is not None:
            options[target] = card[source]
    if is_openai:
        payload.update(options)
    elif options:
        payload["options"] = options

    key_env = card.get("api_key_env")
    key = (os.environ.get(key_env) if key_env else None) or card.get("api_key")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    base = card["base_url"].rstrip("/")
    try:
        request = Request(
            base + endpoint,
            data=json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        probe = Request(base + ("/models" if is_openai else "/api/tags"),
                        headers={} if invocation.guard else headers, method="GET")
    except (TypeError, ValueError):
        raise RuntimeError(f"{provider} request failed or returned invalid JSON") from None
    while True:
        invocation.start_attempt()
        try:
            body = _http_exchange(request, invocation, read_json=True)
            invocation.report_usage(_http_usage(body, is_openai))
            break
        except _HttpAttemptError as exc:
            invocation.report_usage(exc.usage)
            has_attempt = invocation.can_retry(exc.reason)
            if not exc.transient or not has_attempt or not invocation.remaining():
                raise
            _wait_for_http_provider(probe, invocation, exc)

    try:
        if not isinstance(body, dict) or body.get("error"):
            raise ValueError
        if is_openai:
            content = body["choices"][0]["message"]["content"]
        else:
            content = body["message"]["content"]
        if not isinstance(content, str):
            raise ValueError
    except (KeyError, IndexError, TypeError, ValueError):
        raise RuntimeError(f"{provider} did not return a chat message") from None
    return {"output_text": content, "session_id": None}


class AdapterRegistry:
    """Invoke providers, with injectable CLI runners for offline use."""

    def __init__(self, process_runner=None, *, store=None):
        self._store = store
        self._process_runner = process_runner
        self._cli_process_lock = threading.RLock()
        self._active_cli_processes = set()
        self._cli_shutting_down = False

    def _start_cli_process(self, argv, *, guard=None, **options):
        with self._cli_process_lock:
            if self._cli_shutting_down:
                raise RuntimeError("Model CLI adapter is shutting down")
            if guard:
                options["env"] = guard.environment()
            task_control.check(force=True)
            proc = _start_process(argv, model_cli=True, **options)
            self._active_cli_processes.add(proc)
            return proc

    def _release_cli_process(self, proc):
        with self._cli_process_lock:
            self._active_cli_processes.discard(proc)
            _close_process_job(proc)

    def interrupt_active_processes(self):
        """Prevent CLI launches and stop the process trees owned by this adapter."""
        with self._cli_process_lock:
            if self._cli_shutting_down:
                return
            self._cli_shutting_down = True
            deadline = time.monotonic() + _PROCESS_CLEANUP_S
            # Keep the job handles open until cancellation has been requested.
            for proc in self._active_cli_processes:
                _kill_process_tree(proc, deadline)

    def _run_process(self, argv, *, input_text, timeout_s, workdir, node_id, deadline, guard=None):
        options = {
            "input": input_text,
            "timeout": timeout_s,
            "cwd": workdir,
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "shell": False,
        }
        if self._process_runner is None or self._process_runner is subprocess.run:
            guard_options = {"guard": guard} if guard else {}
            cleanup_start = _cleanup_start(deadline)
            proc = self._start_cli_process(
                argv, cwd=workdir, stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace", **guard_options,
            )
            try:
                if input_text is not None:
                    # On Windows communicate() writes stdin before enforcing its timeout.
                    stdin, proc.stdin = proc.stdin, None
                    threading.Thread(target=_write_process_stdin, args=(stdin, input_text), daemon=True).start()
                while True:
                    remaining = max(0, cleanup_start - time.monotonic())
                    try:
                        interval = task_control.POLL_S if task_control.active() else ROUTE_CHECK_S
                        watch = task_control.active() or guard is not None
                        stdout, stderr = proc.communicate(timeout=min(remaining, interval) if watch else remaining)
                        break
                    except subprocess.TimeoutExpired:
                        if not watch or time.monotonic() >= cleanup_start:
                            raise
                        task_control.check(force=True)
                        if guard:
                            guard.check()
                if proc.returncode:
                    _kill_process_tree(proc, min(deadline, time.monotonic() + _PROCESS_CLEANUP_S))
            except subprocess.TimeoutExpired as exc:
                if _kill_process_tree(proc, deadline):
                    remaining = deadline - time.monotonic()
                    if remaining > 0:
                        try:
                            exc.output, exc.stderr = proc.communicate(timeout=remaining)
                        except subprocess.TimeoutExpired:
                            pass
                raise
            except (RuntimeError, KeyboardInterrupt, SystemExit):
                _kill_process_tree(proc, time.monotonic() + _PROCESS_CLEANUP_S)
                raise
            finally:
                self._release_cli_process(proc)
            return proc.returncode, stdout, stderr

        # Test runners can declare just the process inputs they need, using seconds.
        runner = self._process_runner
        if guard:
            guard.launching()
        try:
            parameters = list(inspect.signature(runner).parameters.values())
        except (TypeError, ValueError):
            return runner(argv, **options)
        options["node_id"] = node_id
        commands = dict.fromkeys(("argv", "args", "command", "cmd"), argv)
        available = {
            **options,
            **commands,
            "input_text": input_text,
            "stdin_text": input_text,
            "stdin": input_text,
            "timeout_s": timeout_s,
            "workdir": workdir,
        }
        positional = []
        if parameters and parameters[0].kind in (
            inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD,
        ):
            positional.append(argv)
            parameters = parameters[1:]
        keywords = {}
        accepts_keywords = False
        for parameter in parameters:
            if parameter.kind == inspect.Parameter.VAR_KEYWORD:
                accepts_keywords = True
            elif parameter.kind == inspect.Parameter.VAR_POSITIONAL:
                if not positional and not any(p.name in commands for p in parameters):
                    positional.append(argv)
            elif parameter.name in available:
                if parameter.kind == inspect.Parameter.POSITIONAL_ONLY:
                    positional.append(available[parameter.name])
                else:
                    keywords[parameter.name] = available[parameter.name]
        if accepts_keywords:
            if not positional and not commands.keys() & keywords.keys():
                keywords["command"] = argv
            keywords = {**options, **keywords}
        return runner(*positional, **keywords)

    def _run_streaming_codex(self, argv, *, input_text, invocation, workdir):
        """Monitor Codex's own reconnects and provider/tool progress while it runs."""
        kwargs = {
            "cwd": workdir,
            "stdin": subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "shell": False,
        }
        if invocation.guard:
            kwargs["guard"] = invocation.guard
        cleanup_start = _cleanup_start(invocation.deadline)
        proc = self._start_cli_process(argv, **kwargs)
        try:
            return self._monitor_codex(proc, argv[0], input_text, invocation, cleanup_start)
        except _CodexStalledError:
            raise  # Already cleaned up by the monitor.
        except (RuntimeError, subprocess.TimeoutExpired, KeyboardInterrupt, SystemExit):
            _kill_process_tree(proc, time.monotonic() + _PROCESS_CLEANUP_S)
            raise
        finally:
            if invocation.guard:
                invocation.guard.cancel_probe()
            self._release_cli_process(proc)

    def _monitor_codex(self, proc, executable, input_text, invocation, cleanup_start):
        lines = Queue()
        streams = {"stdout": [], "stderr": []}
        cumulative_usage = _CodexUsage()
        active_tools = set()
        open_streams = {"stdout", "stderr"}
        last_progress = time.monotonic()
        reconnect_since = None
        guard = invocation.guard
        result_seen = False
        terminal_error = False
        exit_time = None

        def _read_stream(name):
            stream = getattr(proc, name)
            try:
                if stream is not None:
                    with stream:
                        for line in stream:
                            lines.put((name, line))
            except (OSError, ValueError):
                pass
            finally:
                lines.put((name, None))

        def accept_line(name, line):
            nonlocal last_progress, reconnect_since, result_seen, terminal_error
            if line is None:
                open_streams.discard(name)
                return
            streams[name].append(line)
            event = _json_object(line) if name == "stdout" else {}
            event_type = event.get("type")
            report = _codex_error_report(event)
            reason = _codex_error_kind(report) if report is not None else None
            if name == "stderr":
                report = _codex_error_report(_json_object(line)) or line
                reason = _codex_error_kind(report)
            if reason == "terminal" or (name == "stdout" and report is not None and reason is None):
                terminal_error = True
                reconnect_since = None
            if reason in ("reconnect", "network") and not result_seen and not terminal_error:
                if guard:
                    # The guard owns the outage clock, including subsequent outages
                    # after a successful probe but before the next model token.
                    guard.disconnected()
                elif reconnect_since is None:
                    reconnect_since = time.monotonic()
                    invocation.recovering = True
                    invocation.emit("reconnect_wait", reason=reason)
            if event_type in {"thread.started", "turn.started", "item.started", "item.updated", "item.completed", "turn.completed"} and report is None:
                last_progress = time.monotonic()
                reconnect_since = None
                # Local lifecycle and tool events are not proof of upstream recovery.
                item = event.get("item")
                if guard and (event_type == "turn.completed" or (
                    isinstance(item, Mapping) and item.get("type") in {"agent_message", "reasoning"}
                    and item.get("text")
                )):
                    guard.progressed()
                if event_type == "turn.completed":
                    result_seen = True
                if event_type == "turn.started":
                    result_seen = False
                if isinstance(item, Mapping) and item.get("type") in _CODEX_TOOL_TYPES:
                    invocation.tool_seen = True
                    item_id = str(item.get("id") or item.get("type"))
                    if event_type == "item.completed":
                        active_tools.discard(item_id)
                    else:
                        active_tools.add(item_id)
            prev_norm = normalize_usage(cumulative_usage.total())
            cumulative_usage.observe(event)
            current_total = cumulative_usage.total()
            next_norm = normalize_usage(current_total)
            usage_progressed = (
                next_norm["output_tokens"] > prev_norm["output_tokens"]
                or next_norm["reasoning_tokens"] > prev_norm["reasoning_tokens"]
                or (prev_norm["total_tokens"] > 0 and next_norm["total_tokens"] > prev_norm["total_tokens"])
            )
            if report is None and usage_progressed:
                last_progress = time.monotonic()
                reconnect_since = None
                if guard:
                    guard.progressed()
            invocation.report_usage(current_total)

        threading.Thread(target=_write_process_stdin, args=(proc.stdin, input_text), daemon=True).start()
        for name in open_streams:
            threading.Thread(target=_read_stream, args=(name,), daemon=True).start()

        while True:
            task_control.check()
            if guard and time.monotonic() < cleanup_start:
                guard.check()
            now = time.monotonic()
            if proc.poll() is not None:
                if not open_streams:
                    tree_cleaned = True
                    if proc.returncode:
                        cleanup_deadline = min(invocation.deadline, now + _PROCESS_CLEANUP_S)
                        tree_cleaned = _kill_process_tree(proc, cleanup_deadline)
                    return proc.returncode, "".join(streams["stdout"]), "".join(streams["stderr"]), tree_cleaned
                if exit_time is None:
                    exit_time = now
            remaining = max(0, cleanup_start - now)
            idle_limit = _CODEX_TOOL_IDLE_S if active_tools else _CODEX_THINKING_IDLE_S
            reason = None
            if not remaining:
                reason = "deadline"
            elif exit_time is not None and now - exit_time >= _PROCESS_CLEANUP_S:
                reason = "process_pipes_stalled"
            elif not guard and reconnect_since is not None and now - reconnect_since >= _CODEX_RECONNECT_GRACE_S:
                reason = "reconnect_stalled"
            elif not terminal_error and not result_seen and now - last_progress >= idle_limit:
                reason = "tool_stalled" if active_tools else "thinking_stalled"
            if reason:
                cleanup_deadline = min(invocation.deadline, now + _PROCESS_CLEANUP_S)
                tree_killed = _kill_process_tree(proc, cleanup_deadline)
                while open_streams:
                    remaining = max(0, cleanup_deadline - time.monotonic())
                    try:
                        accept_line(*lines.get(timeout=remaining))
                    except Empty:
                        break
                    if not remaining:
                        break
                stall_s = None
                if reason == "reconnect_stalled":
                    stall_s = _CODEX_RECONNECT_GRACE_S
                elif reason in ("tool_stalled", "thinking_stalled"):
                    stall_s = idle_limit
                elif reason == "process_pipes_stalled":
                    stall_s = _PROCESS_CLEANUP_S
                exc = _CodexStalledError(executable, invocation.timeout_s, reason, idle_s=stall_s)
                exc.usage = cumulative_usage.total()
                exc.safe_restart = tree_killed and not open_streams and not terminal_error and _codex_replay_is_safe(
                    "".join(streams["stdout"]),
                )
                raise exc
            if guard and exit_time is None:
                guard.poll_live_recovery()
            try:
                accept_line(*lines.get(timeout=min(0.1, remaining)))
            except Empty:
                pass

    def invoke(
        self, card, prompt, *, effort, timeout_s, sandbox_mode, workdir=None,
        node_id=None, on_usage=None, resume_conversation_id=None, deadline=None, on_recovery=None,
        max_attempts=None, before_attempt=None, truncate_prompt=True,
    ):
        """Keep truncate_prompt compatible with callers and always send the complete prompt."""
        if card.get("provider") in ("codex_cli", "agy_cli"):
            executable = resolve_cli_executable(card["provider"], card.get("executable"), launching=True)
            card = {**card, "executable": executable}
        invocation = _Invocation(card, timeout_s, deadline, max_attempts, before_attempt, on_usage, on_recovery)
        workdir = workdir if workdir is not None else card.get("workdir")
        if workdir and os.fspath(workdir) != ".":
            workdir = os.path.abspath(workdir)
        try:
            invocation.guard = guard_for(self._store, invocation, card)
            if invocation.provider in ("openai_compat", "ollama"):
                result = _invoke_http(card, prompt, invocation)
            elif invocation.provider == "agy_cli":
                result = self._invoke_agy(
                    card, prompt, effort, sandbox_mode, workdir, node_id, resume_conversation_id, invocation,
                )
            elif invocation.provider == "codex_cli":
                result = self._invoke_codex(card, prompt, effort, sandbox_mode, workdir, node_id, invocation)
            else:
                raise ValueError(f"Unsupported model provider: {invocation.provider}")
            if invocation.guard:
                invocation.guard.check(force=True)
            return invocation.finish(result)
        except Exception as exc:
            exc.usage = invocation.usage()
            exc.recovery = {"attempts": invocation.attempt, "status": "failed"}
            reason = getattr(exc, "reason", None)
            if isinstance(exc, NetworkRecoveryTimeout):
                reason = "network_timeout"
            elif not isinstance(exc, (_HttpAttemptError, _CodexStalledError)):
                reason = "deadline" if isinstance(exc, subprocess.TimeoutExpired) or not invocation.remaining() else "provider_error"
            invocation.can_retry(reason)
            invocation.emit("exhausted")
            raise
        finally:
            if invocation.guard:
                invocation.guard.close()

    def _invoke_agy(self, card, prompt, effort, sandbox_mode, workdir, node_id, conversation_id, invocation):
        note = _agy_prompt_note(card)
        can_replay = (card.get("agy_mode") or "plan") == "plan" and sandbox_mode == "read-only"
        if not can_replay:
            conversation_id = None
        can_replay = can_replay and not card.get("enable_plugins_and_skills", False)
        denied_actions = None
        while True:
            remaining = invocation.require_time()
            # AGY takes whole seconds. The subprocess enforces the precise remaining bound.
            args, prepared_prompt = _agy_command_parts(
                card["executable"], card["model_id"], prompt, max(1, int(remaining)),
                **_agy_card_options(card, effort, conversation_id),
            )
            full_prompt = prepared_prompt + note
            input_text = None
            if _agy_command_fits(args, full_prompt):
                argv = _agy_print_command(args, full_prompt)
            else:
                argv = _agy_print_command(args)
                if _windows_command_length(argv) >= _AGY_ARGV_LIMIT:
                    raise ValueError("AGY CLI options exceed the escaped Windows command limit for stdin transport")
                input_text = json.dumps({"event": "user", "message": {"content": full_prompt}}, ensure_ascii=False) + "\n"
                try:
                    input_text.encode("utf-8")
                except UnicodeEncodeError as exc:
                    raise ValueError("AGY stdin prompt must be valid UTF-8") from exc
            invocation.start_attempt()
            try:
                stdout, _ = self._execute(argv, input_text, workdir, node_id, invocation)
                invocation.report_usage(_extract_agy_usage(stdout))
                result = parse_agy_stdout(stdout)
            except (AgyDeniedActionsError, AgyConversationUnavailableError, AgyTemporaryRateLimitError,
                    AgyServiceUnavailableError, AgyNetworkError, ConnectionError, AgyQuotaExceededError) as exc:
                reasons = {
                    AgyDeniedActionsError: "denied_actions",
                    AgyConversationUnavailableError: "conversation_unavailable",
                    AgyTemporaryRateLimitError: "http_429",
                    AgyServiceUnavailableError: "http_503",
                    AgyQuotaExceededError: "quota",
                }
                reason = reasons.get(type(exc), "network")
                invocation.report_usage(getattr(exc, "usage", None))
                has_attempt = invocation.can_retry(reason)
                if not can_replay or not has_attempt or isinstance(exc, AgyQuotaExceededError):
                    raise
                if isinstance(exc, AgyDeniedActionsError):
                    if not note:
                        raise
                    denied_actions = exc.denied_actions
                    note += AGY_TEXT_ONLY_RETRY_NOTE
                    invocation.defer(0, reason)
                elif isinstance(exc, AgyConversationUnavailableError):
                    if not conversation_id:
                        raise
                    conversation_id = None
                    invocation.defer(0, reason)
                else:
                    returned_sid = _valid_session_id(getattr(exc, "session_id", None))
                    if returned_sid and can_replay:
                        conversation_id = returned_sid
                    if not _wait_for_cli_provider(card, invocation, reason):
                        raise
                continue
            if denied_actions is not None:
                result["retried_after_denied_actions"] = denied_actions
            return result

    def _invoke_codex(self, card, prompt, effort, sandbox_mode, workdir, node_id, invocation):
        can_replay = _codex_replay_allowed(card, sandbox_mode)
        argv = build_codex_command(
            card["executable"], card["model_id"], effort, sandbox_mode, workdir or ".",
            extra_dirs=card.get("extra_dirs"), codex_profile=card.get("codex_profile"),
            codex_trust=card.get("codex_trust", False), extra_cli_config=card.get("extra_cli_config"),
        )
        while True:
            invocation.start_attempt()
            stdout = stderr = ""
            try:
                stdout, stderr = self._execute(argv, prompt, workdir, node_id, invocation)
                invocation.report_usage(_extract_partial_codex_usage(stdout))
                return parse_codex_stdout(stdout)
            except (_CodexTransientError, _CodexStalledError) as exc:
                if terminal_error := _codex_terminal_stderr(stderr):
                    raise ValueError(terminal_error) from exc
                reason = getattr(exc, "reason", "network")
                has_attempt = invocation.can_retry(reason)
                if (
                    not has_attempt or not can_replay or reason == "deadline"
                    or (invocation.guard and invocation.tool_seen)
                    or not getattr(exc, "safe_restart", _codex_replay_is_safe(stdout))
                ):
                    raise
                if reason in {"network", "reconnect_stalled"}:
                    if not _wait_for_cli_provider(card, invocation, reason):
                        raise
                else:
                    invocation.defer(0, reason)

    def _execute(self, argv, input_text, workdir, node_id, invocation):
        provider = invocation.provider
        agy_stream_input = provider == "agy_cli" and input_text is not None
        try:
            if (
                provider == "codex_cli"
                and (self._process_runner is None or self._process_runner is subprocess.run)
            ):
                result = self._run_streaming_codex(
                    argv, input_text=input_text, invocation=invocation, workdir=workdir or None,
                )
            else:
                result = self._run_process(
                    argv, input_text=input_text, timeout_s=invocation.require_time(), workdir=workdir or None,
                    node_id=node_id, deadline=invocation.deadline, guard=invocation.guard,
                )
        except _CodexStalledError:
            raise
        except subprocess.TimeoutExpired as exc:
            wrapped = subprocess.TimeoutExpired([argv[0]], invocation.timeout_s)
            partial = getattr(exc, "usage", None)
            if not isinstance(partial, Mapping) or not partial:
                stdout = getattr(exc, "stdout", None) or getattr(exc, "output", None)
                if provider == "codex_cli":
                    partial = _extract_partial_codex_usage(stdout)
                elif provider == "agy_cli":
                    if agy_stream_input:
                        stdout = _agy_stream_result(stdout)
                    partial = _extract_agy_usage(stdout, getattr(exc, "stderr", None))
            invocation.report_usage(partial)
            raise wrapped from exc

        tree_cleaned = True
        if isinstance(result, tuple):
            if len(result) == 4:
                returncode, stdout, stderr, tree_cleaned = result
            elif len(result) == 3:
                returncode, stdout, stderr = result
            else:
                raise ValueError("Process runner tuple must contain returncode, stdout, and stderr")
        elif isinstance(result, Mapping):
            returncode = result.get("returncode", 0)
            stdout = result.get("stdout")
            stderr = result.get("stderr")
        else:
            returncode = result.returncode
            stdout = result.stdout
            stderr = result.stderr
        if invocation.guard and provider == "codex_cli":
            for line in _as_text(stdout).splitlines():
                item = _json_object(line).get("item")
                if isinstance(item, Mapping) and item.get("type") in _CODEX_TOOL_TYPES:
                    invocation.tool_seen = True
                    break
        if agy_stream_input:
            if returncode and _AGY_UNSUPPORTED_STDIN_RE.search(_as_text(stderr)):
                raise ValueError("AGY CLI does not support stdin stream-json transport for oversized prompts")
            stdout = _agy_stream_result(stdout)
            if not returncode and stdout is None:
                raise ValueError("AGY stdin stream-json did not return a single valid terminal result")
        if returncode:
            detail = _as_text(stderr).strip() or _as_text(stdout).strip()
            if provider == "agy_cli":
                invocation.report_usage(_extract_agy_usage(stdout, stderr))
                if error := _agy_process_failure(stdout, stderr, detail):
                    sid = _extract_agy_session_id(stdout, stderr)
                    if sid and not getattr(error, "session_id", None):
                        error.session_id = sid
                    raise error
            if provider == "codex_cli":
                invocation.report_usage(_extract_partial_codex_usage(stdout))
                if error := _codex_exit_failure(stdout, stderr):
                    error.safe_restart = tree_cleaned and _codex_replay_is_safe(stdout)
                    raise error
            detail = f": {detail}" if detail else ""
            raise RuntimeError(f"{provider} exited with code {returncode}{detail}")
        return stdout, stderr

    def test_connection(self, card):
        started = time.monotonic()
        try:
            result = self.invoke(
                card,
                "Reply with the single word OK.",
                effort=card.get("effort", card.get("default_effort", "high")),
                timeout_s=card.get("timeout_s", card.get("default_timeout_s", 300)),
                sandbox_mode=card.get("sandbox_mode", card.get("default_sandbox_mode", "read-only")),
            )
            ok = True
            message = result["output_text"].strip() or "Connection successful"
            error = None
        except (KeyError, OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError) as exc:
            ok = False
            message = "Connection failed"
            error = str(exc)

        return {
            "ok": ok,
            "provider": card.get("provider"),
            "model_id": card.get("model_id"),
            "latency_ms": round((time.monotonic() - started) * 1_000),
            "message": message,
            "error": error,
        }
