"""Shared Web/MCP entry points for foreground calls and detached session handoff."""

from .models import require_text


def submit(runtime, operation, data, *, session_id=None, preview=False):
    background = data.get("background", False)
    if type(background) is not bool:
        raise ValueError("background must be a boolean")
    kwargs = {"model_overrides": data.get("model_overrides")}
    if "harness" in data:
        kwargs["harness"] = data["harness"]
    if "context_selection" in data:
        if operation not in {"start", "continue"} or "memory_project" in data or not isinstance(data["context_selection"], dict):
            raise ValueError("本轮上下文需单独选择，仅支持新建和继续。")
        kwargs["context_selection"] = data["context_selection"]
    if "reuse_from" in data:
        if operation != "start" or not isinstance(data["reuse_from"], dict):
            raise ValueError("reuse_from 仅适用于新委托，请传入已完成会话的 reuse_ref。")
        kwargs["reuse_from"] = data["reuse_from"]
    if "memory_project" in data:
        if operation not in {"start", "continue"}:
            raise ValueError("仅在新的一轮可以选择项目记忆。")
        kwargs["memory_project"] = require_text(data["memory_project"], "memory_project")
    if operation != "start":
        kwargs["session_id"] = session_id if session_id is not None else data["session_id"]
    if operation == "start":
        if "require_offline_demo" in data:
            if type(data["require_offline_demo"]) is not bool:
                raise ValueError("require_offline_demo must be a boolean")
            kwargs["require_offline_demo"] = data["require_offline_demo"]
        kwargs.update(flow_ref=data.get("flow_ref", data.get("flow_id", data.get("workflow"))),
                      user_input=data.get("user_input", data.get("input", "")),
                      project_id=data.get("project_id"), workdir=data.get("workdir"), thread_id=data.get("thread_id"))
    elif operation == "resume":
        if "decision" not in data:
            raise ValueError("An explicit decision is required to resume a session.")
        kwargs.update(decision=data["decision"], checkpoint_id=data.get("checkpoint_id"),
                      user_input=data.get("user_input", ""))
    elif operation == "retry":
        kwargs.update(user_input=data.get("user_input", ""))
    elif operation == "continue":
        kwargs.update(user_input=data.get("user_input", data.get("input")))
    else:
        raise ValueError("Unknown workflow operation")
    if preview:
        if operation not in ("start", "continue"):
            raise ValueError("预览只支持新建和继续。")
        return getattr(runtime, operation + "_session")(**kwargs, _preview=True)
    if "expected_revision" in data:
        if not background or operation == "start":
            raise ValueError("expected_revision applies to existing background sessions only")
        kwargs["expected_revision"] = data["expected_revision"]
    if background:
        from .background import dispatch
        return dispatch(runtime, operation, kwargs)
    return getattr(runtime, operation + "_session")(**kwargs)


def session_directory(runtime, *, status="", harness="", thread_id="", flow_id="", project_id="",
                      background=None, limit=20, offset=0):
    """Return identifiers and routing state without disclosing prompts or approvals."""
    if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or offset < 0:
        raise ValueError("limit must be 1..100 and offset must be nonnegative")
    runtime._recover_sessions()
    records = []
    for record in runtime.store.list_v3_sessions():
        meta = record["metadata"]
        if ((status and status != record["status"]) or (thread_id and thread_id != meta.get("thread_id"))
                or (flow_id and flow_id != record["flow_id"]) or (project_id and project_id != meta.get("project_id"))
                or (harness and harness.casefold() != meta.get("harness", "Workbench").casefold())
                or (background is not None and bool(meta.get("background")) != background)):
            continue
        records.append({
            **{key: record[key] for key in ("session_id", "revision", "status", "flow_id", "updated_at")},
            "background": bool(meta.get("background")), "harness": meta.get("harness", "Workbench"),
            **{key: meta[key] for key in ("thread_id", "project_id", "turn", "created_at") if key in meta},
        })
    return {"sessions": records[offset:offset + limit], "total": len(records),
            "next_offset": offset + limit if offset + limit < len(records) else None}
