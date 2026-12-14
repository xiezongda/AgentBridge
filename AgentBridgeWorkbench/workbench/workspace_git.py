"""Local-only Git inspection and explicit, fast-forward-only worktree integration."""

import os
from pathlib import Path
import re
import subprocess

from .storage import ConflictError


def _git(root, *args, check=True):
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1")
    # Hooks must not run on behalf of a project selected in the UI.
    command = ["git", "--no-pager", "-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false",
               "-c", "core.quotepath=false", "-c", "submodule.recurse=false", *args]
    try:
        proc = subprocess.run(command, cwd=root, env=env, capture_output=True, stdin=subprocess.DEVNULL)
    except OSError as exc:
        raise ValueError(f"无法在项目目录运行 Git：{exc}") from None
    if check and proc.returncode:
        error = proc.stderr.decode("utf-8", "replace").strip()
        raise ConflictError(f"Git {args[0]} 失败：{error or proc.returncode}")
    return proc.stdout.decode("utf-8", "replace") if not proc.returncode else None


def snapshot(root):
    """Compare dirty paths too. HEAD alone misses edits between approval and resume."""
    if not (root / ".git").exists():
        return {"git": False, "branch": "", "head": "", "changes": []}
    branch = (_git(root, "symbolic-ref", "--quiet", "--short", "HEAD", check=False) or "").strip()
    head = (_git(root, "rev-parse", "--verify", "HEAD", check=False) or "").strip()
    status = _git(root, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all")
    changes = [line for line in status.split("\0") if line]
    stamps = []
    for change in changes:
        try:
            info = (root / change[3:]).lstat()
            stamps.append([info.st_ino, info.st_size, info.st_mtime_ns])
        except FileNotFoundError:
            stamps.append(None)
    staged = _git(root, "diff", "--cached", "--raw", "--no-abbrev", "--no-ext-diff", "--no-textconv") if changes else ""
    return {"git": True, "branch": branch, "head": head, "changes": changes, "stamps": stamps, "staged": staged}


def public_snapshot(state):
    return {key: state[key] for key in ("git", "branch", "head", "changes")}


def target(root, name):
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", name):
        raise ValueError("工作树名称请使用字母、数字、连字符或下划线，并以字母或数字开头。")
    # The profile's .codex folder itself can be a junction to a separate data drive.
    # Only trust that root. A link farther down must never redirect an added checkout.
    path = (Path.home() / ".codex").resolve() / "worktrees" / name / root.name
    if path.resolve() != path or root == path or root in path.parents or path in root.parents:
        raise ValueError("工作树必须位于独立目录且不能通过链接重定向。")
    return path


def worktrees(root):
    """Only list this repository's linked branches at the managed path."""
    raw = _git(root, "worktree", "list", "--porcelain", "-z")
    result = []
    for block in raw.split("\0\0"):
        fields = dict(line.split(" ", 1) for line in block.split("\0") if " " in line)
        ref = fields.get("branch", "")
        if not ref.startswith("refs/heads/codex/") or "prunable" in fields:
            continue
        name = ref.removeprefix("refs/heads/codex/")
        try:
            path = target(root, name)
        except ValueError:
            continue
        if path.is_dir() and Path(fields["worktree"]).resolve() == path:
            result.append({"path": str(path), "branch": f"codex/{name}", "head": fields["HEAD"]})
    return result


def selected(root, worktree):
    if isinstance(worktree, (str, Path)) and Path(worktree).is_absolute() and (root / ".git").exists():
        path = Path(worktree).resolve()
        for row in worktrees(root):
            if path == Path(row["path"]):
                # A replaced directory must not impersonate a previously registered tree.
                base = _git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
                common = _git(path, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
                if Path(common).resolve() == Path(base).resolve() and (path / ".git").is_file():
                    return path
    raise ValueError("请先为该项目创建并选择受管 Git 工作树，不能直接操作主目录。")


def _clean_reason(root, state):
    if not state["git"] or not state["head"] or not state["branch"]:
        return "请先在 Git 项目根目录选择有提交的分支。"
    if state["changes"]:
        return "有未提交、未跟踪或冲突文件，请在对应目录检查处理后再试。"
    gitdir = Path(_git(root, "rev-parse", "--absolute-git-dir").strip())
    if any((gitdir / name).exists() for name in (
        "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer", "BISECT_LOG",
    )):
        return "Git 操作尚未完成，请先处理合并、变基或冲突。"
    return ""


def create(root, name):
    path = target(root, name)
    if reason := _clean_reason(root, snapshot(root)):
        raise ConflictError(reason)
    if path.exists():
        raise ConflictError("工作树目标目录已经存在，请换一个名称。")
    logical = Path.home() / ".codex" / "worktrees" / name / root.name
    _git(root, "worktree", "add", "-b", f"codex/{name}", str(logical), "HEAD")
    selected(root, path)
    return next(item for item in worktrees(root) if Path(item["path"]) == path)


def review(root, path):
    base, other = snapshot(root), snapshot(path)
    reason = _clean_reason(root, base) or _clean_reason(path, other)
    diff, commits = "", []
    if base["head"] and other["head"]:
        a, b = base["head"], other["head"]
        if not reason and a == b:
            reason = "工作树没有可合入的新提交。"
        if not reason and _git(root, "merge-base", "--is-ancestor", a, b, check=False) is None:
            reason = "分支已分叉或落后，无法快进合入。请在工作树中手动处理冲突后重新审阅。"
        commits = _git(root, "log", "--format=%h %s", f"{a}..{b}").splitlines()
        diff = _git(root, "diff", "--no-ext-diff", "--no-textconv", "--stat", "--patch", a, b)
        if other["changes"]:
            diff += "\n工作树未提交的修改（未跟踪文件只列路径）\n" + "\n".join(other["changes"]) + "\n"
            diff += _git(path, "diff", "--no-ext-diff", "--no-textconv", b)
    identity = [str(root), base["branch"], base["head"], str(path), other["branch"], other["head"]]
    return identity, {"diff": diff, "commits": commits, "can_merge": not reason, "reason": reason}


def merge(root, identity):
    # Never create a merge commit, stash local work, overwrite ignored files or auto-resolve conflicts.
    _git(root, "merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", identity[-1])
