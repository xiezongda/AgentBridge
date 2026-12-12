"""Run one local AgentBridge history poller per index. No network or model calls."""

import argparse
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import NamedTemporaryFile
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.history_store import DEFAULT_DIR, History
from scripts.history_sync import _connect, now, sync_once
from workbench.project_memory import extract_memories

DEFAULT_CONFIG = DEFAULT_DIR / "sync.json"
DEFAULT_INTERVAL = 30


def settings(path):
    config = json.loads(path.read_text(encoding="utf-8-sig"))
    fields = {"enabled", "interval_s", "gemini_root", "codex_root", "codex_since", "include_exec", "memory_enabled"}
    if not isinstance(config, dict) or config.keys() - fields or not config.get("codex_since"):
        raise ValueError("同步配置字段无效，须提供 codex_since")
    if type(config.get("enabled")) is not bool or type(config.get("include_exec", False)) is not bool:
        raise ValueError("enabled 和 include_exec 需要布尔值")
    if type(config.get("memory_enabled", True)) is not bool:
        raise ValueError("memory_enabled 需要布尔值")
    interval = config.get("interval_s", DEFAULT_INTERVAL)
    if type(interval) is not int or interval < 1:
        raise ValueError("interval_s 需为正整数")
    return config


def _publish(path, data):
    # Never log payloads, prompts, responses or tracebacks in the status file.
    with NamedTemporaryFile("w", dir=path.parent, prefix="sync-", suffix=".tmp",
                            delete=False, encoding="utf-8") as out:
        json.dump(data, out, indent=2, ensure_ascii=False)
        out.write("\n")
    temp = Path(out.name)
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def single_watcher(path):
    """The OS releases this lock if the watcher exits unexpectedly."""
    with path.open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError("已有同步进程，或无法锁定本地同步目录") from exc
        else:
            import fcntl
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise RuntimeError("已有同步进程，或无法锁定本地同步目录") from exc
        yield


def _mark(db, state, interval):
    active = state != "stopped"
    info = {"enabled": active, "state": state, "interval_s": interval, "issues": int(active)}
    if db.exists():
        with closing(_connect(db)) as conn, conn:
            counts = json.loads(conn.execute("SELECT stats FROM snapshot").fetchone()[0])
            status = counts.setdefault("sync", {})
            if any(status.get(k) != v for k, v in info.items()):
                status.update(info)
                conn.execute("UPDATE snapshot SET stats=?", (json.dumps(counts),))
    return info


def poll(path, config):
    db = path.with_name("history.sqlite3")
    interval = config.get("interval_s", DEFAULT_INTERVAL)
    if not config["enabled"]:
        return _mark(db, "stopped", interval)
    result = sync_once(
        db, gemini_root=Path(config.get("gemini_root", "~/.gemini")).expanduser(),
        codex_root=Path(config.get("codex_root", "~/.codex")).expanduser(),
        codex_since=config["codex_since"], interval_s=interval, include_exec=config.get("include_exec", False),
        import_codex=config.get("import_codex", True), import_antigravity=config.get("import_antigravity", True),
    )
    if config.get("memory_enabled", True):
        # The history transaction has already committed. If extraction fails,
        # its own cursors stay put and the next poll can safely catch up.
        try:
            result["memory"] = extract_memories(db)
        except (ValueError, OSError, sqlite3.Error) as exc:
            result["diagnostics"].append("memory:" + type(exc).__name__)
            result["issues"] += 1
            result["state"] = "error"
            _mark(db, "error", interval)
    return result


def watch(path):
    interval = DEFAULT_INTERVAL
    log = path.with_name("sync_status.json")
    with single_watcher(path.with_name("sync.lock")):
        while True:
            try:
                config = settings(path)
                interval = config.get("interval_s", DEFAULT_INTERVAL)
                result = poll(path, config)
            except Exception as error:
                # A bad configuration, unavailable drive or locked file must not
                # permanently stop future polls. Report the class, never raw data.
                result = {"state": "error", "issues": 1, "diagnostics": [type(error).__name__]}
                try:
                    _mark(path.with_name("history.sqlite3"), "error", interval)
                except Exception:
                    result["index_unavailable"] = True
            try:
                _publish(log, {**result, "watcher_pid": os.getpid(), "reported_utc": now()})
            except OSError:
                pass  # The summary can still show the actual time of last successful sync.
            time.sleep(interval)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["watch", "once", "status", "pause", "resume"])
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    args = parser.parse_args()
    path = args.config.resolve()
    try:
        if args.action == "watch":
            watch(path)
            return
        if args.action == "status":
            with closing(History(path.with_name("history.sqlite3"))) as history:
                result = history.summary()
        else:
            config = settings(path)
            if args.action in {"pause", "resume"}:
                config["enabled"] = args.action == "resume"
                _publish(path, config)
            result = poll(path, config)
        if sys.stdout is not None:
            sys.stdout.reconfigure(encoding="utf-8")
            print(json.dumps(result, ensure_ascii=False, indent=2))
    except (OSError, ValueError, RuntimeError, sqlite3.Error, TypeError) as error:
        if sys.stderr is not None:
            print(f"同步未完成，请核对配置、目录和历史库。{type(error).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
