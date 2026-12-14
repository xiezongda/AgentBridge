"""Directory leases shared by foreground, MCP and background worker processes."""

from contextlib import closing, contextmanager
import json
from pathlib import Path
import shutil
import sqlite3
from uuid import uuid4

from . import workspace_git as git
from .storage import ConflictError
from .worker import current_worker, worker_liveness
from .workflow_v3 import _capabilities, _node_workdir


def _home():
    # Same per-user namespace for all stores and all entry points.
    return Path.home().resolve() / ".agentbridge"


@contextmanager
def _transaction():
    home = _home()
    home.mkdir(exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(home / "workspaces.sqlite3")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS leases (token TEXT, path TEXT, mode TEXT, owner TEXT, worker TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS reviews (path TEXT PRIMARY KEY, token TEXT, identity TEXT)")
        yield db


def _review(key, identity):
    token = uuid4().hex if identity else None
    with _transaction() as db:
        db.execute("DELETE FROM reviews WHERE path=?", (key,))
        if token:
            db.execute("INSERT INTO reviews VALUES (?,?,?)", (key, token, json.dumps(identity)))
    return token


def _consume(key, token, identity):
    with _transaction() as db:
        used = db.execute("DELETE FROM reviews WHERE path=? AND token=? AND identity=?",
                          (key, token, json.dumps(identity)))
        if not used.rowcount:
            raise ConflictError("审阅已失效或文件、分支已更新，请重新审阅差异。")


def _overlap(a, b):
    return a.is_relative_to(b) or b.is_relative_to(a)


def _active(db, paths):
    active = []
    for token, name, mode, owner, worker in db.execute("SELECT * FROM leases").fetchall():
        if worker_liveness(json.loads(worker)) is False:
            db.execute("DELETE FROM leases WHERE token=?", (token,))
        elif any(_overlap(Path(name), path) for path in paths):
            active.append({"path": name, "mode": mode, "owner": owner})
    return active


def _check(active, mode):
    for row in active:
        if mode != "read" or row["mode"] != "read":
            raise ConflictError(
                f"目录已被任务 {row['owner']} 占用（{row['mode']}）：{row['path']}。"
                "请等任务结束，或选择独立工作树。"
            )


@contextmanager
def lease(paths, mode, owner):
    """Atomically acquire all roots. Only read/read overlaps are permitted."""
    roots = {Path(p).resolve() for p in paths if p}
    if not roots:
        yield
        return
    token, worker = uuid4().hex, json.dumps(current_worker())
    with _transaction() as db:
        _check(_active(db, roots), mode)
        db.executemany("INSERT INTO leases VALUES(?,?,?,?,?)",
                       [(token, str(p), mode, owner, worker) for p in roots])
    try:
        yield
    finally:
        with _transaction() as db:
            db.execute("DELETE FROM leases WHERE token=?", (token,))


def _root(project):
    path = Path(project["workdir"])
    if not path.is_absolute() or not path.is_dir() or path.resolve() != path:
        raise ConflictError("项目根目录不存在或已重定向，请检查登记路径。")
    return path


def bind_project(project, workdir):
    if not project:
        return workdir
    root = _root(project)
    if project["mode"] == "worktree":
        return str(git.selected(root, workdir))
    if project["mode"] not in ("read", "write"):
        raise ValueError("未知的工作区权限。")
    if workdir is not None and (not isinstance(workdir, (str, Path)) or not Path(workdir).is_absolute()
                                or Path(workdir).resolve() != root):
        raise ConflictError("工作目录与登记项目不符，请选择项目根目录。")
    return str(root)


def effective_paths(workflow, directory):
    """Use the same precedence as dispatch. A CLI without a cwd inherits the worker's cwd."""
    paths = {Path(directory).resolve()} if directory else set()
    if workflow.get("format_version") == 3:
        for node in workflow["nodes"]:
            if node["type"] not in ("model", "tool"):
                continue
            value = _node_workdir(workflow, node["config"], {"workdir": directory})
            if value:
                paths.add(Path(value).resolve())
            elif node["type"] == "model":
                paths.add(Path.cwd().resolve())
    return paths


def _plan(project, workflow, workdir):
    directory = bind_project(project, workdir)
    paths = effective_paths(workflow, directory)
    writes = []
    if workflow.get("format_version") == 3:
        for node in workflow["nodes"]:
            if node["type"] not in ("tool", "model"):
                continue
            config = node["config"]
            settings = _capabilities(workflow, config)
            if node["type"] == "tool":
                # A verifier runs repository code, which may write even under a local-access preset.
                write = settings["tool_policy"]["workspace_write"] or config.get("tool_name") == "run_verifier"
            else:
                write = (settings["agy_cli"]["agy_mode"] != "plan"
                         or settings["codex_cli"]["sandbox_mode"] != "read-only")
            if write:
                writes.append(node["id"])
    if project and project["mode"] == "read" and writes:
        raise ConflictError(f"只读项目不能执行写入或验证命令节点 {', '.join(writes)}。"
                            "请选择只读流程，或先在项目设置中切换到独占写入或独立工作树。")
    mode = project["mode"] if project else "write" if writes else "read"
    return directory, paths, mode, bool(writes)


def preflight(project, workflow, workdir=None, *, session=None):
    directory, paths, mode, writes = _plan(project, workflow, workdir)
    active = []
    if paths:
        with _transaction() as db:
            active = _active(db, paths)
        _check(active, mode)
    details = {"directories": sorted(str(p) for p in paths)}
    if not directory and len(paths) == 1:
        directory = details["directories"][0]
    if directory:
        state = git.snapshot(Path(directory))
        previous = (session or {}).get("metadata", {}).get("git_baseline")
        details = {**git.public_snapshot(state), "changed": bool(previous and previous != state)}
        if details["changed"] and project:
            details["previous"] = git.public_snapshot(previous)
            details["review_id"] = _review("session:" + session["session_id"],
                                           [directory, session["revision"], state])
    return dict(workdir=directory, mode=mode, requires_write=writes, active=active, **details)


@contextmanager
def run_scope(store, record, *, rejecting=False):
    from .projects import project_for_run, validate_scope
    # Rejecting a gate only records the decision. It cannot launch downstream nodes.
    if rejecting:
        yield
        return
    metadata, workflow = record["metadata"], record["workflow_snapshot"]
    project = project_for_run(store, metadata.get("project_id"))
    validate_scope(store, project, workflow, metadata)
    if not project and metadata.get("workspace_managed"):
        raise ConflictError("项目记录已不可用，不能绕过原项目的权限继续执行。")
    if workflow.get("format_version") != 3:
        # Legacy model cards can override the directory. Guard actual resolved settings in executor.
        yield
        return
    directory, paths, mode, _ = _plan(project, workflow, metadata.get("workdir"))
    checkpoint = record.get("checkpoint") or {}
    if project and checkpoint and checkpoint.get("workdir") != directory:
        raise ConflictError("检查点工作目录与当前项目不符，请检查项目设置。")
    with lease(paths, mode, record["session_id"]):
        if project:
            if bind_project(project, directory) != metadata.get("workdir"):
                raise ConflictError("工作目录已变更，无法在当前项目继续执行。")
            state = git.snapshot(Path(directory))
            previous = metadata.get("git_baseline")
            if previous and state != previous:
                raise ConflictError("工作区 Git 基线已变更。请在项目中心核对分支、提交和文件变化，"
                                    "确认新基线后再继续或重试。")
            metadata.update(workspace_managed=True, workspace_mode=mode, git_baseline=state)
        yield


def refresh_baseline(record):
    metadata = record["metadata"]
    if metadata.get("workspace_managed"):
        metadata["git_baseline"] = git.snapshot(Path(metadata["workdir"]))


def legacy_scope(workspaces, owner):
    roots, write = set(), False
    for config in workspaces.values():
        roots.add(Path(config.get("workdir") or ".").resolve())
        for extra in config.get("extra_dirs") or []:
            roots.add((Path(config.get("workdir") or ".") / extra).resolve())
        write |= (config.get("sandbox_mode") != "read-only" or config.get("agy_mode") != "plan"
                  or any(config.get(key) for key in ("enable_plugins_and_skills", "extra_cli_config",
                                                      "codex_profile", "codex_trust")))
    return lease(roots, "write" if write else "read", owner)


def _backup(root, files):
    if not files or (root / ".git").exists():
        raise ValueError("请在非 Git 项目中先指定需要备份的文件。")
    sources = []
    for name in files:
        rel = Path(name)
        source = root / rel
        if (rel.anchor or ".." in rel.parts or ":" in name or ".git" in [p.lower() for p in rel.parts]
                or not source.is_file() or source.resolve() != source):
            raise ValueError(f"仅能备份项目内的普通文件，不能备份链接或目录：{name}")
        sources.append((source, rel))
    folder = _home() / "backups" / uuid4().hex
    if folder.resolve() != folder or folder.is_relative_to(root):
        raise ValueError("备份目录必须位于项目外且不能被重定向。")
    folder.mkdir(mode=0o700, parents=True)
    for source, rel in sources:
        (folder / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, folder / rel)
    return str(folder)


def _acknowledge(project, data, store):
    session_id = data.get("session_id")
    record = store.get_v3_session(session_id) if isinstance(session_id, str) and store else None
    if (not record or record["metadata"].get("project_id") != project["id"]
            or not record["metadata"].get("git_baseline") or record["status"] in {"running", "cancelled"}):
        raise ConflictError("当前会话无法确认此项目的 Git 基线。")
    directory = bind_project(project, record["metadata"]["workdir"])
    with lease([directory], "read", "基线确认"):
        refresh_baseline(record)
        _consume("session:" + session_id, data.get("review_id"),
                 [directory, record["revision"], record["metadata"]["git_baseline"]])
        store.update_v3_session(record, expected_revision=record["revision"])
    return {"session_id": session_id, **git.public_snapshot(record["metadata"]["git_baseline"])}


def workspace_action(project, data, *, store=None):
    if not project or not isinstance(data, dict):
        raise ValueError("请先登记并选择项目。")
    action, root = data.get("action", "status"), _root(project)
    if action in ("acknowledge", "merge", "backup") and data.get("confirm") is not True:
        raise ValueError("该操作需要用户明确确认。")
    if action == "acknowledge":
        return _acknowledge(project, data, store)
    if action == "status":
        state = git.snapshot(root)
        trees = git.worktrees(root) if state["git"] else []
        with _transaction() as db:
            active = _active(db, [root, *(Path(row["path"]) for row in trees)])
        return dict(workdir=str(root), worktrees=trees, active=active, **git.public_snapshot(state))
    if action == "backup":
        with lease([root], "read", "文件备份"):
            return {"backup_dir": _backup(root, project.get("backups"))}
    if action not in ("create", "review", "merge"):
        raise ValueError("未知的工作区操作。")
    if action != "review" and project["mode"] != "worktree":
        raise ConflictError("请先将项目设置为独立工作树模式。")
    if action == "create":
        name = data.get("name")
        with lease([root, git.target(root, name)], "write", "创建工作树"):
            return {"worktree": git.create(root, name)}
    path = git.selected(root, data.get("worktree"))
    with lease([root, path], "read" if action == "review" else "write", "工作树审阅或合入"):
        git.selected(root, path)
        identity, result = git.review(root, path)
        if action == "review":
            result["review_id"] = _review(str(path), identity if result["can_merge"] else None)
            return result
        if not result["can_merge"]:
            raise ConflictError(result["reason"])
        _consume(str(path), data.get("review_id"), identity)
        git.merge(root, identity)
        return {"merged": True, **git.public_snapshot(git.snapshot(root))}
