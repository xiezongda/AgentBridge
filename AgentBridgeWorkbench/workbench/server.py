"""Local HTTP API and built workbench frontend."""

import json
import logging
import mimetypes
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from pathlib import Path
from threading import Lock
from urllib.parse import parse_qs, unquote, urlsplit

from .adapters import AdapterRegistry
from . import task_control
from .setup_api import LocalSetup
from .network_recovery import describe_settings, load_settings as load_network_settings, save_settings
from .executor import WorkflowExecutor
from .graph import validate_workflow
from .history_api import history_path, read_history
from .workflow_requests import submit
from .models import cli_path_info, environment_info, redact_model_card
from .registry_sync import SharedRegistryBridge
from .session_runtime import SessionRuntime
from .storage import ConflictError, WorkbenchStore, require_legacy_conversation_workflow
from .workflow_v3 import compile_intent_to_v3, convert_v2_to_v3, validate_workflow_v3

DEFAULT_STATIC_DIR = Path(__file__).resolve().parent.parent / "frontend" / "dist"


class _WorkbenchServer(ThreadingHTTPServer):
    def __init__(
        self, address, *, store, static_dir, adapter_registry, registry, model_runner, tool_runner,
        tool_plugins,
    ):
        self.store = store
        self.history_path = history_path(store) if isinstance(store, WorkbenchStore) else None
        self.static_dir = static_dir
        self.adapter_registry = adapter_registry
        self.registry = registry
        self.clients = task_control.WebClients()
        self._model_library_lock = Lock()
        self._handoff_lock = Lock()
        self._handoff_previews = {}
        self.executor = WorkflowExecutor(store, adapter_registry, sanitize=self.redact)
        self.runtime = SessionRuntime(
            store, registry, adapter_registry=adapter_registry,
            model_runner=model_runner, tool_runner=tool_runner, tool_plugins=tool_plugins,
        )
        super().__init__(address, _Handler)
        self.setup = LocalSetup(self)

    def redact(self, value, captured_cards=(), *, redact_keys=True):
        return self.registry.redact_secrets(
            value, redact_keys=redact_keys, extra_cards=(*self.store.list_model_cards(), *captured_cards),
        )

    def create_model_card(self, card):
        with self._model_library_lock:
            return self.store.create_model_card(card, publish=self.registry.publish_workbench_card)

    def update_model_card(self, card_id, card):
        with self._model_library_lock:
            return self.store.update_model_card(card_id, card, publish=self.registry.publish_workbench_card)

    def sync_model_cards(self):
        with self._model_library_lock:
            return self.registry.sync_with_workbench_store(self.store)

    def shutdown(self):
        try:
            self.runtime.interrupt_owned_sessions()
        finally:
            super().shutdown()

    def server_close(self):
        try:
            if hasattr(self, "setup"):
                self.setup.close()
            self.runtime.interrupt_owned_sessions()
        finally:
            try:
                super().server_close()
            finally:
                self.store.close()


class _Handler(BaseHTTPRequestHandler):
    _history_request = False

    def _json(self, value, status=HTTPStatus.OK):
        body = json.dumps(self.server.redact(value), ensure_ascii=False, allow_nan=False).encode("utf-8")
        self._respond(status, body, "application/json; charset=utf-8")

    def log_message(self, format, *args):
        # Even rejected history URLs can contain private search terms.
        if self._history_request:
            return
        super().log_message("%s", self.server.redact(format % args))

    def send_error(self, code, message=None, explain=None):
        # The base parser can include untrusted request-line values in its errors.
        super().send_error(code)

    def _respond(self, status, body, content_type):
        self.send_response(status)
        if self._history_request:
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", len(body))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _read_json(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length < 0:
            raise ValueError("Content-Length must be non-negative.")
        try:
            data = json.loads(self.rfile.read(length)) if length else {}
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ValueError("Request body must be valid JSON.") from exc
        if not isinstance(data, dict):
            raise ValueError("Request body must be a JSON object.")
        return data

    def _same_origin(self):
        origin = self.headers.get("Origin")
        if self.headers.get("Sec-Fetch-Site") in {"same-site", "cross-site"}:
            return False
        return origin is None or origin == f"http://{self.headers.get('Host')}"

    @staticmethod
    def _found(record, record_id):
        if record is None:
            raise KeyError(record_id)
        return record

    def _validate(self, workflow, *, require_executable):
        if not isinstance(workflow, dict):
            raise ValueError("workflow must be an object.")
        if type(require_executable) is not bool:
            raise ValueError("require_executable must be a boolean.")
        if workflow.get("format_version") == 3:
            try:
                return {"valid": True, "errors": [], "workflow": validate_workflow_v3(workflow)}
            except ValueError as exc:
                return {"valid": False, "errors": [str(exc)]}
        return validate_workflow(
            workflow, self.server.store.list_model_cards(), require_executable=require_executable
        )

    def _editable_workflow(self, workflow):
        result = self._validate(workflow, require_executable=False)
        if not result["valid"]:
            raise ValueError("\n".join(result["errors"]))
        return workflow

    def _editable_conversation_workflow(self, workflow):
        return self._editable_workflow(require_legacy_conversation_workflow(workflow))

    def _templates(self):
        store = self.server.store
        if parse_qs(urlsplit(self.path).query).get("include_v3") == ["1"]:
            records = store.list_templates(include_v3=True)
            groups = store.flow_group_map()
            return [
                self._template_groups(
                    {**record, "format_version": record["workflow"].get("format_version", 2)}, groups,
                )
                for record in records
            ]
        return store.list_templates()

    def _template_groups(self, record, groups=None):
        if record["workflow"].get("format_version") != 3:
            return record
        if groups is None:
            groups = self.server.store.flow_group_map()
        return {**record, "group_ids": groups.get(record["id"], [])}

    def _template_write_allowed(self, data, current=None):
        workflow = data.get("workflow")
        was_v3 = current is not None and current["workflow"].get("format_version") == 3
        changes_groups = "group_ids" in data or (
            isinstance(workflow, dict) and (workflow.get("format_version") == 3) != was_v3
        )
        return not changes_groups or self._same_origin()

    def _catalog(self, parts, *, kind, create, get, update, delete, list_records):
        def public_record(record):
            if kind != "models":
                return self._template_groups(record)
            result = redact_model_card(record)
            if info := cli_path_info(record):
                result["cli_path"] = info
            return result

        method = self.command
        if not parts:
            if method in ("GET", "HEAD"):
                records = list_records()
                if kind == "templates":
                    return self._json({"templates": records})
                return self._json([public_record(record) for record in records])
            if method == "POST":
                data = self._read_json()
                if kind == "templates":
                    if not self._template_write_allowed(data):
                        return self._cross_origin_error()
                    self._editable_workflow(data.get("workflow"))
                return self._json(public_record(create(data)), HTTPStatus.CREATED)
        if len(parts) == 1:
            record_id = parts[0]
            if method in ("GET", "HEAD"):
                return self._json(public_record(self._found(get(record_id), record_id)))
            if method in ("PUT", "PATCH"):
                current = self._found(get(record_id), record_id)
                data = self._read_json()
                if kind == "templates":
                    if not self._template_write_allowed(data, current):
                        return self._cross_origin_error()
                    if "workflow" in data:
                        self._editable_workflow(data["workflow"])
                return self._json(public_record(update(record_id, data)))
            if method == "DELETE":
                if kind == "templates":
                    current = self._found(get(record_id), record_id)
                    if (
                        isinstance(current.get("workflow"), dict)
                        and current["workflow"].get("format_version") == 3
                        and not self._same_origin()
                    ):
                        return self._cross_origin_error()
                delete(record_id)
                return self._json({"ok": True})
        if kind == "models" and len(parts) == 2 and parts[1] == "test" and method == "POST":
            self._read_json()
            card = self._found(get(parts[0]), parts[0])
            return self._json(self.server.adapter_registry.test_connection(card))
        return self._json({"error": "API route not found."}, HTTPStatus.NOT_FOUND)

    def _shared_registry(self, parts):
        registry = self.server.registry
        method = self.command
        if not parts and method in ("GET", "HEAD"):
            return self._json(registry.workbench_snapshot(self.server.store.list_model_cards()))
        if parts == ["binding"] and method == "PUT":
            data = self._read_json()
            registry.bind_role(
                data.get("role"), data.get("card_id"),
                effort=data.get("effort"), project_id=data.get("project_id"),
            )
        elif parts == ["profile"] and method == "POST":
            data = self._read_json()
            name = data.get("name")
            if "bindings" in data:
                if not isinstance(data["bindings"], dict):
                    raise ValueError("bindings must be an object.")
                registry.activate_profile(name, bindings=data["bindings"])
            else:
                registry.activate_profile(name)
        elif parts == ["sync-cards"] and method == "POST":
            self._read_json()
            self.server.sync_model_cards()
        else:
            return self._json({"error": "API route not found."}, HTTPStatus.NOT_FOUND)
        return self._json(registry.workbench_snapshot(self.server.store.list_model_cards()))

    def _flow_groups(self, parts):
        store = self.server.store
        method = self.command
        if not parts:
            if method in ("GET", "HEAD"):
                return self._json({"groups": store.list_flow_groups()})
            if method == "POST":
                name = self._read_json().get("name")
                if isinstance(name, str) and self.server.redact(name) != name:
                    raise ValueError("Group names must not contain stored credentials.")
                group = store.create_flow_group(name)
                return self._json({"group": group}, HTTPStatus.CREATED)
        if len(parts) == 1 and method == "DELETE":
            store.delete_flow_group(parts[0])
            return self._json({"ok": True})
        if len(parts) == 2 and parts[1] == "flows" and method == "POST":
            flow_id = self._read_json().get("flow_id")
            return self._json({"group_ids": store.add_flow_to_group(parts[0], flow_id)})
        if len(parts) == 3 and parts[1] == "flows" and method == "DELETE":
            return self._json({"group_ids": store.remove_flow_from_group(parts[0], parts[2])})
        return self._json({"error": "API route not found."}, HTTPStatus.NOT_FOUND)

    def _workflow_v3(self, parts):
        runtime = self.server.runtime
        if parts[:1] == ["groups"]:
            return self._flow_groups(parts[1:])
        if parts[:1] == ["threads"]:
            return self._threads(parts[1:])
        if parts == ["metrics"]:
            query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
            if self.command in ("GET", "HEAD"):
                limit = 500
                if "limit" in query:
                    try:
                        limit = int(query["limit"][0])
                    except ValueError as exc:
                        raise ValueError("limit must be an integer between 1 and 2000") from exc
                return self._json(runtime.get_usage_metrics(
                    session_id=query["session_id"][0] if "session_id" in query else None,
                    flow_id=query["flow_id"][0] if "flow_id" in query else None,
                    card_id=query["card_id"][0] if "card_id" in query else None,
                    limit=limit,
                ))
            if self.command == "DELETE":
                session_id = query["session_id"][0] if "session_id" in query else None
                runtime.clear_usage_metrics(session_id=session_id)
                return self._json({"ok": True})
            return self._json({"error": "API route not found."}, HTTPStatus.NOT_FOUND)
        if parts == ["flows"] and self.command in ("GET", "HEAD"):
            return self._json({"flows": runtime.list_flows()})
        if len(parts) == 3 and parts[0] == "flows" and parts[2] == "groups" and self.command == "PUT":
            group_ids = self.server.store.set_flow_groups(parts[1], self._read_json().get("group_ids"))
            return self._json({"group_ids": group_ids})
        if parts == ["project-flows"] and self.command in ("GET", "HEAD"):
            return self._json(runtime.list_project_flows())
        if self.command == "POST":
            if parts == ["project-flows"]:
                data = self._read_json()
                if "role_overrides" in data and not isinstance(data["role_overrides"], dict):
                    raise ValueError("role_overrides must be an object.")
                return self._json(runtime.bind_project_flow(
                    data.get("project_id"), data.get("flow_id"), role_overrides=data.get("role_overrides"),
                ))
            if parts == ["clone-flow"]:
                data = self._read_json()
                if "group_ids" in data and not isinstance(data["group_ids"], list):
                    raise ValueError("group_ids must be an array")
                created = runtime.clone_flow(
                    data.get("source_flow_id", data.get("flow_id")),
                    name=data.get("name"),
                    description=data.get("description"),
                    category=data.get("category"),
                    group_ids=data.get("group_ids"),
                    template_id=data.get("template_id"),
                )
                return self._json({
                    "template": created,
                    "template_id": created["id"],
                    "flow_id": created["id"],
                    "workflow": created["workflow"],
                }, HTTPStatus.CREATED)
            if parts == ["compile-intent"]:
                data = self._read_json()
                save = data.get("save_as_template", True)
                if type(save) is not bool:
                    raise ValueError("save_as_template must be a boolean.")
                intent = data.get("intent", {key: value for key, value in data.items()
                                             if key != "save_as_template"})
                workflow = compile_intent_to_v3(intent)
                result = {"workflow": workflow}
                if save:
                    template_fields = {"id": data["template_id"]} if "template_id" in data else {}
                    if self.server.redact(template_fields) != template_fields:
                        raise ValueError("Template IDs must not contain stored credentials.")
                    template = self.server.store.create_template({
                        **template_fields, "name": self.server.redact(workflow["name"]),
                        "workflow": self.server.redact(workflow),
                    })
                    result.update(template=self._template_groups(template), template_id=template["id"])
                return self._json(result)
            if parts == ["convert-v2"]:
                data = self._read_json()
                name = data.get("name", "Converted Flow")
                return self._json({"workflow": convert_v2_to_v3(data.get("workflow", data), name=name)})
            if parts == ["validate"]:
                data = self._read_json()
                return self._json({"valid": True, "workflow": validate_workflow_v3(data.get("workflow", data))})
        return self._json({"error": "API route not found."}, HTTPStatus.NOT_FOUND)

    def _threads(self, parts):
        store = self.server.store
        method = self.command
        if not parts:
            if method in ("GET", "HEAD"):
                return self._json({"threads": store.list_threads()})
            if method == "POST":
                data = self._read_json()
                fields = self.server.redact({
                    field: data[field] for field in ("title", "project_id", "workdir") if field in data
                }, redact_keys=False)
                return self._json({"thread": store.create_thread(**fields)}, HTTPStatus.CREATED)
        if len(parts) == 1:
            thread_id = parts[0]
            if method in ("GET", "HEAD"):
                return self._json({"thread": self._found(store.get_thread(thread_id), thread_id)})
            if method == "PATCH":
                title = self.server.redact(self._read_json().get("title"))
                return self._json({"thread": store.rename_thread(thread_id, title)})
            if method == "DELETE":
                store.delete_thread(thread_id)
                return self._json({"ok": True})
        if len(parts) == 2 and parts[1] == "entries" and method == "DELETE":
            store.clear_thread_entries(parts[0])
            return self._json({"ok": True})
        return self._json({"error": "API route not found."}, HTTPStatus.NOT_FOUND)

    def _tools(self, parts):
        plugins = self.server.runtime.tool_plugins
        if not parts and self.command in ("GET", "HEAD"):
            return self._json({"tools": plugins.list_tools(), "settings": plugins.get_settings()})
        if parts == ["settings"] and self.command == "PUT":
            return self._json({"settings": plugins.update_settings(self._read_json())})
        return self._json({"error": "API route not found."}, HTTPStatus.NOT_FOUND)

    def _tasks(self, parts):
        if not parts and self.command in {"GET", "HEAD"}:
            return self._json({**task_control.directory(self.server.runtime),
                               "heartbeat_timeout_s": self.server.clients.timeout})
        if self.command == "POST" and len(parts) == 1 and parts[0] in {"control", "heartbeat", "disconnect"}:
            if self.headers.get_content_type() != "application/json":
                return self._json({"error": "任务操作需要 JSON。"}, HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
            data = self._read_json()
            if parts[0] == "control":
                return self._json(task_control.command(self.server.store, data))
            return self._json(self.server.clients.event(data, disconnect=parts[0] == "disconnect"))
        return self._json({"error": "API route not found."}, HTTPStatus.NOT_FOUND)

    def _submit_session(self, operation, data, session_id=None):
        with task_control.admission(task_control.generation(self.server.store)), self.server.clients.watch(data, self.connection):
            return submit(self.server.runtime, operation, data, session_id=session_id)

    def _sessions(self, parts):
        runtime = self.server.runtime
        method = self.command
        if not parts and method in ("GET", "HEAD"):
            return self._json(runtime.list_sessions())
        if not parts and method == "POST":
            data = self._read_json()
            session = self._submit_session("start", data)
            return self._json(session, HTTPStatus.CREATED)
        if parts == ["cleanup"] and method == "POST":
            session_id = self._read_json().get("session_id")
            return self._json({"interrupted_sessions": runtime.cleanup_stale_sessions(session_id=session_id)})
        if len(parts) == 1 and method in ("GET", "HEAD"):
            return self._json(self._found(runtime.get_session(parts[0]), parts[0]))
        if len(parts) == 2 and parts[1] == "cancel" and method == "POST":
            return self._json(runtime.cancel_session(parts[0]))
        if len(parts) == 2 and parts[1] == "resume" and method == "POST":
            data = self._read_json()
            unexpected = data.keys() - {"decision", "checkpoint_id", "user_input", "model_overrides",
                                         "background", "harness", "expected_revision", "client_token"}
            if unexpected:
                fields = ", ".join(sorted(unexpected))
                raise ValueError(
                    f"Unexpected top-level resume fields: {fields}. "
                    'Send new drafts with decision="revise" and put the draft text or path in user_input. '
                    "Put approval decisions in user_input when approving the displayed draft."
                )
            return self._json(self._submit_session("resume", data, session_id=parts[0]))
        if len(parts) == 2 and parts[1] in {"retry", "continue"} and method == "POST":
            return self._json(self._submit_session(parts[1], self._read_json(), session_id=parts[0]))
        return self._json({"error": "API route not found."}, HTTPStatus.NOT_FOUND)

    def _conversations(self, parts):
        method = self.command
        store = self.server.store
        if not parts:
            if method in ("GET", "HEAD"):
                return self._json(store.list_conversations())
            if method == "POST":
                data = self._read_json()
                if "workflow" in data:
                    self._editable_conversation_workflow(data["workflow"])
                if "template_id" in data and data["template_id"] is not None:
                    if not isinstance(data["template_id"], str) or not data["template_id"]:
                        raise ValueError("template_id must be a non-empty string.")
                conversation = store.create_conversation(data)
                return self._json({**conversation, "turns": []}, HTTPStatus.CREATED)
        if len(parts) == 1:
            conv_id = parts[0]
            if method in ("GET", "HEAD"):
                return self._json(self._found(
                    store.get_conversation(conv_id, include_turns=True), conv_id
                ))
            if method in ("PUT", "PATCH"):
                data = self._read_json()
                if "workflow" in data:
                    self._editable_conversation_workflow(data["workflow"])
                updated = store.update_conversation(conv_id, data)
                return self._json({**updated, "turns": store.list_turns(conv_id)})
            if method == "DELETE":
                store.delete_conversation(conv_id)
                return self._json({"ok": True})
        if len(parts) == 2:
            conv_id, action = parts
            if action == "workflow" and method == "PUT":
                data = self._read_json()
                workflow = self._editable_conversation_workflow(data.get("workflow", data))
                updated = store.update_conversation_workflow(
                    conv_id, workflow, workflow_version=data.get("workflow_version")
                )
                return self._json({**updated, "turns": store.list_turns(conv_id)})
            if action == "messages" and method == "POST":
                data = self._read_json()
                message = data.get("user_message", data.get("message", data.get("content")))
                turn = self.server.runtime.run_conversation_turn(self.server.executor, conv_id, message)
                return self._json(turn)
        if len(parts) == 3 and parts[1] == "restore-turn-workflow" and method == "POST":
            self._read_json()
            conv_id, _, turn_id = parts
            restored = store.restore_turn_workflow(conv_id, turn_id)
            return self._json({**restored, "turns": store.list_turns(conv_id)})
        return self._json({"error": "API route not found."}, HTTPStatus.NOT_FOUND)

    def _reject_history(self, reason, status):
        self._json({"error": reason}, status)
        # On Windows, closing with unread POST bytes can reset the connection
        # before the client gets the error. Discard the body without decoding it.
        try:
            remaining = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return
        while remaining > 0:
            block = self.rfile.read(min(remaining, 65536))
            if not block:
                break
            remaining -= len(block)

    def _local_request(self):
        port = self.server.server_port
        hosts = {f"{name}:{port}" for name in ("127.0.0.1", "localhost", "[::1]")}
        if port == 80:
            hosts.update({"127.0.0.1", "localhost", "[::1]"})
        if (not ip_address(self.client_address[0]).is_loopback
                or len(self.headers.get_all("Host", [])) != 1 or self.headers.get("Host", "").lower() not in hosts
                or len(self.headers.get_all("Origin", [])) > 1 or not self._same_origin()):
            self._reject_history("仅允许本机工作台访问。", HTTPStatus.FORBIDDEN)
            return False
        return True

    def _projects(self, parts):
        from .project_api import project_request
        if not self._local_request():
            return
        if urlsplit(self.path).query:
            return self._reject_history("请通过请求正文提交参数。", HTTPStatus.BAD_REQUEST)
        if self.command == "POST":
            if self.headers.get_content_type() != "application/json":
                return self._reject_history("项目操作只支持 JSON。", HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
            data = self._read_json()
        elif self.command in ("GET", "HEAD"):
            data = None
        else:
            return self._reject_history("请使用 GET 或 POST。", HTTPStatus.METHOD_NOT_ALLOWED)
        result = project_request(self.server, parts, data)
        return self._json(self.server.redact(result, redact_keys=False))

    def _setup(self):
        if not self._local_request():
            return
        if self.command == "POST":
            if self.headers.get_content_type() != "application/json":
                return self._reject_history("初始化设置仅支持 JSON。", HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
            data = self._read_json()
            with self.server._model_library_lock:
                self.server.setup.save(data)
        elif self.command not in {"GET", "HEAD"}:
            return self._reject_history("请使用 GET 或 POST。", HTTPStatus.METHOD_NOT_ALLOWED)
        return self._json(self.server.setup.describe())

    def _history(self, parts):
        if self.command != "POST":
            return self._reject_history("历史查询仅支持 POST。", HTTPStatus.METHOD_NOT_ALLOWED)
        port = self.server.server_port
        hosts = {f"{name}:{port}" for name in ("127.0.0.1", "localhost", "[::1]")}
        if port == 80:
            hosts.update({"127.0.0.1", "localhost", "[::1]"})
        if (
            not ip_address(self.client_address[0]).is_loopback
            or len(self.headers.get_all("Host", [])) != 1
            or self.headers.get("Host", "").lower() not in hosts
            or len(self.headers.get_all("Origin", [])) > 1
            or not self._same_origin()
            or self.headers.get_all("X-AgentBridge-History") != ["1"]
        ):
            return self._reject_history("仅允许本机工作台访问历史记录。", HTTPStatus.FORBIDDEN)
        if self.headers.get_content_type() != "application/json":
            return self._reject_history("历史查询仅支持 JSON。", HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
        if urlsplit(self.path).query:
            return self._reject_history("请通过请求正文提交查询。", HTTPStatus.BAD_REQUEST)
        try:
            data = self._read_json()
        except (ValueError, OverflowError, RecursionError):
            return self._json({"error": "历史查询格式错误。"}, HTTPStatus.BAD_REQUEST)
        if parts == ["center"]:
            from .history_center import center_request
            result, status = center_request(self.server.store, data)
            return self._json(result, status)
        if parts == ["review"] and data.get("text") != self.server.redact(data.get("text")):
            return self._json({"error": "请先删除记忆中的凭据。"}, HTTPStatus.BAD_REQUEST)
        if parts == ["continue"]:
            from .history_bridge import history_tool
            if (data.keys() - {"action", "cid", "line", "snapshot"} or not data.get("snapshot")
                    or not isinstance(data.get("cid"), str) or type(data.get("line")) is not int):
                raise ValueError("请先选择一条带快照和行号的历史消息。")
            result = history_tool(self.server.store, "continue_history", data, self.server.redact)
            return self._json(self.server.redact(result))
        result, status = read_history(self.server.history_path, parts, data)
        return self._json(result, status)

    def _cross_origin_error(self):
        return self._json({"error": "Cross-origin requests are disabled for this route."}, HTTPStatus.FORBIDDEN)

    def _api(self, parts):
        method = self.command
        store = self.server.store
        if parts == ["health"] and method in ("GET", "HEAD"):
            return self._json({"ok": True, "status": "ok"})
        if parts == ["environment"] and method in ("GET", "HEAD"):
            return self._json(environment_info())
        resource = parts[0] if parts else None
        if resource == "projects":
            self._history_request = True
            return self._projects(parts[1:])
        if parts == ["setup"]:
            self._history_request = True
            return self._setup()
        if resource == "history":
            self._history_request = True
            return self._history(parts[1:])
        read_request = method in ("GET", "HEAD")
        protected_read = read_request and (
            resource in {"sessions", "conversations", "network-recovery", "tasks"}
            or parts[:2] in (["v3", "groups"], ["v3", "metrics"], ["v3", "threads"])
        )
        protected_write = not read_request and resource in {"models", "registry", "v3", "sessions", "tools", "network-recovery", "tasks"}
        if (protected_read or protected_write) and not self._same_origin():
            try:
                remaining = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                remaining = 0
            self.close_connection = True
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 65536))
                if not chunk:
                    break
                remaining -= len(chunk)
            return self._cross_origin_error()
        if parts and parts[0] == "tasks":
            return self._tasks(parts[1:])
        if parts == ["network-recovery", "summary"] and read_request:
            # Loading a flow or viewing tasks needs the saved limits, not a live proxy check.
            return self._json({**load_network_settings(store), "heartbeat_timeout_s": self.server.clients.timeout})
        if parts == ["network-recovery"] and method in {"GET", "HEAD", "PUT"}:
            if method == "PUT":
                if self.headers.get_content_type() != "application/json":
                    return self._json({"error": "重连设置需要 JSON。"}, HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
                save_settings(store, self._read_json())
            return self._json({**describe_settings(store), "heartbeat_timeout_s": self.server.clients.timeout})
        if parts and parts[0] == "registry":
            return self._shared_registry(parts[1:])
        if parts and parts[0] == "v3":
            return self._workflow_v3(parts[1:])
        if parts and parts[0] == "sessions":
            return self._sessions(parts[1:])
        if parts and parts[0] == "tools":
            return self._tools(parts[1:])
        if parts and parts[0] == "models":
            return self._catalog(
                parts[1:], kind="models", create=self.server.create_model_card, get=store.get_model_card,
                update=self.server.update_model_card, delete=store.delete_model_card,
                list_records=store.list_model_cards,
            )
        if parts and parts[0] == "templates":
            return self._catalog(
                parts[1:], kind="templates", create=store.create_template, get=store.get_template,
                update=store.update_template, delete=store.delete_template,
                list_records=self._templates,
            )
        if parts and parts[0] == "conversations":
            return self._conversations(parts[1:])
        if parts == ["workflows", "export"] and method == "POST":
            return self._json(store.export_workflow(self._read_json()))
        if parts == ["workflows", "import"] and method == "POST":
            return self._json(store.import_workflow(self._read_json()))
        if parts == ["workflows", "validate"] and method == "POST":
            data = self._read_json()
            result = self._validate(
                data.get("workflow", data), require_executable=data.get("require_executable", True)
            )
            return self._json(result)
        if parts == ["workflows", "preview-prompt"] and method == "POST":
            data = self._read_json()
            conv_id = data.get("conversation_id")
            if conv_id is not None and not isinstance(conv_id, str):
                raise ValueError("conversation_id must be a string.")
            node_id = data.get("node_id")
            if not isinstance(node_id, str) or not node_id:
                raise ValueError("node_id must be a non-empty string.")
            workflow = data.get("workflow")
            if workflow is None and conv_id is not None:
                conversation = self._found(store.get_conversation(conv_id), conv_id)
                workflow = conversation["workflow"]
            result = self.server.executor.preview_prompt(
                conv_id, workflow, node_id, data.get("sample_user_message", "")
            )
            return self._json(result)
        return self._json({"error": "API route not found."}, HTTPStatus.NOT_FOUND)

    def _static(self, path):
        if self.command not in ("GET", "HEAD"):
            return self._json({"error": "Route not found."}, HTTPStatus.NOT_FOUND)
        parts = path.split("/")
        if "\\" in path or ":" in path or "\0" in path or any(
            part in (".", "..") for part in parts
        ):
            return self._json({"error": "Path not found."}, HTTPStatus.NOT_FOUND)
        root = self.server.static_dir
        target = (root / path.lstrip("/")).resolve()
        if not target.is_relative_to(root):
            return self._json({"error": "Path not found."}, HTTPStatus.NOT_FOUND)
        if not target.is_file() and not target.suffix:
            target = (root / "index.html").resolve()
        if not target.is_relative_to(root) or not target.is_file():
            return self._json({"error": "File not found."}, HTTPStatus.NOT_FOUND)
        content_type = mimetypes.guess_type(target)[0] or "application/octet-stream"
        self._respond(HTTPStatus.OK, target.read_bytes(), content_type)

    def _dispatch(self):
        try:
            path = urlsplit(self.path).path
            if path == "/api" or path.startswith("/api/"):
                parts = [unquote(part) for part in path.strip("/").split("/")[1:]]
                self._api(parts)
            else:
                self._static(unquote(path))
        except ConflictError as exc:
            self._json({"error": str(exc)}, HTTPStatus.CONFLICT)
        except KeyError as exc:
            self._json({"error": f"Resource not found: {exc.args[0]}"}, HTTPStatus.NOT_FOUND)
        except ValueError as exc:
            self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        except ConnectionError:
            return
        except Exception as exc:
            logging.getLogger(__name__).error(
                "Workbench request failed: %s", self.server.redact(str(exc)),
            )
            self._json({"error": "Internal server error."}, HTTPStatus.INTERNAL_SERVER_ERROR)

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = _dispatch


def create_server(
    db_path=None, host="127.0.0.1", port=8765, *, static_dir=None, adapter_registry=None,
    store=None, registry_path=None, registry=None, registry_bridge=None, model_runner=None, tool_runner=None,
    tool_plugins=None,
):
    """Bind the HTTP server and initialize its store."""
    if store is None:
        if db_path is None:
            raise TypeError("Provide db_path or store.")
        store = WorkbenchStore(db_path)
    elif db_path is not None:
        # Also accept create_server(address, port, store=...).
        if not isinstance(db_path, str) or not isinstance(host, int):
            raise TypeError("Provide a host and port with the supplied store.")
        host, port = db_path, host
    try:
        static_root = Path(static_dir if static_dir is not None else DEFAULT_STATIC_DIR).resolve()
        if adapter_registry is None:
            adapter_registry = AdapterRegistry(store=store)
        if registry is None:
            registry = registry_bridge
        if registry is None:
            registry = SharedRegistryBridge(registry_path)
        return _WorkbenchServer(
            (host, port), store=store, static_dir=static_root, adapter_registry=adapter_registry,
            registry=registry, model_runner=model_runner, tool_runner=tool_runner, tool_plugins=tool_plugins,
        )
    except BaseException:
        store.close()
        raise
