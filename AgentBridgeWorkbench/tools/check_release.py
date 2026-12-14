"""Check local release ZIPs against this checkout, then run isolated offline probes.

For Windows ZIPs, supply the verified Python archive in data/release/cache/
or use --python-archive. No network downloads, browser, model calls, user
configuration changes or installed third-party packages are needed.
"""

from __future__ import annotations

import argparse
from contextlib import closing
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import tomllib
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from package_workbench import APP, CACHE, OUTPUT, PY_VERSION, payload


def require(condition, message: str) -> None:
    if not condition:
        raise ValueError(message)


def unpack(path: Path, directory: Path, windows: bool, python_archive: Path) -> Path:
    """Write only byte-identical, allowlisted files into a new temporary directory."""
    expected = payload(windows, python_archive)
    with zipfile.ZipFile(path) as bundle:
        names = bundle.namelist()
        require(len(names) == len(expected) and set(names) == {f"{APP}/{f}" for f in expected},
                "Unexpected, duplicate or missing files; rebuild from the same checkout")
        for name, trusted in expected.items():
            info = bundle.getinfo(f"{APP}/{name}")
            mode = 0o100755 if name.endswith(".sh") else 0o100644
            require(info.external_attr >> 16 == mode and info.file_size == len(trusted)
                    and bundle.read(info) == trusted, f"Release file mismatch: {name}")
            target = directory / APP / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(trusted)
    return directory / APP


def probe_environment(tmp: Path, executable: Path) -> dict[str, str]:
    """Keep the verifier independent of real user homes, CLI paths and API keys."""
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "COMSPEC", "PATHEXT", "LANG", "LC_ALL")
           if k in os.environ}
    path = [str(executable.parent)]
    if os.name == "nt":
        path.append(str(Path(os.environ["SystemRoot"]) / "System32"))
    else:
        path.append(os.defpath)
    env["PATH"] = os.pathsep.join(path)
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "TMPDIR"):
        env[key] = str(tmp)
    env["AGENTBRIDGE_REGISTRY"] = str(tmp / "registry.json")
    return env


SQLITE_PROBE = """
import json, sqlite3, sys, tomllib
from pathlib import Path
assert sys.flags.isolated and sys.dont_write_bytecode
if sys.argv[1] != 'source':
    assert sys.version.split()[0] == sys.argv[1]
    assert all(Path(p).is_relative_to(Path(sys.executable).parent) for p in sys.path)
connection = sqlite3.connect(':memory:')
connection.execute("CREATE VIRTUAL TABLE history USING fts5(body, tokenize='trigram')")
connection.execute("INSERT INTO history VALUES ('本地历史检索')")
assert connection.execute("SELECT count(*) FROM history WHERE history MATCH '历史检索'").fetchone() == (1,)
connection.close()
root = Path(sys.argv[3])
sys.path.insert(0, str(root))
from scripts import history_sync
from launch_workbench_app import _resolve_python
from workbench.setup_api import client_config
assert Path(_resolve_python()) == Path(sys.argv[4])
db, registry = root.parent / "MCP 独立.sqlite3", root.parent / "registry.json"
settings = client_config(db, registry)
codex = tomllib.loads(settings["codex"])["mcp_servers"]["agentbridge_workbench"]
agy = json.loads(settings["antigravity"])["mcpServers"]["agentbridge-workbench"]
assert codex == agy
assert Path(codex["command"]) == Path(sys.argv[4])
Path(sys.argv[2]).write_text(sqlite3.sqlite_version, encoding='ascii')
"""


def probe_mcp(command, root, tmp, run) -> None:
    db = tmp / "MCP 独立.sqlite3"
    messages = [
        {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18",
         "clientInfo": {"name": "Codex local-release-check", "version": "1"}, "capabilities": {}}},
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/list"},
        {"id": 3, "method": "tools/call", "params": {"name": "list_flows", "arguments": {}}},
        {"id": 4, "method": "tools/call", "params": {"name": "get_project_context", "arguments": {"workdir": str(tmp)}}},
    ]
    request = "".join(json.dumps({"jsonrpc": "2.0", **m}) + "\n" for m in messages)
    result = run([*command, root / "mcp_server.py", "--db", db, "--registry", tmp / "registry.json"],
                 input=request.encode())
    responses = [json.loads(line) for line in result.stdout.splitlines()]
    require([m.get("id") for m in responses] == [1, 2, 3, 4] and all("result" in m for m in responses),
            "MCP initialization or JSON-RPC failed")
    require(any(t["name"] == "list_flows" for t in responses[1]["result"]["tools"]), "MCP tool missing")
    content = responses[2]["result"]
    require(not content.get("isError") and isinstance(content["structuredContent"]["flows"], list),
            "MCP list_flows failed")
    context = responses[3]["result"]["structuredContent"]
    require(any(t["name"] == "get_project_context" for t in responses[1]["result"]["tools"])
            and context.get("status") == "no_index" and context.get("source") == "antigravity",
            "MCP project context must use only the supplied workbench")
    require(db.is_file() and db.stat().st_size > 0, "MCP did not use the requested --db")


def check_setup(data, python, root, db, registry) -> None:
    history = data["history"]
    require(data["first_run"] is True and history["enabled"] is False
            and history["memory_enabled"] is False and data["proxy"]["enabled"] is False,
            "Unexpected startup defaults for history, memory or proxy protection")
    codex = tomllib.loads(data["mcp"]["codex"])["mcp_servers"]["agentbridge_workbench"]
    agy = json.loads(data["mcp"]["antigravity"])["mcpServers"]["agentbridge-workbench"]
    args = ["-I", "-B", str(root / "mcp_server.py"), "--db", str(db), "--registry", registry]
    require(codex == agy and Path(codex["command"]) == python and codex["args"] == args,
            "Setup generated incorrect MCP executable, script, database or registry paths")


def probe_worker(python, root, tmp, run) -> None:
    # Use the worker's normal stdio protocol. An unbound project must fail
    # preflight, which tests the isolated startup without executing any flow.
    request = {"db": str(tmp / "后台.sqlite3"), "registry": str(tmp / "registry.json"),
               "revision": None, "generation": 0, "operation": "start",
               "args": {"flow_ref": None, "project_id": "release-probe", "user_input": "test"}}
    result = run([python, "-I", "-B", root / "workbench" / "background.py"],
                 input=(json.dumps(request) + "\n").encode(), expected=1)
    reply = json.loads(result.stdout)
    require(reply.get("type") == "KeyError" and "release-probe" in reply.get("error", ""),
            "Worker did not reach local project validation")


def probe_server(command, root, tmp, timeout, options) -> None:
    db = tmp / "工作台 独立.sqlite3"
    args = [*command, root / "run_workbench.py", "--no-browser", "--host", "127.0.0.1",
            "--port", "0", "--db", db]
    log = tmp / "startup.log"
    with log.open("wb") as out, subprocess.Popen(
        args, stdin=subprocess.DEVNULL, stdout=out, stderr=out, **options,
    ) as server:
        try:
            deadline = time.monotonic() + timeout
            while not (match := re.search(rb"http://127\.0\.0\.1:(\d+)/", log.read_bytes())):
                if server.poll() is not None:
                    raise RuntimeError(log.read_text(encoding="utf-8", errors="replace"))
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Server startup exceeded --timeout={timeout}s")
                time.sleep(0.05)

            def get(path):
                conn = http.client.HTTPConnection("127.0.0.1", int(match[1]), timeout=timeout)
                try:
                    conn.request("GET", path)
                    response = conn.getresponse()
                    require(response.status == 200, f"GET {path} returned {response.status}")
                    return response.read()
                finally:
                    conn.close()

            require(json.loads(get("/api/health")).get("ok"), "Health check failed")
            check_setup(json.loads(get("/api/setup")), command[0], root, db,
                        options["env"]["AGENTBRIDGE_REGISTRY"])
            catalog = json.loads(get("/api/projects"))
            require(not catalog["projects"] and catalog["flows"], "Invalid first-run project catalog")
            require(json.loads(get("/api/tools"))["settings"]["verification_mode"] == "demo",
                    "Fresh installation must not run local tests automatically")

            def project_post(route, data):
                with closing(http.client.HTTPConnection("127.0.0.1", int(match[1]), timeout=timeout)) as client:
                    client.request("POST", "/api/projects" + route, json.dumps(data), {"Content-Type": "application/json"})
                    reply = client.getresponse()
                    body = json.load(reply)
                    require(reply.status == 200, f"Project smoke probe {route} failed: {body}")
                    return body

            project = project_post("", dict(id="empty", name="Offline test", workdir=str(tmp), goal="Offline goal"))
            require(project["project"]["mode"] == "read", "New projects should default to read-only")
            context = project_post("/empty/context", dict(action="preview", query="Offline"))
            request = dict(target="Workbench", context_selection=context["selection"])
            preview = project_post("/empty/handoff", dict(request, action="preview"))
            packet = project_post("/empty/handoff", dict(request, action="create", preview_id=preview["preview_id"]))
            require(packet["thread_id"] == json.loads(get("/api/projects/empty"))["threads"][0]["thread_id"],
                    "Shared handoff unavailable")
            for action, status in (("list", 404), ("notes", 200)):
                port = int(match[1])
                with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)) as client:
                    client.request("POST", "/api/history/center", json.dumps(dict(action=action)), {
                        "Content-Type": "application/json", "X-AgentBridge-History": "1",
                        "Origin": f"http://127.0.0.1:{port}"})
                    reply = client.getresponse()
                    body = json.load(reply)
                    require(reply.status == status, f"Unexpected memory center status: {reply.status}")
                    if action == "notes":
                        require(body["items"][0]["text"] == "Offline goal", "Missing local project memory")
            dist = root / "frontend" / "dist"
            require(any((dist / "assets").glob("MemoryCenter-*.js")), "Missing memory center assets")
            require(get("/") == (dist / "index.html").read_bytes(), "Wrong frontend")
            for asset in (dist / "assets").iterdir():
                require(get("/assets/" + asset.name) == asset.read_bytes(), "Broken frontend asset")
            require(db.is_file() and db.stat().st_size > 0, "Server did not use the requested --db")
        finally:
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    server.kill()
                    raise


def smoke_test(root: Path, windows: bool, timeout: float) -> None:
    tmp = root.parent
    python = (root / "runtime" / "python.exe") if windows else Path(sys.executable)
    flags = ["-I", "-B", "-X", "utf8"]
    options = {"cwd": tmp, "env": probe_environment(tmp, python)}
    if os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NO_WINDOW

    def run(args, input=b"", cwd=tmp, expected=0):
        result = subprocess.run(args, input=input, capture_output=True, timeout=timeout,
                                **{**options, "cwd": cwd})
        if result.returncode != expected:
            raise RuntimeError(f"{args[0]} exited {result.returncode}: " +
                               result.stderr.decode("utf-8", errors="replace"))
        return result

    for exe in ([python, python.with_name("pythonw.exe")] if windows else [python]):
        marker = tmp / (exe.name + ".sqlite-version")
        run([exe, *flags, "-c", SQLITE_PROBE, PY_VERSION if windows else "source", marker, root, python])
        require(marker.is_file(), f"SQLite probe failed under {exe.name}")
        print(f"  {exe.name}: isolated, SQLite {marker.read_text('ascii')}, FTS5 trigram OK")

    if os.name == "nt":
        run([os.environ["COMSPEC"], "/d", "/c", "Start-AgentBridge.cmd", "--help"], cwd=root)
    else:
        run(["/bin/sh", root / "start_workbench.sh", "--help"])
    command = [python, *flags]
    run([*command, root / "run_flow.py", "--help"])
    probe_mcp([python, "-I", "-B"], root, tmp, run)
    probe_worker(python, root, tmp, run)
    probe_server(command, root, tmp, timeout, options)
    require(not (root / "workbench.sqlite3").exists(), "Unexpected default database")
    print("  launcher, worker, run_flow, setup defaults + snippets, MCP stdio, explicit --db, projects, context, handoff, HTTP loopback and frontend assets OK")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archives", nargs="+", type=Path)
    parser.add_argument("--python-archive", type=Path, default=CACHE)
    parser.add_argument("--static-only", action="store_true", help="verify contents without running the app")
    parser.add_argument("--timeout", type=float, default=60, help="per-probe timeout in seconds (60)")
    args = parser.parse_args()
    OUTPUT.mkdir(parents=True, exist_ok=True)
    for path in args.archives:
        windows = path.name.endswith("-windows-x64.zip")
        if not windows and not path.name.endswith("-source.zip"):
            parser.error("Expected a -windows-x64.zip or -source.zip archive")
        if windows and os.name != "nt" and not args.static_only:
            parser.error("Windows runtime probes require Windows; use --static-only on other hosts")
        with tempfile.TemporaryDirectory(dir=OUTPUT, prefix="中文 离线验证 ") as tmp:
            root = unpack(path, Path(tmp), windows, args.python_archive)
            print(f"{path.name}: contents OK", flush=True)
            if not args.static_only:
                smoke_test(root, windows, args.timeout)


if __name__ == "__main__":
    main()
