"""Process identity and graceful shutdown for persistent runs."""

from contextlib import contextmanager
from functools import cache
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import threading


def _windows_process(pid):
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE, *(ctypes.POINTER(wintypes.FILETIME),) * 4)
    handle = kernel.OpenProcess(0x1000 | 0x100000, False, pid)  # Query limited information and synchronize.
    if not handle:
        return (False if ctypes.get_last_error() == 87 else None), None
    try:
        state = kernel.WaitForSingleObject(handle, 0)
        times = [wintypes.FILETIME() for _ in range(4)]
        started = None
        if kernel.GetProcessTimes(handle, *(ctypes.byref(item) for item in times)):
            started = str((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)
        return {0: False, 258: True}.get(state), started
    finally:
        kernel.CloseHandle(handle)


@cache
def _linux_boot_id():
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def process_identity(pid):
    """Return liveness (None if unavailable) and an OS-specific birth identifier."""
    if type(pid) is not int or not 0 < pid <= 0x7fffffff:
        return None, None
    if os.name == "nt":
        return _windows_process(pid)
    if sys.platform.startswith("linux"):
        try:
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            return fields[0] not in {"Z", "X"}, f"{_linux_boot_id()}:{fields[19]}"
        except FileNotFoundError:
            # A restricted /proc can hide a live process from another user.
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return False, None
            except OSError:
                pass
        except (OSError, IndexError):
            pass
        return None, None
    try:
        status = subprocess.run(
            ["ps", "-o", "stat=", "-o", "lstart=", "-p", str(pid)], capture_output=True,
            text=True, timeout=2, check=False, env={**os.environ, "LC_ALL": "C"},
        )
        if status.returncode == 0 and status.stdout.strip():
            state, birth = status.stdout.split(maxsplit=1)
            return state[0] != "Z", birth.strip()
        os.kill(pid, 0)
    except ProcessLookupError:
        return False, None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return None, None


def current_worker():
    pid = os.getpid()
    return {"worker_pid": pid, "worker_host": socket.gethostname(), "worker_start_id": process_identity(pid)[1]}


def worker_liveness(owner):
    """Treat a recycled PID as an exited worker, and leave unobservable hosts alone."""
    host, pid, recorded_start = (owner.get(k) for k in ("worker_host", "worker_pid", "worker_start_id"))
    if not host or str(host).casefold() != socket.gethostname().casefold():
        return None
    alive, start = process_identity(pid)
    if recorded_start and start and recorded_start != start:
        return False
    return alive


class WorkerInterrupted(KeyboardInterrupt):
    def __init__(self, signum):
        self.signum = signum
        super().__init__(signal.Signals(signum).name)


@contextmanager
def graceful_worker_signals():
    """Use Python's normal unwind path for both console interrupt and termination."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def interrupt(signum, _frame):
        raise WorkerInterrupted(signum)

    previous = {signum: signal.signal(signum, interrupt) for signum in (signal.SIGINT, signal.SIGTERM)}
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
