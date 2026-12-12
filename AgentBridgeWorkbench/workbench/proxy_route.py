"""Read the selected local Clash Verge Rev route. Never send a network probe.

The returned identity belongs to the selected node, not to a public IP. No
credentials, subscription or proxy host details are needed for this check.
"""

from dataclasses import dataclass, field
from http.client import HTTPException, HTTPResponse
import io
import json
import math
import os
from pathlib import Path
import re
import time


class RouteUnavailable(RuntimeError):
    """Do not send or retry a model request when the local route is unknown."""


@dataclass(frozen=True, repr=False)
class Route:
    proxy_url: str
    mode: str
    node_id: str
    automatic: bool
    # The last local health observation is not a change of node.
    alive: bool = field(default=True, compare=False)


_SETTINGS = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
_PIPE = re.compile(r"\\\\\.\\pipe\\verge-mihomo-sidecar-release-[0-9a-f]{64}")
_LOCAL = re.compile(r"(?:http://)?(?:127\.0\.0\.1|localhost):([0-9]{1,5})", re.I)
_GROUPS = {"Selector", "URLTest", "Fallback"}
# Reject unknown strategies (e.g. a new load balancer) instead of treating them as one fixed node.
_NODE_TYPES = {
    "Socks5", "Http", "Shadowsocks", "ShadowsocksR", "Snell", "Vmess", "Vless", "Trojan",
    "Hysteria", "Hysteria2", "Tuic", "WireGuard", "Ssh", "AnyTLS", "Mieru", "TrustTunnel",
}


def _local_proxy(enabled, server, pac):
    if enabled != 1:
        raise RouteUnavailable("系统代理已关闭，请检查代理设置。")
    match = _LOCAL.fullmatch(server.strip()) if isinstance(server, str) else None
    if pac or not match or not 1 <= int(match[1]) <= 65535:
        raise RouteUnavailable("无法确认系统正在使用单一的本机代理端口。")
    return int(match[1])


def _system_port():
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _SETTINGS) as settings:
        def read(name):
            try:
                return winreg.QueryValueEx(settings, name)[0]
            except FileNotFoundError:
                return None
        return _local_proxy(read("ProxyEnable"), read("ProxyServer"), read("AutoConfigURL"))


def _controller_pipe():
    folder = Path(os.environ["APPDATA"]) / "io.github.clash-verge-rev.clash-verge-rev"
    with (folder / "clash-verge.yaml").open(encoding="utf-8-sig") as stream:
        for line in stream:
            if line.startswith("external-controller-pipe:"):
                name = line.partition(":")[2].strip()
                if _PIPE.fullmatch(name):
                    return name
                break
    raise RouteUnavailable("未找到受支持的本机 Clash Verge 控制管道。")


def _complete(operation, deadline):
    import _winapi as win

    overlapped, error = operation
    if error == win.ERROR_IO_PENDING:
        delay_ms = max(0, math.ceil((deadline - time.monotonic()) * 1000))
        if win.WaitForSingleObject(overlapped.event, delay_ms) != win.WAIT_OBJECT_0:
            overlapped.cancel()
            overlapped.GetOverlappedResult(True)
            raise TimeoutError
    n, error = overlapped.GetOverlappedResult(True)
    if error == win.ERROR_BROKEN_PIPE:
        raise BrokenPipeError
    if error:
        raise OSError
    return n, overlapped


class _PipeReader(io.RawIOBase):
    """Give HTTPResponse a bounded file interface to the local named pipe."""

    def __init__(self, handle, deadline):
        self.handle = handle
        self.deadline = deadline

    def makefile(self, mode):
        return io.BufferedReader(self)

    def readable(self):
        return True

    def readinto(self, buffer):
        import _winapi as win

        if time.monotonic() >= self.deadline:
            raise TimeoutError
        try:
            n, op = _complete(win.ReadFile(self.handle, len(buffer), True), self.deadline)
        except BrokenPipeError:
            return 0
        buffer[:n] = op.getbuffer()
        return n


def _read_controller(pipe, path, deadline):
    if not _PIPE.fullmatch(pipe) or path not in ("/configs", "/proxies"):
        raise RouteUnavailable("无效的本地代理状态查询。")
    if time.monotonic() >= deadline:
        raise TimeoutError
    import _winapi as win

    # Open only an existing local pipe, with SECURITY_SQOS_PRESENT | SECURITY_ANONYMOUS.
    handle = win.CreateFile(pipe, win.GENERIC_READ | win.GENERIC_WRITE, 0, 0, win.OPEN_EXISTING,
                            win.FILE_FLAG_OVERLAPPED | 0x100000, 0)
    try:
        req = f"GET {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\nAccept: application/json\r\n\r\n"
        raw = req.encode("ascii")
        n, _ = _complete(win.WriteFile(handle, raw, True), deadline)
        if n != len(raw):
            raise OSError
        with HTTPResponse(_PipeReader(handle, deadline)) as response:
            response.begin()
            if response.status != 200:
                raise RouteUnavailable("本机代理未能返回路由状态。")
            return json.load(response)
    finally:
        win.CloseHandle(handle)


def _selected_route(port, config, data):
    if config.get("mixed-port") != port:
        raise RouteUnavailable("系统代理与 Clash Verge 的本机端口不匹配。")
    mode = config.get("mode")
    proxies = data["proxies"]
    if mode == "global":
        key = "GLOBAL"
    elif mode == "rule":
        selectors = [k for k, v in proxies.items() if k != "GLOBAL" and v["type"] == "Selector"]
        if len(selectors) != 1:
            raise RouteUnavailable("无法确定当前规则使用的唯一代理选择组。")
        key = selectors[0]
    else:
        raise RouteUnavailable("当前未使用可核验的代理模式。")

    if proxies[key]["type"] != "Selector":
        raise RouteUnavailable("无法确认所选代理组的类型。")
    seen = set()
    automatic = False
    while True:
        if key in seen or key not in proxies:
            raise RouteUnavailable("代理节点选择链无效。")
        seen.add(key)
        item = proxies[key]
        kind = item["type"]
        if kind not in _GROUPS:
            break
        automatic |= kind != "Selector"
        key = item["now"]
        if not isinstance(key, str) or not key or key not in item["all"]:
            raise RouteUnavailable("无法识别代理组的当前选择。")

    if kind not in _NODE_TYPES or "all" in item or "now" in item:
        raise RouteUnavailable("代理选择为直连、拒绝或无法确认的出口。")
    identity = item.get("id")
    if not isinstance(identity, str) or not identity.strip() or not isinstance(item.get("alive"), bool):
        raise RouteUnavailable("未能核验代理节点身份或健康状态。")
    return Route(f"http://127.0.0.1:{port}", mode, identity, automatic, item["alive"])


def snapshot(*, timeout_s=3.0):
    """Bound both local pipe reads by timeout_s seconds; do not retry or probe the internet."""
    if os.name != "nt":
        raise RouteUnavailable("此代理检查需要 Windows 上的 Clash Verge Rev。")
    if not math.isfinite(timeout_s) or timeout_s <= 0:
        raise RouteUnavailable("本机代理检查没有剩余时间。")
    deadline = time.monotonic() + timeout_s
    try:
        port = _system_port()
        pipe = _controller_pipe()
        config = _read_controller(pipe, "/configs", deadline)
        proxies = _read_controller(pipe, "/proxies", deadline)
        route = _selected_route(port, config, proxies)
        if _system_port() != port:
            raise RouteUnavailable("检查期间系统代理端口发生变化。")
        if time.monotonic() > deadline:
            raise TimeoutError
        return route
    except TimeoutError:
        raise RouteUnavailable(f"本机代理状态检查超过 {timeout_s:g} 秒。") from None
    except (OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
        raise RouteUnavailable("无法读取本机 Clash Verge 的当前路由。") from None
