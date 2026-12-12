"""Launch a one-operation Workbench worker, independent of the calling host."""

from contextlib import closing
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

if __name__ == "__main__":
    # The worker is launched with -I and a fixed script path, from any client cwd.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from workbench import task_control
from workbench.adapters import AdapterRegistry
from workbench.registry_sync import SharedRegistryBridge
from workbench.session_runtime import SessionRuntime
from workbench.storage import ConflictError, WorkbenchStore
from workbench.tool_plugins import ToolPluginRegistry
from workbench.worker import graceful_worker_signals


_OPERATIONS = {
    "start": "start_session", "continue": "continue_session",
    "resume": "resume_session", "retry": "retry_session",
}
_NO_RECEIPT = "后台进程未返回有效回执。请先查看会话列表和当前状态，避免重复执行。"


def _request(runtime, operation, payload):
    if operation not in _OPERATIONS or not isinstance(payload, dict):
        raise ValueError("Unknown background workflow request.")
    # A custom in-memory adapter or test runner cannot be transported. In
    # particular never substitute the real provider for a simulated model.
    if (runtime.executor.model_runner is not None or runtime.executor.tool_runner is not None
            or type(runtime.adapter_registry) is not AdapterRegistry
            or runtime.adapter_registry._process_runner not in (None, subprocess.run)
            or type(runtime.tool_plugins) is not ToolPluginRegistry or runtime.tool_plugins._runner is not None
            or type(runtime.registry) is not SharedRegistryBridge):
        raise ValueError("自定义运行器不能传入独立进程，请使用前台运行。")
    with runtime.store._lock:
        db = runtime.store._conn.execute("PRAGMA database_list").fetchone()["file"]
    if not db or not Path(db).is_file():
        raise ValueError("后台运行需要持久化的工作台数据库。")

    args = dict(payload)
    if args.get("harness") is None:
        args["harness"] = "Workbench"
    if isinstance(args.get("workdir"), Path):
        args["workdir"] = str(args["workdir"])
    revision = args.pop("expected_revision", None)
    if operation == "start":
        if revision is not None:
            raise ValueError("A new session does not have an expected_revision.")
    else:
        if operation == "resume" and (not args.get("checkpoint_id") or not args.get("decision")):
            raise ValueError("后台审批需要当前 checkpoint_id 和明确的 decision。")
        if not isinstance(args.get("session_id"), str):
            raise ValueError("A session_id is required.")
        record = runtime.store.get_v3_session(args["session_id"])
        if record is None:
            raise KeyError("Unknown session.")
        if revision is not None and (type(revision) is not int or revision < 0):
            raise ValueError("expected_revision must be a nonnegative integer.")
        if revision is not None and revision != record["revision"]:
            raise ConflictError("会话版本已变化，请刷新后再操作。")
        if record["status"] == "running":
            raise ConflictError("会话仍在运行，请查看该会话的进度。")
        # Pin the submitting client's version even when process startup is slow.
        # _claim also compares with the live DB in the same transaction as the write.
        revision = record["revision"]
    return {"db": db, "registry": str(runtime.registry.path), "operation": operation,
            "generation": task_control.admitted_generation(runtime.store),
            "args": args, "revision": revision}


def dispatch(runtime, operation, payload):
    """Return the committed running session, without waiting for workflow completion."""
    request = _request(runtime, operation, payload)
    wire = json.dumps(request, allow_nan=False).encode("ascii") + b"\n"
    options = ({"creationflags": subprocess.DETACHED_PROCESS} if os.name == "nt"
               else {"start_new_session": True})
    try:
        process = subprocess.Popen(
            [sys.executable, "-I", "-B", str(Path(__file__).resolve())],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            close_fds=True, **options,
        )
    except OSError as exc:
        raise RuntimeError("无法启动本机后台进程，请检查 Python 运行环境。") from exc
    # Reap the worker while the host stays open. Daemon threads do not keep the
    # launcher alive and neither this thread nor the host owns the new session.
    threading.Thread(target=process.wait, daemon=True, name="workbench-worker-wait").start()
    try:
        with process.stdout:
            with process.stdin:
                process.stdin.write(wire)
            reply = json.loads(process.stdout.readline())
    except (OSError, ValueError):
        raise RuntimeError(_NO_RECEIPT) from None
    if "session" in reply:
        return reply["session"]
    # Failed preflight never runs nodes. Let the child close its SQLite handle
    # before the caller can remove a temporary workspace or repair configuration.
    process.wait()
    error_type = {"ConflictError": ConflictError, "KeyError": KeyError,
                  "ValueError": ValueError}.get(reply.get("type"), RuntimeError)
    raise error_type(reply.get("error") or _NO_RECEIPT)


def _worker():
    sent = False

    def reply(message):
        nonlocal sent
        sent = True
        # Losing the initiating client after commit must never cancel this run.
        try:
            pipe = sys.stdout.buffer
            pipe.write(json.dumps(message, allow_nan=False).encode("ascii") + b"\n")
            pipe.flush()
        except (OSError, ValueError):
            pass

    try:
        with sys.stdin.buffer as source:
            raw = source.readline()
            if not raw.endswith(b"\n"):
                return 1
            request = json.loads(raw)
        registry = SharedRegistryBridge(request["registry"])
        with closing(WorkbenchStore(request["db"])) as store, graceful_worker_signals():
            runtime = SessionRuntime(
                store, registry, background_receipt=lambda session: reply({"session": session}),
                expected_revision=request["revision"],
            )
            try:
                action = getattr(runtime, _OPERATIONS[request["operation"]])
                with task_control.admission(request["generation"]):
                    action(**request["args"])
            except (ValueError, KeyError) as exc:
                if not sent:
                    reply({"type": type(exc).__name__, "error": runtime._safe(str(exc))})
                return 1
            finally:
                runtime.interrupt_owned_sessions()
        return 0
    except Exception as exc:
        # Once acknowledged, execution errors are available on the durable
        # session. No raw request, traceback, or credentials go to process logs.
        if not sent:
            reply({"error": f"后台工作进程初始化失败（{type(exc).__name__}）。请检查工作台和模型库配置。"})
        return 1


if __name__ == "__main__":
    raise SystemExit(_worker())
