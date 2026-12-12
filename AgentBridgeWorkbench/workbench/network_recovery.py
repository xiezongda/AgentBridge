"""Fail closed on a changed local route during one Workbench execution segment."""

from contextlib import contextmanager
from contextvars import ContextVar
from http.client import HTTPException, HTTPSConnection
import json
import os
import ssl
import threading
import time
from urllib.parse import urlsplit

from . import proxy_route, task_control


DEFAULT_WAIT_S = 120
SETTING = "cli_network_recovery"
ROUTE_CHECK_S = 1.0
LOCAL_TIMEOUT_S = 3.0
PROBE_TIMEOUT_S = 5.0
# Reachability only. No URLs, cookies, model keys or prompt content are sent.
SERVICE_HOSTS = {"codex_cli": "chatgpt.com", "agy_cli": "cloudcode-pa.googleapis.com"}


def _validate(data):
    if not isinstance(data, dict) or set(data) != {"enabled", "wait_s"} or type(data["enabled"]) is not bool:
        raise ValueError("请指定代理保护开关与重连等待秒数。")
    if type(data["wait_s"]) is not int or not 0 <= data["wait_s"] <= 2147483647:
        raise ValueError("重连等待时间必须是 0 到 2147483647 之间的整数秒。")
    return data


def load_settings(store):
    if store is not None:
        with store._lock:
            row = store._conn.execute("SELECT value FROM tool_settings WHERE key=?", (SETTING,)).fetchone()
        if row is not None:
            return _validate(json.loads(row[0]))
    return {"enabled": False, "wait_s": DEFAULT_WAIT_S}


def save_settings(store, data):
    data = _validate(data)
    with store._lock, store._conn:
        store._conn.execute(
            "INSERT INTO tool_settings (key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (SETTING, json.dumps(data)),
        )


def describe_settings(store):
    data = load_settings(store)
    try:
        route = proxy_route.snapshot(timeout_s=LOCAL_TIMEOUT_S)
    except proxy_route.RouteUnavailable as exc:
        status = dict(available=False, automatic=False, message=str(exc))
    else:
        status = dict(available=True, automatic=route.automatic,
                      message="代理已开启，当前节点可核对。" if not route.automatic else
                              "正在自动选路，检测到节点变化会停止本次调用。")
    return {**data, "route": status}


def probe(route, provider, timeout):
    """TLS handshake over the original loopback proxy, with no direct fallback."""
    proxy = urlsplit(route.proxy_url)
    if proxy.scheme != "http" or proxy.hostname != "127.0.0.1" or not proxy.port:
        raise RuntimeError("无法确认原本机代理地址，已停止自动重连。")
    connection = HTTPSConnection(proxy.hostname, proxy.port, timeout=timeout, context=ssl.create_default_context())
    try:
        connection.set_tunnel(SERVICE_HOSTS[provider], 443)
        connection.connect()
        return True
    except (OSError, HTTPException):
        return False
    finally:
        connection.close()


class _Segment:
    def __init__(self):
        self.lock = threading.Lock()
        self.config = None
        self.route = None
        self.stopped = None


_segment = ContextVar("workbench_cli_route", default=None)


@contextmanager
def route_scope():
    # An explicitly resumed checkpoint starts a fresh segment. Parallel nodes
    # within the same submitted operation must all use the first observed route.
    token = _segment.set(_Segment())
    try:
        yield
    finally:
        _segment.reset(token)


def guard_for(store, invocation, card=None):
    if store is None:
        return None
    if invocation.provider in {"openai_compat", "ollama"}:
        host = urlsplit((card or {}).get("base_url", "")).hostname
        if host in {"127.0.0.1", "localhost", "::1"}:
            return None
    elif invocation.provider not in SERVICE_HOSTS:
        return None
    segment = _segment.get() or _Segment()
    with segment.lock:
        if segment.config is None:
            segment.config = load_settings(store)
        if not segment.config["enabled"]:
            return None
    return RouteGuard(segment, invocation)


class RouteGuard:
    def __init__(self, segment, invocation):
        self.segment = segment
        self.invocation = invocation
        self.wait_s = segment.config["wait_s"]
        self.next_check = 0
        self.gap_start = None

    def _remaining(self):
        task_control.check()
        remaining = self.invocation.require_time()
        if self.gap_start is not None:
            left = self.gap_start + self.wait_s - time.monotonic()
            if left <= 0:
                reason = (f"网络中断达到重连等待上限 {self.wait_s} 秒" if self.wait_s else "已设置网络中断不等待")
                raise RuntimeError(reason + "，已停止自动恢复。请核对代理和执行记录后再手动重试。")
            return min(left, remaining)
        return remaining

    def check(self, *, force=False):
        remaining = self._remaining()
        segment = self.segment
        if segment.stopped:
            raise RuntimeError(segment.stopped)
        if not force and time.monotonic() < self.next_check:
            return segment.route
        try:
            current = proxy_route.snapshot(timeout_s=min(LOCAL_TIMEOUT_S, remaining))
        except proxy_route.RouteUnavailable as exc:
            segment.stopped = f"{exc} 无法核对原代理节点，已停止自动恢复。"
            raise RuntimeError(segment.stopped) from None
        with segment.lock:
            if segment.stopped:
                raise RuntimeError(segment.stopped)
            if segment.route is None:
                segment.route = current
            elif segment.route != current:
                segment.stopped = "本机代理、路由模式或节点已改变，已停止本次调用。请确认后再手动重试。"
                raise RuntimeError(segment.stopped)
        self.next_check = time.monotonic() + ROUTE_CHECK_S
        self._remaining()
        return current

    def environment(self):
        # Changes apply to this CLI process tree only. Native apps and system
        # settings remain untouched. This is not a firewall for noncompliant tools.
        env = {k: v for k, v in os.environ.items()
               if k.lower() not in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}}
        proxy = self.launching().proxy_url
        for name, value in (("http_proxy", proxy), ("https_proxy", proxy), ("all_proxy", proxy),
                            ("no_proxy", "127.0.0.1,localhost,::1")):
            env[name.upper()] = value
            if os.name != "nt":
                env[name] = value
        return env

    def disconnected(self):
        if self.gap_start is None:
            self.gap_start = time.monotonic()
            self.invocation.recovering = True
            task_control.network_wait(True)
            self.invocation.emit("reconnect_wait", reason="network", wait_s=self.wait_s)
            self.check(force=True)

    def launching(self):
        # Called under the launch lock after callbacks and budget accounting.
        if self.gap_start is not None:
            task_control.network_wait(False)
        current = self.check(force=True)
        self.gap_start = None
        return current

    def progressed(self):
        if self.gap_start is not None:
            task_control.network_wait(False)
            self.check(force=True)
            self.gap_start = None

    def wait_until_ready(self):
        """Share a single grace clock with any preceding in-process reconnect."""
        self.disconnected()
        while True:
            current = self.check(force=True)
            self.invocation.emit("probe", reason="network")
            if probe(current, self.invocation.provider, min(PROBE_TIMEOUT_S, self._remaining())):
                self.check(force=True)
                # Keep the deadline through the next launch, not just the probe.
                self.invocation.emit("retry_scheduled", reason="network", delay_s=0)
                return True
            task_control.delay(min(ROUTE_CHECK_S, self._remaining()))
