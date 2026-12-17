"""Create local AgentBridge Workbench source and portable Windows ZIPs.

Run with Python 3.12+ from a trusted checkout. Only the Python runtime is
downloaded, and only for a Windows build without an existing archive. Use
--offline for an entirely local build. Neither target copies user state.
"""

from __future__ import annotations

import argparse
import hashlib
import io
from pathlib import Path
import re
import shutil
import tempfile
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "data" / "release"
APP = "AgentBridgeWorkbench"
PY_VERSION = "3.13.17"
ARCHIVE = f"python-{PY_VERSION}-embed-amd64.zip"
CACHE = OUTPUT / "cache" / ARCHIVE
PY_URL = f"https://www.python.org/ftp/python/{PY_VERSION}/{ARCHIVE}"
# Windows embeddable package (64-bit), https://www.python.org/downloads/release/python-31317/
PY_SHA256 = "9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38"

# Keep this list explicit. In particular, do not add root-level wildcards or
# walk data/, home directories, node_modules/, or other local build outputs.
COMMON = """
README.md USER_GUIDE.md THIRD_PARTY_NOTICES.md
run_workbench.py launch_workbench_app.py mcp_server.py run_flow.py
assets/agentbridge.ico integrations/agentbridge-workbench-skill/SKILL.md
frontend/dist/favicon.ico frontend/dist/favicon.svg
mcp_app/codex_panel.html mcp_app/manuscript_preview_app.html
mcp_app/redline_review_app.html mcp_app/workbench_app.html
redline_review/README.md redline_review/__init__.py redline_review/diff_engine.py
redline_review/formatter.py redline_review/paper_bridge.py redline_review/parser.py
redline_review/store.py
scripts/audit_antigravity_transcripts.py scripts/history_antigravity.py
scripts/history_codex.py scripts/history_store.py scripts/history_sync.py scripts/history_sources.py
scripts/history_watch.py scripts/paper_revision_tx.py scripts/register_paper_flow.py
templates/engineering_build_astra_first_flow.json templates/neon_understand_dispatch_flow.json
templates/paper_iterative_revision_flow.json templates/paper_style_profile_flow.json
templates/research_project_dual_audit_flow.json
workbench/__init__.py workbench/adapters.py workbench/background.py workbench/codex_panel.py
workbench/delegation.py workbench/executor.py workbench/graph.py workbench/history_api.py workbench/history_bridge.py
workbench/history_queries.py workbench/history_reader.py workbench/manuscript_preview.py
workbench/history_links.py workbench/history_center.py workbench/history_state.py
workbench/memory_context.py workbench/models.py workbench/network_recovery.py
workbench/paper_style_profile.py workbench/paper_style_sources.py workbench/project_memory.py
workbench/proxy_route.py workbench/registry_sync.py workbench/server.py workbench/session_runtime.py
workbench/projects.py workbench/project_api.py workbench/project_handoff.py workbench/project_resume.py
workbench/workspace_git.py workbench/workspace_guard.py workbench/context_notes.py workbench/context_rank.py
workbench/setup_api.py workbench/storage.py workbench/task_control.py workbench/telemetry.py
workbench/tool_plugins.py workbench/worker.py workbench/workflow_requests.py workbench/workflow_v3.py
""".split()

SOURCE = """
start_workbench.sh scripts/history_viewer.py tools/write_notices.py
tools/package_workbench.py tools/check_release.py
frontend/index.html frontend/package.json frontend/package-lock.json frontend/vite.config.js
frontend/public/favicon.ico frontend/public/favicon.svg
frontend/src/api.js frontend/src/App.jsx frontend/src/BrandMark.jsx frontend/src/FlowEditor.jsx
frontend/src/editorDraft.js frontend/src/useLiveRefresh.js
frontend/src/navigation.css frontend/src/panels.css frontend/src/models.css
frontend/src/chat.css frontend/src/motion.css frontend/src/canvas.css
frontend/src/FlowLibrary.jsx frontend/src/FlowMonitorPanel.jsx frontend/src/GuidePanel.jsx
frontend/src/GuideDemo.jsx frontend/src/guideTopics.js frontend/src/guide.css
frontend/src/history.css frontend/src/HistoryLibrary.jsx frontend/src/main.jsx
frontend/src/MemoryCenter.jsx frontend/src/memory-center.css
frontend/src/ModelLibrary.jsx frontend/src/RegistryPanel.jsx frontend/src/RunFlowPicker.jsx
frontend/src/RunSafety.jsx frontend/src/run-safety.css
frontend/src/runtimeDisplay.jsx frontend/src/SessionHandoff.jsx frontend/src/styles.css
frontend/src/SetupWizard.jsx frontend/src/setup.css
frontend/src/ProjectCenter.jsx frontend/src/ProjectHandoff.jsx frontend/src/ProjectContext.jsx frontend/src/ProjectWorkspace.jsx frontend/src/projects.css
frontend/src/task-center.css frontend/src/TaskCenter.jsx frontend/src/ThemeToggle.jsx
frontend/src/UsageMonitor.jsx frontend/src/V3Controls.jsx frontend/src/v3Options.jsx
frontend/src/V3Sessions.jsx frontend/src/TaskReuse.jsx frontend/src/WorkflowTransfer.jsx
""".split()


def read_source(name: str) -> bytes:
    path = ROOT / name
    if not path.is_file() or path.resolve() != path or path.is_symlink():
        raise ValueError(f"Expected a regular file in the checkout: {name}")
    content = path.read_bytes()
    if path.suffix != ".ico":
        text = content.decode("utf-8-sig")
        if re.search(r"(?i)(?<![a-z])(?:[a-z]:[\\/]+users[\\/]+administrator\b|"
                     r"[a-z]:[\\/]+(?:AI|CodexData|vscode项目|研究)[\\/]+|"
                     r"sk-[a-zA-Z0-9_-]{32,}|-----BEGIN [A-Z ]*PRIVATE KEY-----)", text):
            raise ValueError(f"Review potentially private data in {name} before packaging")
    return content


def frontend() -> dict[str, bytes]:
    """Include only Vite chunks referenced from the built entry page or its imports."""
    files = {}
    pending = {"frontend/dist/index.html"}
    chunk = re.compile(rb'[\w-]+-[\w-]{8}\.(?:css|js)\b')
    while pending:
        name = pending.pop()
        content = files[name] = read_source(name)
        for match in chunk.findall(content):
            reference = "frontend/dist/assets/" + match.decode("ascii")
            if reference not in files:
                pending.add(reference)
    if not all(any(name.endswith(ext) for name in files) for ext in (".js", ".css")):
        raise ValueError("Missing built frontend assets; rebuild frontend/dist first")
    return files


def verified_python(path: Path) -> bytes:
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != PY_SHA256:
        raise ValueError(f"Python runtime SHA-256 mismatch. Check {path} against {PY_URL}")
    return data


def runtime_files(path: Path, *, offline: bool = True, timeout: float = 120) -> dict[str, bytes]:
    """Keep the complete, unmodified official runtime, including LICENSE.txt."""
    if not path.exists():
        if offline or path != CACHE:
            raise ValueError(f"Missing {path}. Supply --python-archive or cache {PY_URL} first.")
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
            download = Path(tmp) / ARCHIVE
            with urllib.request.urlopen(PY_URL, timeout=timeout) as response, download.open("wb") as out:
                shutil.copyfileobj(response, out)
            verified_python(download)
            download.replace(path)
    with zipfile.ZipFile(io.BytesIO(verified_python(path))) as runtime:
        return {"runtime/" + name: runtime.read(name) for name in runtime.namelist()}


def launcher(windows: bool) -> bytes:
    if windows:
        command = r'".\runtime\python.exe" -I -B -X utf8 ".\run_workbench.py" %*'
    else:
        command = r"""python.exe -I -B -c "import sys; sys.exit(sys.version_info < (3, 12))" >nul 2>&1
if not errorlevel 1 (
  python.exe -I -B -X utf8 ".\run_workbench.py" %*
) else (
  py.exe -3 -I -B -c "import sys; sys.exit(sys.version_info < (3, 12))" >nul 2>&1
  if errorlevel 1 (
    echo Install Python 3.12 or later and add python.exe or py.exe to PATH.
    popd
    pause
    exit /b 1
  )
  py.exe -3 -I -B -X utf8 ".\run_workbench.py" %*
)"""
    script = f"""@echo off
setlocal DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
{command}
set "rc=%errorlevel%"
popd
if not "%rc%"=="0" pause
exit /b %rc%
"""
    return script.replace("\n", "\r\n").encode("ascii")


def payload(windows: bool, python_archive: Path = CACHE, **options) -> dict[str, bytes]:
    files = {name: read_source(name) for name in COMMON}
    files.update(frontend())
    files["Start-AgentBridge.cmd"] = launcher(windows)
    if windows:
        files.update(runtime_files(python_archive, **options))
    else:
        files.update({name: read_source(name) for name in SOURCE})
        files["start_workbench.sh"] = files["start_workbench.sh"].replace(b"\r\n", b"\n")
    return files


def write_package(path: Path, files: dict[str, bytes]) -> None:
    """Use fixed timestamps and modes, and replace a previous ZIP only on success."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        target = Path(tmp) / path.name
        with zipfile.ZipFile(target, "w") as bundle:
            for name, data in sorted(files.items()):
                info = zipfile.ZipInfo(f"{APP}/{name}")
                info.create_system = 3
                info.external_attr = (0o100755 if name.endswith(".sh") else 0o100644) << 16
                bundle.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED)
        target.replace(path)
    print(f"{path} ({len(files)} files, {path.stat().st_size:,} bytes)")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True, help="e.g. 0.8.0-rc.3")
    parser.add_argument("--target", choices=("all", "source", "windows"), default="all")
    parser.add_argument("--output-dir", type=Path, default=OUTPUT)
    parser.add_argument("--python-archive", type=Path, default=CACHE)
    parser.add_argument("--offline", action="store_true", help="never download the Python runtime")
    parser.add_argument("--download-timeout", type=float, default=120, help="socket timeout in seconds (120)")
    args = parser.parse_args()
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:-[A-Za-z0-9]+(?:[.-][A-Za-z0-9]+)*)?", args.version, re.ASCII):
        parser.error("Use a version such as 0.8.0 or 0.8.0-rc.3")
    for target in ("source", "windows"):
        if args.target in (target, "all"):
            suffix = "windows-x64" if target == "windows" else target
            path = args.output_dir / f"{APP}-{args.version}-{suffix}.zip"
            files = payload(target == "windows", args.python_archive,
                            offline=args.offline, timeout=args.download_timeout)
            write_package(path, files)


if __name__ == "__main__":
    main()
