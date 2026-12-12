"""First-run configuration for the loopback Workbench. No client or OS settings are edited."""
from datetime import UTC, datetime
import json
import logging
import os
from pathlib import Path
import sqlite3
import sys
from threading import Event, Lock, Thread, TIMEOUT_MAX

from . import network_recovery
from .models import environment_info
from .registry_sync import _card_record


HISTORY_KEY = "setup_history"
HISTORY_FIELDS = {"enabled", "memory_enabled", "interval_s", "gemini_root", "codex_root",
                  "codex_since", "import_codex", "import_antigravity"}
LOG = logging.getLogger(__name__)


def client_config(db, registry):
    """Build local snippets for this interpreter, DB and registry. Never include credentials."""
    if not db or not registry:
        return {"codex": "", "antigravity": ""}
    exe = Path(sys.executable).absolute()
    if os.name == "nt" and exe.name.lower() == "pythonw.exe" and exe.with_name("python.exe").is_file():
        exe = exe.with_name("python.exe")
    args = ["-I", "-B", str(Path(__file__).resolve().parents[1] / "mcp_server.py"),
            "--db", str(db), "--registry", str(registry)]
    return {
        "codex": ("[mcp_servers.agentbridge_workbench]\ncommand = " + json.dumps(str(exe), ensure_ascii=False)
                  + "\nargs = " + json.dumps(args, ensure_ascii=False)),
        "antigravity": json.dumps({"mcpServers": {"agentbridge-workbench": {"command": str(exe), "args": args}}},
                                  ensure_ascii=False, indent=2),
    }


def _defaults():
    gemini = Path.home() / ".gemini"
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().absolute()
    return dict(enabled=False, memory_enabled=False, interval_s=30, gemini_root=str(gemini), codex_root=str(home),
                codex_since=datetime.now(UTC).isoformat(timespec="seconds"),
                import_antigravity=False, import_codex=False)


def _validate(config, db):
    if set(config) != HISTORY_FIELDS or any(type(config[k]) is not bool for k in
            ("enabled", "memory_enabled", "import_codex", "import_antigravity")):
        raise ValueError("请确认同步、来源和记忆开关。")
    if type(config["interval_s"]) is not int or not 1 <= config["interval_s"] <= 2147483647:
        raise ValueError("同步间隔必须是 1 到 2147483647 的整数秒。")
    if not isinstance(config["codex_since"], str):
        raise ValueError("请选择 Codex 同步起始时间。")
    try:
        when = datetime.fromisoformat(config["codex_since"])
        if when.tzinfo is None:
            raise ValueError
        config["codex_since"] = when.astimezone(UTC).isoformat()
    except (ValueError, OverflowError):
        raise ValueError("Codex 同步起点必须是含时区的时间。") from None
    if config["enabled"] and not (config["import_codex"] or config["import_antigravity"]):
        raise ValueError("请至少选择一个同步来源。")
    for key, flag in (("gemini_root", "import_antigravity"), ("codex_root", "import_codex")):
        value = config[key]
        if not isinstance(value, str) or "\0" in value:
            raise ValueError("本机日志目录格式无效。")
        if not config["enabled"] or not config[flag]:
            continue
        if value.startswith(("\\\\", "//")):
            raise ValueError("请选择本机目录。")
        try:
            root = Path(value).expanduser()
        except RuntimeError:
            raise ValueError("无法识别该本机用户目录。") from None
        if not root.is_absolute() or not root.is_dir() or root.parent == root:
            raise ValueError("请选择已存在的本机日志根目录，或取消勾选该来源。")
        root = root.resolve()
        if root.parent == root or root.drive.startswith("\\\\"):
            raise ValueError("请选择本机日志目录。")
        if db.resolve().is_relative_to(root):
            raise ValueError("工作台历史库必须放在所选日志根目录之外。")
        config[key] = str(root)
    return config


class LocalSetup:
    """The existing standalone watcher always owns its own sync.json, if present."""
    def __init__(self, server):
        self.server = server
        self.store = server.store
        self.history = server.history_path
        self.external = self.history.with_name("sync.json") if self.history else None
        self.lock = Lock()
        self.wake = Event()
        self.done = Event()
        self.worker = None
        self.failure = ""
        with self.store._lock:
            self.db = self.store._conn.execute("PRAGMA database_list").fetchone()["file"]
        saved = self._saved()
        if self.history and saved and saved.get("enabled") and not self.external.exists():
            self._start()

    def _saved(self):
        with self.store._lock:
            row = self.store._conn.execute("SELECT value FROM tool_settings WHERE key=?", (HISTORY_KEY,)).fetchone()
        return json.loads(row[0]) if row else None

    def _history_info(self):
        saved = self._saved()
        external = self.external and self.external.exists()
        defaults = _defaults()
        data = {**defaults, **(saved or {})}
        if external:
            from scripts.history_watch import settings
            try:
                old = settings(self.external)
                data = {**defaults, **{k: v for k, v in old.items() if k in HISTORY_FIELDS},
                        "memory_enabled": old.get("memory_enabled", True),
                        "import_codex": True, "import_antigravity": True}
            except (ValueError, OSError):
                data = {**defaults, "error": "已有同步配置无法读取，请检查 sync.json。"}
        elif self.failure:
            data["error"] = self.failure
        return {**data, "available": bool(self.db), "configured": bool(external or saved),
                "managed": bool(saved and not external)}

    def _cards(self):
        # Only show the three starter slots, never arbitrary private card fields.
        local = {c["id"]: c for c in self.store.list_model_cards()
                 if c["id"] in {"neon", "astra", "sol"} and c["provider"] in {"agy_cli", "codex_cli"}}
        registry = self.server.registry
        if getattr(registry, "path", None) and registry.path.is_file():
            try:
                for entry in registry.snapshot()["cards"]:
                    key = entry["id"]
                    if key in local:
                        if entry["provider"] != local[key]["provider"]:
                            local.pop(key)
                        else:
                            local[key]["model_id"] = entry["model_id"]
            except (ValueError, OSError):
                return {}
        return local

    def describe(self):
        with self.store._lock:
            first = self.store._conn.execute("SELECT 1 FROM settings WHERE key='setup_pending'").fetchone()
        env = environment_info()
        proxy = network_recovery.describe_settings(self.store)
        route = proxy.pop("route")
        return {
            "first_run": bool(first and not (self.external and self.external.exists())),
            "python": env["python_version"], "sqlite": sqlite3.sqlite_version, "cli": env["detected_clis"],
            "history": self._history_info(),
            "proxy": {**proxy, **route, "supported": os.name == "nt"},
            "mcp": client_config(self.db, getattr(self.server.registry, "path", None)),
            "models": [{k: c[k] for k in ("id", "name", "model_id", "provider")} for c in self._cards().values()],
        }

    def save(self, data):
        if not isinstance(data, dict) or set(data) - {"history", "proxy", "models"}:
            raise ValueError("初始化设置包含未知字段。")
        settings = {}
        if "proxy" in data:
            proxy = network_recovery._validate(data["proxy"])
            if proxy["enabled"] and os.name != "nt":
                raise ValueError("当前系统不支持 Clash Verge 代理核对。")
            settings[network_recovery.SETTING] = proxy
        if "history" in data:
            if not self.history or self.external.exists():
                raise ValueError("已有独立同步配置或当前数据库不持久化，向导不会改写。")
            updates = data["history"]
            if not isinstance(updates, dict) or set(updates) - HISTORY_FIELDS:
                raise ValueError("历史同步设置格式无效。")
            saved = self._saved()
            config = _validate({**_defaults(), **(saved or {}), **updates}, self.history)
            if saved or config["enabled"]:
                settings[HISTORY_KEY] = config

        if not isinstance(data.get("models", []), list):
            raise ValueError("模型 ID 列表格式无效。")
        changes = {}
        local = self._cards() if data.get("models") else {}
        for item in data.get("models", []):
            if (not isinstance(item, dict) or set(item) != {"id", "model_id"}
                    or not isinstance(item["id"], str) or item["id"] not in local or item["id"] in changes):
                raise ValueError("仅能编辑初始 CLI 模型的模型 ID，每个模型只能出现一次。")
            name = item["model_id"]
            if (not isinstance(name, str) or not name.strip() or name.strip().startswith("-")
                    or any(ord(c) < 32 for c in name) or self.server.redact(name) != name):
                raise ValueError("请填写可用模型 ID，切勿填写凭据。")
            key = item["id"]
            if name.strip() != local[key]["model_id"]:
                changes[key] = name.strip()

        def update_registry(state):
            catalog = {item["id"]: item for item in state["cards"]}
            for key, model_id in changes.items():
                current = catalog.get(key)
                if current and (current["provider"] != local[key]["provider"]
                                or current["model_id"] != local[key]["model_id"]):
                    raise ValueError("模型配置已变化，请刷新后再试。")
                base = current or {k: local[key][k] for k in ("id", "name", "provider", "executable")}
                catalog[key] = _card_record({"model_id": model_id}, previous=base)
            state["cards"] = list(catalog.values())

        with self.store._lock, self.store._conn:
            conn = self.store._conn
            conn.execute("DELETE FROM settings WHERE key='setup_pending'")
            for key, value in settings.items():
                conn.execute("INSERT INTO tool_settings(key,value) VALUES(?,?) "
                             "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(value)))
            if changes:
                for key, model_id in changes.items():
                    conn.execute("UPDATE model_cards SET record=json_set(record,'$.model_id',?) WHERE id=?",
                                 (model_id, key))
                self.server.registry._update(update_registry)
        if HISTORY_KEY in settings:
            self._start()

    def _start(self):
        with self.lock:
            if self.done.is_set():
                return
            if self.worker and self.worker.is_alive():
                self.wake.set()
                return
            self.worker = Thread(target=self._watch, name="workbench-local-history", daemon=True)
            self.worker.start()

    def _watch(self):
        from scripts import history_watch
        while not self.done.is_set():
            self.wake.clear()
            if self.done.is_set():
                return
            config = self._saved()
            if not config or self.external.exists():
                return
            try:
                self.history.parent.mkdir(parents=True, exist_ok=True)
                with history_watch.single_watcher(self.history.with_name("sync.lock")):
                    if self.external.exists():
                        return
                    result = history_watch.poll(self.external, config)
                    history_watch._publish(self.history.with_name("sync_status.json"),
                                           {**result, "watcher_pid": os.getpid(), "reported_utc": history_watch.now()})
                self.failure = ""
            except (OSError, sqlite3.Error, ValueError, RuntimeError, TypeError) as exc:
                LOG.warning("History sync failed (%s)", type(exc).__name__)
                self.failure = "历史同步未完成，请核对日志目录和同步进程。"
            if not config["enabled"]:
                self.wake.wait()
                continue
            # Windows Event.wait has a smaller limit than the configured interval.
            remaining = config["interval_s"]
            while remaining > 0:
                chunk = min(remaining, TIMEOUT_MAX)
                if self.wake.wait(chunk):
                    break
                remaining -= chunk

    def close(self):
        self.done.set()
        self.wake.set()
        if self.worker:
            self.worker.join()
