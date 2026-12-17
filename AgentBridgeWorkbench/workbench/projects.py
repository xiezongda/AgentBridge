"""Project profiles, shared run policy and non-executing run inspection."""

from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import sqlite3

from .models import require_text
from .storage import ConflictError

_TEXT_FIELDS = ("goal", "progress", "next_step", "decisions")
_MODES = ("read", "write", "worktree")


def _time():
    return datetime.now(UTC).isoformat(timespec="microseconds")


def _with_flow(store, row):
    profile = json.loads(row["record"])
    profile["flow_id"] = (store.get_project_flow(profile["id"]) or {}).get("flow_id", "")
    return profile


def all_projects(store):
    if not hasattr(store, "_conn"):
        return []
    with store._lock:
        return [_with_flow(store, row) for row in store._conn.execute(
            "SELECT record FROM project_profiles ORDER BY id COLLATE NOCASE")]


def project_for_run(store, project_id):
    if not project_id or not hasattr(store, "_conn"):
        return None
    with store._lock:
        row = store._conn.execute("SELECT record FROM project_profiles WHERE id=?", (project_id,)).fetchone()
        return _with_flow(store, row) if row else None


def _strings(value, field):
    if not isinstance(value, list) or any(not isinstance(s, str) or not s.strip() or "\x00" in s for s in value):
        raise ValueError(f"{field} 需要字符串列表。")
    return list(dict.fromkeys(value))


def _root(value):
    raw = require_text(value, "workdir")
    path = Path(raw).expanduser()
    if not path.is_absolute() or raw.startswith(("\\\\", "//")) or "\x00" in raw:
        raise ValueError("请使用绝对路径指定本地项目目录。")
    try:
        root = path.resolve(strict=True)
        if root.is_dir() and root.parent != root:
            return root
    except (ValueError, OSError, RuntimeError):
        pass
    raise ValueError("请选择存在的本地项目文件夹，不能将整个磁盘设为项目。")


def save_project(runtime, data):
    store = runtime.store
    allowed_fields = {"id", "name", "workdir", "history_project", "mode", "backups", "allowed_tools", "flow_id",
                      "revision", "updated_at", *_TEXT_FIELDS}
    if data.keys() - allowed_fields or runtime._safe(data) != data:
        raise ValueError("项目含未知字段或已保存的密钥，请移除后再试。")
    key = require_text(data.get("id"), "id")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", key):
        raise ValueError("项目 ID 请使用字母开头的字母、数字、下划线或连字符。")
    tools = [t["name"] for t in runtime.tool_plugins.list_tools()]
    with store._lock, store._conn:
        store._conn.execute("BEGIN IMMEDIATE")
        before = project_for_run(store, key)
        revision = before["revision"] if before else 0
        if data.get("revision", 0) != revision or type(data.get("revision", 0)) is not int:
            raise ConflictError("项目已存在或设置已更新，请刷新。")
        p = {**(before or {}), **data}
        root = _root(p.get("workdir"))
        if before and Path(before["workdir"]) != root:
            raise ConflictError("请用新项目登记其他根目录，避免带入当前项目的历史和权限。")
        name = require_text(p.get("name"), "name")
        history = require_text(p.get("history_project") or key, "history_project")
        mode = p.get("mode", "read")
        backups = _strings(p.get("backups", []), "backups")
        allowed = _strings(p.get("allowed_tools", tools), "allowed_tools")
        if set(allowed) - set(tools) or mode not in _MODES:
            raise ValueError("未知的项目工具或目录权限。")
        for rel in backups:
            path = Path(rel)
            if (path.anchor or not path.parts or ".." in path.parts or ".git" in (s.lower() for s in path.parts)
                    or ":" in rel or not (root / path).resolve().is_relative_to(root)):
                raise ValueError("备份仅允许项目目录内的相对文件路径。")
        fields = {k: p.get(k, "") for k in _TEXT_FIELDS}
        if any(not isinstance(s, str) or "\x00" in s for s in [name, history, *fields.values()]):
            raise ValueError("请使用有效的项目文字。")
        profile = dict(id=key, name=name, workdir=str(root), history_project=history, mode=mode, backups=backups,
                       allowed_tools=allowed, revision=revision + 1, updated_at=_time(), **fields)
        if runtime._safe(profile) != profile:
            raise ValueError("请移除项目字段中的凭据。")
        try:
            store._conn.execute("INSERT INTO project_profiles VALUES (?,?,?) ON CONFLICT(id) DO UPDATE "
                                "SET record=excluded.record,root=excluded.root",
                                (key, json.dumps(profile, ensure_ascii=False), os.path.normcase(str(root))))
        except sqlite3.IntegrityError:
            raise ConflictError("此工作目录已登记，请打开现有项目。") from None
        if "flow_id" in data:
            flow_id = data["flow_id"]
            if not flow_id:
                store._conn.execute("DELETE FROM project_flow_bindings WHERE project_id=?", (key,))
            else:
                flow = store.get_template(require_text(flow_id, "flow_id"))
                if not flow or flow["workflow"].get("format_version") != 3:
                    raise ValueError("请选择现有 V3 流程。")
                store._conn.execute("INSERT INTO project_flow_bindings VALUES (?,?,?) ON CONFLICT(project_id) "
                                    "DO UPDATE SET flow_id=excluded.flow_id,updated_at=excluded.updated_at",
                                    (key, flow_id, profile["updated_at"]))
        return project_for_run(store, key)


def validate_scope(store, project, workflow, metadata):
    """Called on preview and on each claim including worker, retry and human gates."""
    key, directory = metadata.get("project_id"), metadata.get("workdir")
    if not project and workflow.get("format_version") == 3:
        from .workspace_guard import effective_paths
        roots = [Path(row["workdir"]) for row in all_projects(store)]
        if roots:
            paths = effective_paths(workflow, directory)
            base = (Path.home() / ".codex" / "worktrees").resolve()
            if any(path.is_relative_to(base) for path in paths):
                from .workspace_git import worktrees
                for root in list(roots):
                    if (root / ".git").exists():
                        roots.extend(Path(t["path"]) for t in worktrees(root))
            if any(path.is_relative_to(root) for path in paths for root in roots):
                raise ConflictError("该目录已有登记项目，请选择对应的项目后运行。")
    if project:
        if key != project["id"]:
            raise ConflictError("流程所属项目已变更。")
        if workflow.get("format_version") != 3:
            raise ValueError("项目受管运行需要 V3 流程。")
        denied = {n["config"]["tool_name"] for n in workflow["nodes"] if n["type"] == "tool"}
        denied.difference_update(project["allowed_tools"])
        if denied:
            raise ValueError("项目未允许工具 " + ", ".join(sorted(denied)))
        if metadata.get("memory_project") not in (None, key, project["history_project"]):
            raise ConflictError("本轮记忆与当前项目不符，请重新选择。")
    if metadata.get("thread_id"):
        thread = store.get_thread(metadata["thread_id"], include_entries=False)
        if thread and (project or project_for_run(store, thread["project_id"])):
            if thread["project_id"] != key:
                raise ConflictError("共享会话与当前项目不符，请重新选择。")
            if thread["workdir"] and (not directory or Path(thread["workdir"]).resolve() != Path(directory).resolve()):
                raise ConflictError("共享会话与工作目录不符，请重新选择。")


def preview_run(runtime, project, workflow, overrides, metadata, *, session=None):
    from .workspace_guard import preflight
    from .workflow_v3 import _node_workdir
    validate_scope(runtime.store, project, workflow, metadata)
    workspace = preflight(project, workflow, metadata.get("workdir"), session=session)
    settings = runtime.store.get_tool_settings()
    tools = {t["name"]: t for t in runtime.tool_plugins.list_tools()}
    cards = runtime.store.list_model_cards()
    selected, models, warnings = [], [], []
    directories = workspace.get("directories", [])
    if len(directories) > 1:
        warnings.append("流程将使用多个目录：" + "、".join(directories))
    if any(n["type"] == "model" and not _node_workdir(workflow, n["config"], metadata)
           for n in workflow["nodes"]):
        warnings.append("部分模型节点未指定目录，CLI 默认使用工作台进程的当前目录。")
    for node in workflow["nodes"]:
        cfg = node.get("config", {})
        if node["type"] == "tool":
            name = cfg["tool_name"]
            mode = (settings["verification_mode"] if name == "run_verifier" else
                    settings["zotero_mode"] if name.startswith("zotero_") else "live")
            command = ""
            if name == "run_verifier":
                from .tool_plugins import _VERIFICATION_COMMANDS
                command = " → ".join("python " + " ".join(_VERIFICATION_COMMANDS[s])
                                     for s in cfg.get("verification_commands", ["unittest"]))
            selected.append(dict(name=name, node_id=node["id"], mode=mode, command=command,
                                 side_effect=tools.get(name, {}).get("side_effect", "unknown")))
            if mode == "demo":
                warnings.append(f"{name} 使用演示模式，不产生真实验收结果。")
        elif node["type"] == "model":
            role = cfg.get("role")
            choice = {**overrides.get(role, {}), **overrides.get(node["id"], {})}
            resolved = runtime.registry.resolve_role(
                role, project_id=metadata.get("project_id") or cfg.get("project_id", workflow.get("project_id")),
                card_override=choice.get("card_id", cfg.get("card_id", cfg.get("model_card_id"))),
                effort_override=choice.get("effort") or cfg.get("effort_override"),
                profile=cfg.get("profile", workflow.get("profile")), workbench_cards=cards)
            models.append(dict(id=resolved["card_id"], name=resolved["card"].get("name") or resolved["card_id"],
                               node_id=node["id"], role=role, **{k: resolved[k] for k in ("provider","effort","model_id","source")}))
    if metadata.get("memory_references") or metadata.get("thread_context") or metadata.get("continuation_context"):
        warnings.append("这里只展示本轮候选背景。模型节点可禁用上下文，节点预算不足时会按顺序省略后面的引用。")
    return runtime._safe(dict(workspace=workspace, project_id=metadata.get("project_id"), workdir=workspace.get("workdir"),
                              models=models, tools=selected, warnings=list(dict.fromkeys(warnings)),
                              **({"context_reuse": metadata["reuse"]} if metadata.get("reuse") else {}),
                              references=metadata.get("memory_references", []),
                              thread_context=metadata.get("thread_context") or metadata.get("continuation_context", [])))
