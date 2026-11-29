#!/usr/bin/env python3
"""On-demand standalone desktop window launcher for AgentBridge Workbench.

Starts the local Workbench HTTP server only when needed, opens it in an isolated
chromeless Edge/Chrome ``--app`` window, and shuts the server down cleanly when
the window closes (unless it was already running before launch).
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765


def base_url(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> str:
    return f"http://{host}:{port}/"


def health_url(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> str:
    return f"http://{host}:{port}/api/health"


def is_server_ready(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, timeout: float = 0.8) -> bool:
    try:
        with urllib.request.urlopen(health_url(host, port), timeout=timeout) as resp:
            return resp.status == 200
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def find_app_browser(explicit: str | None = None) -> str | None:
    if explicit:
        candidate = Path(explicit)
        if candidate.is_file():
            return str(candidate)
        found = shutil.which(explicit)
        if found:
            return found

    if os.name == "nt":
        roots = [
            os.environ.get("PROGRAMFILES(X86)"),
            os.environ.get("PROGRAMFILES"),
            os.environ.get("LOCALAPPDATA"),
        ]
        rel_paths = (
            Path("Microsoft") / "Edge" / "Application" / "msedge.exe",
            Path("Google") / "Chrome" / "Application" / "chrome.exe",
            Path("Chromium") / "Application" / "chrome.exe",
            Path("BraveSoftware") / "Brave-Browser" / "Application" / "brave.exe",
        )
        for root in roots:
            if not root:
                continue
            base = Path(root)
            for rel in rel_paths:
                candidate = base / rel
                if candidate.is_file():
                    return str(candidate)

    for binary in (
        "msedge",
        "msedge.exe",
        "microsoft-edge",
        "chrome",
        "chrome.exe",
        "google-chrome",
        "chromium",
        "chromium-browser",
    ):
        found = shutil.which(binary)
        if found:
            return found
    return None


def build_browser_command(
    browser_path: str,
    url: str,
    profile_dir: Path,
    *,
    width: int = 1360,
    height: int = 860,
) -> list[str]:
    return [
        browser_path,
        f"--app={url}",
        f"--user-data-dir={profile_dir}",
        f"--window-size={width},{height}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-mode",
        "--disable-features=Translate",
    ]


def _resolve_python(python_executable: str | None = None) -> str:
    exe = Path(python_executable or sys.executable)
    if os.name == "nt" and exe.name.lower() == "pythonw.exe":
        sibling = exe.with_name("python.exe")
        if sibling.is_file():
            return str(sibling)
    return str(exe)


def start_backend(
    host: str,
    port: int,
    *,
    db_path: str | None = None,
    log_path: Path | None = None,
    python_executable: str | None = None,
) -> tuple[subprocess.Popen, object]:
    cmd = [
        _resolve_python(python_executable),
        "-B",
        str(PROJECT_DIR / "run_workbench.py"),
        "--host",
        host,
        "--port",
        str(port),
        "--no-browser",
    ]
    if db_path:
        cmd.extend(["--db", db_path])

    env = os.environ.copy()
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")

    log_handle = None
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_handle = open(log_path, "wb")
        stdout_target = log_handle
        stderr_target = subprocess.STDOUT
    else:
        stdout_target = subprocess.DEVNULL
        stderr_target = subprocess.DEVNULL

    kwargs: dict = {
        "cwd": str(PROJECT_DIR),
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": stdout_target,
        "stderr": stderr_target,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    proc = subprocess.Popen(cmd, **kwargs)
    return proc, log_handle


def wait_for_server(
    host: str,
    port: int,
    proc: subprocess.Popen,
    timeout_sec: float = 15.0,
) -> bool:
    deadline = time.monotonic() + max(0.5, float(timeout_sec))
    while time.monotonic() < deadline:
        if is_server_ready(host, port, timeout=0.6):
            return True
        if proc.poll() is not None:
            return False
        time.sleep(0.2)
    return is_server_ready(host, port, timeout=0.6)


def stop_backend(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=4.0)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=2.0)
        except OSError:
            pass
    except OSError:
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Launch AgentBridge Workbench in a standalone desktop app window."
    )
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--db", default=None)
    parser.add_argument("--browser", default=None)
    parser.add_argument("--width", type=int, default=1360)
    parser.add_argument("--height", type=int, default=860)
    parser.add_argument("--profile-dir", default=str(PROJECT_DIR / ".app_profile"))
    parser.add_argument("--keep-alive", action="store_true")
    args = parser.parse_args(argv)

    profile_dir = Path(args.profile_dir).resolve()
    profile_dir.mkdir(parents=True, exist_ok=True)
    url = base_url(args.host, args.port)

    backend_proc = None
    log_handle = None
    try:
        if not is_server_ready(args.host, args.port):
            backend_proc, log_handle = start_backend(
                args.host,
                args.port,
                db_path=args.db,
                log_path=profile_dir / "backend.log",
            )
            if not wait_for_server(args.host, args.port, backend_proc, timeout_sec=15.0):
                sys.stderr.write(
                    f"AgentBridge Workbench failed to start on {url}. Check {profile_dir / 'backend.log'}.\n"
                )
                return 1

        browser_path = find_app_browser(args.browser)
        if browser_path:
            browser_cmd = build_browser_command(
                browser_path, url, profile_dir, width=args.width, height=args.height
            )
            browser_proc = subprocess.Popen(browser_cmd, cwd=str(PROJECT_DIR))
            try:
                browser_proc.wait()
            except KeyboardInterrupt:
                pass
            return 0

        webbrowser.open(url)
        if backend_proc is not None and not args.keep_alive:
            try:
                backend_proc.wait()
            except KeyboardInterrupt:
                pass
        return 0
    finally:
        if not args.keep_alive:
            stop_backend(backend_proc)
        if log_handle is not None:
            try:
                log_handle.close()
            except OSError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
