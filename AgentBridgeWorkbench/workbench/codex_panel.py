"""Loopback host for the two paper views in Codex's built-in browser."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
from threading import Thread


_PANEL_HTML = Path(__file__).resolve().parents[1] / "mcp_app" / "codex_panel.html"
_TOOLS = {
    "/api/review": frozenset({
        "app_read_redline_review", "app_import_redline_review", "app_save_redline_state",
        "app_list_redline_paper_sessions", "app_import_redline_paper_session", "export_redline_feedback",
    }),
    "/api/manuscript": frozenset({"app_read_manuscript_preview", "app_export_manuscript_preview"}),
}


class CodexPanelServer(ThreadingHTTPServer):
    """One local listener per MCP process. Each URL keeps its own launch parameters."""

    def __init__(self, *, review_html, manuscript_html, call, projects):
        self.pages = {
            "/": lambda: _PANEL_HTML.read_text(encoding="utf-8"),
            "/review": review_html,
            "/manuscript": manuscript_html,
        }
        self.call = call
        self.projects = projects
        self.launches = {}
        super().__init__(("127.0.0.1", 0), _Handler)
        self.host = f"127.0.0.1:{self.server_port}"
        self.origin = "http://" + self.host
        self.worker = Thread(target=self.serve_forever, name="codex-paper-panel", daemon=True)
        self.worker.start()

    def open(self, tab, *, session_id=None, workdir=None, mode="full"):
        launch = {"tab": tab, "review": {}, "manuscript": {"mode": mode}}
        if session_id:
            launch["review"]["session_id"] = session_id
        if workdir:
            launch["manuscript"]["workdir"] = str(Path(workdir).expanduser().resolve())
        token = secrets.token_urlsafe(24)
        self.launches[token] = launch
        # Fragments stay out of HTTP request lines, server logs and referrers.
        return f"{self.origin}/#{token}"

    def close(self):
        self.shutdown()
        self.server_close()
        self.worker.join()
        self.launches.clear()

    def dispatch(self, path, launch, params):
        if path == "/api/init":
            return launch
        name = params.get("name")
        if not isinstance(name, str) or name not in _TOOLS.get(path, ()):
            raise PermissionError("此面板不支持该操作。")
        args = params.get("arguments", {})
        if not isinstance(args, dict):
            raise ValueError("工具参数须为对象。")
        if name == "app_export_manuscript_preview" and not args.get("workdir"):
            raise PermissionError("请先选择论文项目。")
        if path == "/api/manuscript" and args.get("workdir"):
            # Compare against trusted canonical paths before touching a browser-supplied path.
            selected = args["workdir"]
            if selected != launch["manuscript"].get("workdir") and not any(
                selected == project["workdir"] for project in self.projects()
            ):
                raise PermissionError("请在 Codex 中指定论文目录后重新打开面板。")
        result = self.call({"name": name, "arguments": args})
        payload = result["structuredContent"]
        if name == "app_read_redline_review" and not args.get("session_id") and not result["isError"]:
            # Opening the launcher must not replay an unsaved journal into the most recent draft.
            payload = {**payload, "session": None}
        return {"isError": result["isError"], "structuredContent": payload}


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, status, data, *, html=False):
        if not html:
            data = json.dumps(data, ensure_ascii=False, allow_nan=False)
        body = data.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ("text/html" if html else "application/json") + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", (
            "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
            "connect-src 'self'; frame-src 'self'; base-uri 'none'; form-action 'none'; "
            + ("frame-ancestors 'none'" if self.path == "/" else "frame-ancestors 'self'")
        ))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get("Host") != self.server.host:
            return self._send(403, {"error": "仅允许本机访问。"})
        read = self.server.pages.get(self.path)
        if read is None:
            return self._send(404, {"error": "找不到页面。"})
        try:
            html = read()
        except OSError:
            return self._send(500, {"error": "无法读取 AgentBridge 面板文件。"})
        self._send(200, html, html=True)

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self._send(400, {"error": "请求长度无效。"})
        launch = self.server.launches.get(self.headers.get("X-AgentBridge-Panel"))
        allowed = (launch is not None and self.headers.get("Host") == self.server.host
                   and self.headers.get("Origin") == self.server.origin)
        if not allowed or self.headers.get_content_type() != "application/json":
            # Closing with unread bytes can reset the connection on Windows and lose the 403.
            while length > 0 and (block := self.rfile.read(min(length, 65536))):
                length -= len(block)
            if not allowed:
                return self._send(403, {"error": "面板连接无效，请在 Codex 中重新打开。"})
            return self._send(415, {"error": "请求须为 JSON。"})
        try:
            if length <= 0:
                raise ValueError("缺少请求正文。")
            params = json.loads(self.rfile.read(length))
            if not isinstance(params, dict):
                raise ValueError("请求须为对象。")
            result = self.server.dispatch(self.path, launch, params)
        except PermissionError as exc:
            return self._send(403, {"error": str(exc)})
        except (ValueError, OverflowError) as exc:
            return self._send(400, {"error": str(exc)})
        except Exception:
            return self._send(500, {"error": "面板读取或保存失败，请检查工作台服务。"})
        self._send(200, result)
