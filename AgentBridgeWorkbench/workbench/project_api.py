"""Local project centre: the same sessions, model roles and history as the MCP server."""

import json

from .history_api import read_history
from .history_bridge import history_tool
from .history_links import eligible, packet_links
from .project_handoff import clients, handoff, outcomes, records
from .projects import all_projects, project_for_run, save_project
from .workflow_requests import session_directory, submit


def overview(server):
    store, runtime = server.store, server.runtime
    summary, _ = read_history(server.history_path, ["summary"], {})
    return dict(projects=all_projects(store), bindings=store.list_project_flows(),
                history_projects=summary.get("projects", []), history_error=summary.get("error"),
                tools=runtime.tool_plugins.list_tools(), cli=clients(),
                flows=[{"id": f["id"], "name": f["name"]} for f in store.list_templates(include_v3=True)
                       if f["workflow"].get("format_version") == 3])


def detail(server, project):
    from .workspace_guard import workspace_action
    store, key = server.store, project["id"]
    directory = session_directory(server.runtime, project_id=key, limit=100)
    rows = records(store, key)
    tests, results = outcomes(rows)
    by_id = {row["session_id"]: row for row in rows}
    for item in directory["sessions"]:
        row = by_id.get(item["session_id"], {})
        item.update(workdir=row.get("metadata", {}).get("workdir"), active_bindings=row.get("active_bindings", {}))
    with store._lock:
        packets = []
        for row in store._conn.execute("SELECT * FROM project_handoffs WHERE project_id=? ORDER BY created_at DESC", (key,)):
            packet = json.loads(row["record"])
            if not eligible(store, packet_links(packet, store)):
                continue
            packets.append(dict(id=row["id"], thread_id=row["id"], created_at=row["created_at"], target=row["target"],
                                summary=packet["summary"], instruction=packet["instruction"]))
    try:
        history = history_tool(store, "search_history", {"project": project["history_project"], "limit": 20}, server.redact)
    except ValueError as exc:
        history = {"error": str(exc)}
    try:
        workspace = workspace_action(project, {"action": "status"}, store=store)
    except (OSError, ValueError, RuntimeError) as exc:
        workspace = dict(error=str(exc), workdir=project["workdir"], changes=[], worktrees=[], active=[], git=False)
    return dict(project=project, **directory, history=history.get("rows", []), snapshot=history.get("snapshot"),
                history_error=history.get("error"), history_total=history.get("total", 0),
                threads=[t for t in store.list_threads() if t["project_id"] == key],
                workspace=workspace, bindings=server.registry.snapshot().get("project_overrides", {}).get(key, {}),
                handoffs=packets, verification=tests, results=results)


def project_request(server, parts, data):
    store = server.store
    if not parts:
        if data is None:
            return overview(server)
        return {"project": save_project(server.runtime, data)}
    if parts == ["preflight"] and data is not None:
        if data.get("session_id"):
            from .session_runtime import _CONTINUABLE_STATUSES
            from .projects import preview_run
            r = server.runtime._get(data["session_id"], recover=False)
            if r["status"] not in _CONTINUABLE_STATUSES:
                meta, workflow = r["metadata"], r["workflow_snapshot"]
                overrides = server.runtime._model_overrides(workflow, data.get("model_overrides"))
                from .workflow_v3 import _merge_overrides
                frozen = (r["checkpoint"] or {}).get("model_overrides", {})
                return preview_run(server.runtime, project_for_run(store, meta.get("project_id")), workflow,
                                   _merge_overrides(frozen, overrides), meta, session=r)
        return submit(server.runtime, "continue" if data.get("session_id") else "start", data, preview=True)
    project = project_for_run(store, parts[0])
    if not project:
        raise KeyError("未找到该项目")
    if len(parts) == 1 and data is None:
        return detail(server, project)
    if len(parts) != 2 or data is None:
        raise KeyError("无效的项目操作")
    if parts[1] == "handoff":
        return handoff(server, project, data)
    if parts[1] == "context":
        from .memory_context import context_request
        if data.get("action") == "save" and server.redact(data) != data:
            raise ValueError("请先移除记忆中的凭据。")
        return context_request(store, project["id"], data)
    if parts[1] == "workspace":
        from .workspace_guard import workspace_action
        return workspace_action(project, data, store=store)
    raise KeyError("无效的项目操作")
