"""Cooperative controls scoped to one committed session revision, across processes."""
from contextlib import contextmanager
from contextvars import ContextVar
import os
import select
import socket
import sqlite3
import threading
import time
from uuid import UUID

from .worker import process_identity


POLL_S = 0.25
_admitted = ContextVar("workbench_admitted", default=None)
_client = ContextVar("workbench_client", default=None)
_task = ContextVar("workbench_task", default=None)


class TaskStopped(RuntimeError):
    """A specific run has lost its owner or received an explicit stop."""


def generation(store):
    with store._lock:
        row = store._conn.execute("SELECT value FROM tool_settings WHERE key='task_stop_generation'").fetchone()
        return int(row[0]) if row else 0


@contextmanager
def admission(generation_id):
    token = _admitted.set(generation_id)
    try:
        yield
    finally:
        _admitted.reset(token)


def admitted_generation(store):
    value = _admitted.get()
    return generation(store) if value is None else value


def validate_claim(store):
    # Called with SQLite's write lock. An emergency stop also invalidates requests
    # already queued in stdio and detached workers that have not yet claimed a run.
    from .storage import ConflictError
    if _admitted.get() is not None and _admitted.get() != generation(store):
        raise ConflictError("紧急停止前提交的请求已取消。请检查任务状态后再提交。")


@contextmanager
def client_watch(disconnected):
    token = _client.set(disconnected)
    try:
        yield
    finally:
        _client.reset(token)


def parent_watch():
    """Bind a local client to one OS process lifetime, including PID reuse."""
    pid = os.getppid()
    alive, start = process_identity(pid)
    if alive is not True or not start:
        return lambda: False

    def missing():
        alive, current = process_identity(pid)
        return alive is False or bool(current and start != current)
    return missing


class WebClients:
    """Page tokens never leave this server process or confer control permissions."""
    def __init__(self):
        self.lock = threading.Lock()
        self.clients = {}
        self.timeout = int(os.getenv("AGENTBRIDGE_CLIENT_TIMEOUT_S", "30"))
        if self.timeout < 15:
            raise ValueError("AGENTBRIDGE_CLIENT_TIMEOUT_S 至少需要 15 秒。")

    @staticmethod
    def key(value):
        try:
            return UUID(str(value)).hex
        except ValueError:
            raise ValueError("无效的页面标识。") from None

    def event(self, data, disconnect=False):
        if set(data) != {"client_token"}:
            raise ValueError("缺少页面标识。")
        key = self.key(data["client_token"])
        now = time.monotonic()
        with self.lock:
            # Remember early disconnects even if the browser raced the initial POST.
            self.clients = {k: v for k, v in self.clients.items() if v["active"] or now-v["seen"] < self.timeout}
            item = self.clients.setdefault(key, dict(seen=now, lost=False, active=False))
            item["lost"] |= disconnect or now - item["seen"] >= self.timeout
            item["seen"] = now
            return {"ok": not item["lost"]}

    @contextmanager
    def watch(self, data, connection):
        if data.get("background") is True:
            if "client_token" in data:
                raise ValueError("独立后台不能绑定页面。")
            yield
            return
        key = self.key(data["client_token"]) if "client_token" in data else None
        if key:
            now = time.monotonic()
            with self.lock:
                item = self.clients.setdefault(key, dict(seen=now, lost=False, active=False))
                if item["active"] or item["lost"] or now - item["seen"] >= self.timeout:
                    raise ValueError("发起页面已断开或重复提交。")
                item["active"] = True

        def disconnected():
            if key:
                with self.lock:
                    if item["lost"]:
                        return "发起页面已关闭"
                    if time.monotonic() - item["seen"] >= self.timeout:
                        item["lost"] = True
                        return f"发起页面连续 {self.timeout} 秒未上报心跳"
            try:
                if select.select([connection], [], [], 0)[0] and not connection.recv(1, socket.MSG_PEEK):
                    return "发起请求的连接已断开"
            except (OSError, ValueError):
                return "无法核对发起请求的连接"
            return None

        try:
            with client_watch(disconnected):
                yield
        finally:
            if key:
                with self.lock:
                    self.clients.pop(key, None)


@contextmanager
def running_task(store, record):
    control = RunControl(store, record)
    token = _task.set(control)
    try:
        yield control
    finally:
        _task.reset(token)


def active():
    return _task.get() is not None


def check(*, force=False):
    control = _task.get()
    if control:
        return control.check(force=force)


def boundary():
    control = _task.get()
    return control.boundary() if control else 0.0


# Preserve the existing task_controls column: 0 normal, 1 waiting for
# connectivity, 2 service reachable while the original CLI is still working.
_NETWORK_PHASES = (None, "network_wait", "model_wait")


def network_state(owner, phase):
    control = _task.get()
    if control:
        control.network_state(owner, phase)


def delay(seconds):
    if not active():
        return time.sleep(seconds)
    end = time.monotonic() + seconds
    while True:
        check(force=True)
        remaining = end - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(POLL_S, remaining))


class RunControl:
    def __init__(self, store, record):
        self.store = store
        self.id = (record["session_id"], record["revision"])
        self.client = None if record["metadata"].get("background") else _client.get()
        self.reason = None
        self.cancelled = False
        self.next_read = 0.0
        self.lock = threading.RLock()
        self.network_phases = {}

    def stop(self, reason, *, cancelled=False):
        self.reason = reason
        self.cancelled = cancelled
        raise TaskStopped(reason)

    def check(self, *, force=False):
        with self.lock:
            if self.reason:
                raise TaskStopped(self.reason)
            if not force and time.monotonic() < self.next_read:
                return
            try:
                with self.store._lock:
                    row = self.store._conn.execute(
                        "SELECT state FROM task_controls WHERE session_id=? AND revision=?", self.id,
                    ).fetchone()
            except sqlite3.Error:
                self.stop("无法读取任务控制状态，执行已中断。")
            if not row:
                self.stop("任务已结束或当前版本已变更。")
            if row[0] == "stopping":
                self.stop("已按要求终止任务。请核对中断前已发出的请求和写入。", cancelled=True)
            if self.client:
                lost = self.client()
                if lost:
                    cause = lost if isinstance(lost, str) else "发起客户端已失联"
                    self.stop(f"{cause}，安全模式已中断本轮。请核对已执行的操作，再决定是否重试。")
            self.next_read = time.monotonic() + POLL_S
            return row[0]

    def boundary(self):
        # A pause never rewinds a partially executed tool or repeats a completed model.
        state = self.check(force=True)
        if state not in ("pausing", "paused"):
            return 0.0
        start = time.monotonic()
        if state == "pausing":
            with self.store._lock, self.store._conn:
                self.store._conn.execute(
                    "UPDATE task_controls SET state='paused' WHERE session_id=? AND revision=? AND state='pausing'",
                    self.id,
                )
        while self.check(force=True) in ("pausing", "paused"):
            time.sleep(POLL_S)
        return time.monotonic() - start

    def network_state(self, owner, phase):
        # Parallel nodes share this control. A successful probe in one node
        # must not hide another node's outage or change pause/stop ownership.
        with self.lock:
            code = _NETWORK_PHASES.index(phase)
            if self.network_phases.get(owner, 0) == code:
                return
            if phase is None:
                self.network_phases.pop(owner, None)
            else:
                self.network_phases[owner] = code
            value = min(self.network_phases.values(), default=0)
            try:
                with self.store._lock, self.store._conn:
                    self.store._conn.execute(
                        "UPDATE task_controls SET network_wait=? WHERE session_id=? AND revision=?",
                        (value, *self.id),
                    )
            except sqlite3.Error:
                self.stop("无法更新任务网络状态，执行已中断。")


def command(store, data):
    from .storage import ConflictError

    action = data.get("action")
    with store._lock, store._conn:
        if action == "stop_all" and set(data) == {"action"}:
            store._conn.execute(
                "INSERT INTO tool_settings(key,value) VALUES('task_stop_generation','1') "
                "ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1"
            )
            result = store._conn.execute("UPDATE task_controls SET state='stopping' WHERE state!='stopping'")
            return {"count": result.rowcount}
        if (set(data) != {"action", "session_id", "revision"} or not isinstance(data["session_id"], str)
                or type(data["revision"]) is not int or data["revision"] < 0):
            raise ValueError("请指定当前任务与版本。")
        if action == "pause":
            change = "SET state='pausing' WHERE state='running'"
        elif action == "resume":
            change = "SET state='running' WHERE state IN ('paused','pausing')"
        elif action == "stop":
            change = "SET state='stopping' WHERE state!='stopping'"
        else:
            raise ValueError("未知的任务操作。")
        result = store._conn.execute(
            "UPDATE task_controls " + change + " AND session_id=? AND revision=?",
            (data["session_id"], data["revision"]),
        )
        if not result.rowcount:
            raise ConflictError("任务已结束、版本已变化或当前状态不支持此操作，请刷新。")
        return {"count": 1}


def directory(runtime):
    """Exclude prompts, artifacts, credentials and client tokens from the poll response."""
    runtime._recover_sessions()
    store = runtime.store
    with store._lock:
        rows = store._conn.execute("""
            SELECT s.session_id,s.revision,s.status,s.flow_id,s.updated_at,
                   COALESCE(json_extract(s.metadata_json,'$.flow_name'),
                            json_extract(s.workflow_snapshot,'$.name'),s.flow_id) AS flow_name,
                   json_extract(s.metadata_json,'$.harness') AS harness,
                   json_extract(s.metadata_json,'$.background') AS background,
                   json_extract(s.metadata_json,'$.task_mode') AS mode,
                   json_extract(s.metadata_json,'$.error_message') AS error_message,
                   json_extract(s.checkpoint_json,'$.failed_node.node_id') AS failed_node,
                   c.state,c.network_wait,
                   (SELECT model_id FROM node_metrics n WHERE n.session_id=s.session_id
                    AND n.model_id!='' ORDER BY n.created_at DESC, n.rowid DESC LIMIT 1) AS model
              FROM v3_sessions s LEFT JOIN task_controls c USING(session_id,revision)
             ORDER BY s.updated_at DESC,s.rowid DESC
        """).fetchall()
    tasks = []
    for row in rows:
        item = dict(row)
        state = item["state"]
        phase = item.pop("network_wait")
        if phase in (1, 2) and state == "running":
            item["state"] = _NETWORK_PHASES[phase]
        failed = item.pop("failed_node")
        item.update(
            mode=item["mode"] or "legacy", background=bool(item["background"]),
            state=item["state"] or item["status"], harness=item["harness"] or "Workbench",
            can_pause=state == "running", can_resume=state in ("paused", "pausing"),
            can_stop=bool(state and state != "stopping"), can_retry=False,
        )
        if failed and item["status"] in ("failed", "interrupted"):
            record = store.get_v3_session(item["session_id"])
            if record and record["revision"] == item["revision"]:
                item["can_retry"] = not runtime._retry_budget_error(record["workflow_snapshot"], record["checkpoint"])
        tasks.append(item)
    return {"tasks": tasks}
