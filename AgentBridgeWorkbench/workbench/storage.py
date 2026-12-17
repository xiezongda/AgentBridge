"""Thread-safe SQLite persistence for the workbench."""

import json
import os
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from . import task_control
from .graph import validate_workflow
from .models import (
    DEFAULT_TEMPLATES,
    default_model_cards,
    node_config,
    normalize_model_card,
    normalize_template,
    normalize_workflow,
    redact_model_card,
    require_text,
)
from .registry_sync import SharedRegistryBridge
from .telemetry import metric_elapsed_ms
from .workflow_v3 import (
    CURATED_V3_TEMPLATES,
    ENGINEERING_ASTRA_FIRST_TEMPLATE,
    NEON_DISPATCH_TEMPLATE,
    RESEARCH_DUAL_AUDIT_TEMPLATE,
    ZOTERO_V3_TEMPLATE,
    validate_workflow_v3,
)

_PRIVATE_BUNDLE_FIELDS = frozenset({"workdir", "extra_dirs", "executable", "api_key", "api_key_env"})
_V3_SESSION_TABLE_VERSION = 1
_NODE_METRIC_RECOVERY_COLUMNS = {
    "worker_pid": "INTEGER", "worker_host": "TEXT", "worker_start_id": "TEXT",
    "updated_at": "TEXT", "finished_at": "TEXT", "recovery_timeout_s": "INTEGER",
}
_TOOL_SETTING_ENV = {
    "zotero_lib_dir": "ZOTERO_INTRO_LIB_DIR",
    "zotero_mode": "AGENTBRIDGE_ZOTERO_MODE",
    "verification_mode": "AGENTBRIDGE_VERIFICATION_MODE",
}
_ZOTERO_MODES = ("demo", "live")
_DEFAULT_FLOW_GROUPS = {
    "literature": "文献素材",
    "research": "科研课题",
    "engineering": "工程构建",
    "custom": "自定义",
}
_RESERVED_FLOW_GROUP_NAMES = {"全部", "未分组"}


class ConflictError(ValueError):
    """A requested change conflicts with the current database state."""


def _encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _now():
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _portable_workflow(value):
    if isinstance(value, dict):
        return {
            key: _portable_workflow(item) for key, item in value.items()
            if key not in _PRIVATE_BUNDLE_FIELDS
        }
    if isinstance(value, list):
        return [_portable_workflow(item) for item in value]
    return value


def _validate_portable_workflow(workflow):
    result = validate_workflow(workflow, require_executable=False)
    if not result["valid"]:
        raise ValueError("\n".join(result["errors"]))


def _is_v3_workflow(workflow):
    return isinstance(workflow, dict) and workflow.get("format_version") == 3


def _legacy_flow_category(template):
    category = template.get("category") or template["workflow"].get("category")
    return category if isinstance(category, str) else None


def _default_flow_group(template):
    category = _legacy_flow_category(template)
    if category in _DEFAULT_FLOW_GROUPS:
        return category
    return "literature" if template["id"] == ZOTERO_V3_TEMPLATE["id"] else "custom"


def _group_identifier(value, field):
    value = require_text(value, field)
    if "\0" in value:
        raise ValueError(f"{field} must not contain a null character")
    return value


def _normalize_group_ids(group_ids):
    if not isinstance(group_ids, list):
        raise ValueError("group_ids must be an array")
    return list(dict.fromkeys(_group_identifier(group_id, "group_id") for group_id in group_ids))


def _template_group_fields(template, group_ids):
    data = dict(template)
    if "group_ids" in data:
        if group_ids is not None:
            raise ValueError("Specify group_ids once")
        group_ids = _normalize_group_ids(data.pop("group_ids"))
    elif group_ids is not None:
        group_ids = _normalize_group_ids(group_ids)
    return data, group_ids


def require_legacy_conversation_workflow(workflow):
    if _is_v3_workflow(workflow):
        raise ValueError("Run V3 workflows through /api/sessions.")
    return workflow


def _normalize_stored_template(template):
    workflow = template.get("workflow")
    if not _is_v3_workflow(workflow):
        if template.get("format_version") == 3:
            raise ValueError("A V3 template requires a V3 workflow")
        return normalize_template(template)
    description = template.get("description", "")
    if not isinstance(description, str):
        raise ValueError("description must be a string")
    return {
        **template, "id": require_text(template.get("id"), "id"),
        "name": require_text(template.get("name"), "name"),
        "format_version": 3, "description": description, "workflow": validate_workflow_v3(workflow),
    }


def _redact_turn(record):
    snapshot = record.get("model_cards_snapshot")
    if isinstance(snapshot, dict):
        record["model_cards_snapshot"] = {
            card_id: redact_model_card(card) for card_id, card in snapshot.items()
        }
    return record


class WorkbenchStore:
    def __init__(self, db_path, *, registry=None, redactor=None):
        if str(db_path) != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._closed = False
        self._registry = registry
        self._redactor = redactor
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        try:
            with self._lock:
                self._conn.execute("PRAGMA busy_timeout=5000")
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA foreign_keys=ON")
                self._initialize()
        except BaseException:
            self.close()
            raise

    def _initialize(self):
        self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY
            );
            CREATE TABLE IF NOT EXISTS tool_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS project_flow_bindings (
                project_id TEXT PRIMARY KEY,
                flow_id TEXT NOT NULL REFERENCES templates(id) ON DELETE CASCADE,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS project_profiles (
                id TEXT PRIMARY KEY,
                record TEXT NOT NULL,
                root TEXT UNIQUE NOT NULL
            );
            CREATE TABLE IF NOT EXISTS project_handoffs (
                id TEXT PRIMARY KEY REFERENCES shared_threads(thread_id) ON DELETE CASCADE,
                project_id TEXT NOT NULL REFERENCES project_profiles(id),
                target TEXT NOT NULL, created_at TEXT NOT NULL, record TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS handoff_project ON project_handoffs(project_id,created_at);
            CREATE TABLE IF NOT EXISTS model_cards (
                id TEXT PRIMARY KEY,
                record TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS templates (
                id TEXT PRIMARY KEY,
                record TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS flow_groups (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL UNIQUE
            );
            CREATE TABLE IF NOT EXISTS flow_group_members (
                group_id TEXT NOT NULL REFERENCES flow_groups(id) ON DELETE CASCADE,
                flow_id TEXT NOT NULL REFERENCES templates(id) ON DELETE CASCADE,
                PRIMARY KEY (group_id, flow_id)
            );
            CREATE INDEX IF NOT EXISTS flow_group_members_by_flow ON flow_group_members(flow_id);
            CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                workflow TEXT NOT NULL,
                workflow_version INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS turns (
                id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                record TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS turns_by_conversation ON turns(conversation_id);
            CREATE TABLE IF NOT EXISTS v3_sessions (
                session_id TEXT PRIMARY KEY,
                schema_version INTEGER NOT NULL,
                revision INTEGER NOT NULL,
                flow_id TEXT NOT NULL,
                workflow_snapshot TEXT NOT NULL,
                status TEXT NOT NULL,
                checkpoint_id TEXT,
                checkpoint_json TEXT NOT NULL,
                trace_json TEXT NOT NULL,
                active_bindings_json TEXT NOT NULL,
                output_json TEXT NOT NULL,
                metadata_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS task_controls (
                session_id TEXT PRIMARY KEY REFERENCES v3_sessions(session_id) ON DELETE CASCADE,
                revision INTEGER NOT NULL,
                state TEXT NOT NULL DEFAULT 'running',
                network_wait INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS v3_sessions_by_update ON v3_sessions(updated_at);
            CREATE INDEX IF NOT EXISTS running_v3_sessions ON v3_sessions(session_id) WHERE status = 'running';
            CREATE TABLE IF NOT EXISTS shared_threads (
                thread_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                project_id TEXT,
                workdir TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS shared_threads_by_update ON shared_threads(updated_at DESC);
            CREATE TABLE IF NOT EXISTS shared_thread_history (
                thread_id TEXT PRIMARY KEY REFERENCES shared_threads(thread_id) ON DELETE CASCADE,
                cid TEXT NOT NULL,
                source_line INTEGER NOT NULL,
                snapshot TEXT NOT NULL,
                reference TEXT NOT NULL,
                UNIQUE(cid, source_line, snapshot)
            );
            CREATE TABLE IF NOT EXISTS shared_thread_entries (
                entry_id TEXT PRIMARY KEY,
                thread_id TEXT NOT NULL REFERENCES shared_threads(thread_id) ON DELETE CASCADE,
                session_id TEXT NOT NULL,
                flow_id TEXT NOT NULL,
                flow_name TEXT NOT NULL,
                turn INTEGER NOT NULL,
                harness TEXT NOT NULL,
                user_message TEXT NOT NULL,
                summary TEXT NOT NULL,
                deliverables TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE (session_id, turn)
            );
            CREATE INDEX IF NOT EXISTS shared_thread_entries_by_recency
                ON shared_thread_entries(thread_id, created_at DESC);
            CREATE TABLE IF NOT EXISTS node_metrics (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                flow_id TEXT NOT NULL,
                flow_name TEXT NOT NULL,
                node_id TEXT NOT NULL,
                node_label TEXT NOT NULL,
                node_type TEXT NOT NULL,
                role TEXT NOT NULL,
                card_id TEXT NOT NULL,
                model_id TEXT NOT NULL,
                provider TEXT NOT NULL,
                effort TEXT NOT NULL,
                status TEXT NOT NULL,
                input_tokens INTEGER NOT NULL,
                cached_input_tokens INTEGER NOT NULL,
                uncached_input_tokens INTEGER NOT NULL,
                output_tokens INTEGER NOT NULL,
                reasoning_tokens INTEGER NOT NULL,
                total_tokens INTEGER NOT NULL,
                prompt_chars INTEGER NOT NULL,
                output_chars INTEGER NOT NULL,
                latency_ms INTEGER NOT NULL,
                error_message TEXT NOT NULL,
                created_at TEXT NOT NULL,
                worker_pid INTEGER,
                worker_host TEXT,
                worker_start_id TEXT,
                updated_at TEXT,
                finished_at TEXT,
                recovery_timeout_s INTEGER
            );
            CREATE INDEX IF NOT EXISTS node_metrics_by_session ON node_metrics(session_id, created_at);
            CREATE INDEX IF NOT EXISTS node_metrics_by_created ON node_metrics(created_at DESC);
            CREATE INDEX IF NOT EXISTS running_node_metrics ON node_metrics(session_id) WHERE status = 'running';
        """)
        with self._conn:
            self._conn.execute("INSERT OR IGNORE INTO settings VALUES ('node_metric_worker_columns')")
            columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(node_metrics)")}
            for name, column_type in _NODE_METRIC_RECOVERY_COLUMNS.items():
                if name not in columns:
                    self._conn.execute(f"ALTER TABLE node_metrics ADD COLUMN {name} {column_type}")
            seeded = self._conn.execute(
                "INSERT OR IGNORE INTO settings VALUES ('default_catalog_seeded')"
            ).rowcount
            if seeded:
                self._conn.execute("INSERT OR IGNORE INTO settings VALUES ('setup_pending')")
                for table, defaults in (
                    ("model_cards", default_model_cards()),
                    ("templates", DEFAULT_TEMPLATES),
                ):
                    records = defaults.values() if isinstance(defaults, dict) else defaults
                    self._conn.executemany(
                        f"INSERT OR IGNORE INTO {table} (id, record) VALUES (?, ?)",
                        ((record["id"], _encode(record)) for record in records),
                    )
            if self._conn.execute("INSERT OR IGNORE INTO settings VALUES ('v3_catalog_seeded')").rowcount:
                self._conn.execute(
                    "INSERT OR IGNORE INTO templates (id, record) VALUES (?, ?)",
                    (ZOTERO_V3_TEMPLATE["id"], _encode(ZOTERO_V3_TEMPLATE)),
                )
            if self._conn.execute("INSERT OR IGNORE INTO settings VALUES ('phase3_catalog_seeded')").rowcount:
                self._conn.executemany(
                    "INSERT OR IGNORE INTO templates (id, record) VALUES (?, ?)",
                    ((record["id"], _encode(record)) for record in CURATED_V3_TEMPLATES),
                )
            if self._conn.execute("INSERT OR IGNORE INTO settings VALUES ('zotero_figures_catalog_seeded')").rowcount:
                self._conn.executemany(
                    "INSERT OR IGNORE INTO templates (id, record) VALUES (?, ?)",
                    (
                        (record["id"], _encode(record))
                        for record in CURATED_V3_TEMPLATES
                        if record["id"] == "zotero_obsidian_figures_live"
                    ),
                )
            if self._conn.execute("INSERT OR IGNORE INTO settings VALUES ('flow_groups_seeded')").rowcount:
                self._conn.executemany(
                    "INSERT INTO flow_groups (id, name) VALUES (?, ?)", _DEFAULT_FLOW_GROUPS.items(),
                )
                self._conn.executemany(
                    "INSERT INTO flow_group_members (group_id, flow_id) VALUES (?, ?)",
                    (
                        (_default_flow_group(record), record["id"])
                        for record in self.list_templates(include_v3=True)
                        if _is_v3_workflow(record.get("workflow"))
                    ),
                )
            for marker, record in (
                ("engineering_astra_first_catalog_seeded", ENGINEERING_ASTRA_FIRST_TEMPLATE),
                ("research_dual_audit_catalog_seeded", RESEARCH_DUAL_AUDIT_TEMPLATE),
                ("neon_dispatch_catalog_seeded", NEON_DISPATCH_TEMPLATE),
            ):
                if not self._conn.execute("INSERT OR IGNORE INTO settings VALUES (?)", (marker,)).rowcount:
                    continue
                if self._conn.execute(
                    "INSERT OR IGNORE INTO templates (id, record) VALUES (?, ?)",
                    (record["id"], _encode(record)),
                ).rowcount:
                    self._sync_template_groups(record, None)
            if self._conn.execute("INSERT OR IGNORE INTO settings VALUES ('paper_style_profile_catalog_seeded')").rowcount:
                path = Path(__file__).resolve().parents[1] / "templates" / "paper_style_profile_flow.json"
                record = json.loads(path.read_text(encoding="utf-8"))
                record["workflow"] = validate_workflow_v3(record["workflow"])
                if self._conn.execute(
                    "INSERT OR IGNORE INTO templates (id, record) VALUES (?, ?)",
                    (record["id"], _encode(record)),
                ).rowcount:
                    self._sync_template_groups(record, None)

    def close(self):
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._closed = True

    def get_tool_settings(self):
        with self._lock:
            saved = {row["key"]: row["value"] for row in self._conn.execute("SELECT * FROM tool_settings")}
        env_mode = os.environ.get(_TOOL_SETTING_ENV["zotero_mode"])
        verification = os.environ.get(_TOOL_SETTING_ENV["verification_mode"])
        return {
            "zotero_lib_dir": saved.get("zotero_lib_dir", os.environ.get(_TOOL_SETTING_ENV["zotero_lib_dir"], "")),
            "zotero_mode": saved.get("zotero_mode", env_mode if env_mode in _ZOTERO_MODES else "demo"),
            "verification_mode": saved.get("verification_mode", verification if verification in _ZOTERO_MODES else "demo"),
        }

    def update_tool_settings(self, settings):
        if not isinstance(settings, dict) or settings.keys() - _TOOL_SETTING_ENV.keys():
            raise ValueError("Tool settings accept zotero_lib_dir, zotero_mode and verification_mode")
        if "zotero_lib_dir" in settings and (
            not isinstance(settings["zotero_lib_dir"], str) or "\0" in settings["zotero_lib_dir"]
        ):
            raise ValueError("zotero_lib_dir must be a path string")
        for field in ("zotero_mode", "verification_mode"):
            if field in settings and settings[field] not in ("demo", "live"):
                raise ValueError(f"{field} must be demo or live")
        with self._lock, self._conn:
            self._conn.executemany(
                "INSERT INTO tool_settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                settings.items(),
            )
            return self.get_tool_settings()

    def list_project_flows(self):
        with self._lock:
            return [dict(row) for row in self._conn.execute("SELECT * FROM project_flow_bindings ORDER BY project_id")]

    def get_project_flow(self, project_id):
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM project_flow_bindings WHERE project_id = ?", (project_id,)
            ).fetchone()
            return dict(row) if row else None

    def bind_project_flow(self, project_id, flow_id, *, update_roles=None):
        project_id, flow_id = require_text(project_id, "project_id"), require_text(flow_id, "flow_id")
        if "\0" in project_id or "\0" in flow_id:
            raise ValueError("project_id and flow_id must not contain a null character")
        with self._lock, self._conn:
            record = self.get_template(flow_id)
            if record is None:
                raise KeyError(flow_id)
            if not _is_v3_workflow(record["workflow"]):
                raise ValueError("Project bindings require a V3 flow")
            updated_at = _now()
            self._conn.execute(
                "INSERT INTO project_flow_bindings (project_id, flow_id, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(project_id) DO UPDATE SET flow_id=excluded.flow_id, updated_at=excluded.updated_at",
                (project_id, flow_id, updated_at),
            )
            profile = self._conn.execute("SELECT record FROM project_profiles WHERE id=?", (project_id,)).fetchone()
            if profile:
                current = json.loads(profile["record"])
                current.update(revision=current["revision"] + 1, updated_at=updated_at)
                self._conn.execute("UPDATE project_profiles SET record=? WHERE id=?", (_encode(current), project_id))
            result = {"project_id": project_id, "flow_id": flow_id, "updated_at": updated_at}
            if update_roles is not None:
                result["role_overrides"] = update_roles(project_id)
            return result

    def _list_records(self, table):
        with self._lock:
            rows = self._conn.execute(f"SELECT record FROM {table} ORDER BY rowid")
            return [json.loads(row["record"]) for row in rows]

    def _get_record(self, table, record_id):
        with self._lock:
            row = self._conn.execute(
                f"SELECT record FROM {table} WHERE id = ?", (record_id,)
            ).fetchone()
            return json.loads(row["record"]) if row else None

    def _create_record(self, table, data, normalize, *, publish=None):
        record = normalize({"id": uuid4().hex, **data})
        with self._lock, self._conn:
            self._insert_record(table, record)
            if publish is not None:
                publish(record)
        return record

    def _insert_record(self, table, record):
        try:
            self._conn.execute(
                f"INSERT INTO {table} (id, record) VALUES (?, ?)",
                (record["id"], _encode(record)),
            )
        except sqlite3.IntegrityError as exc:
            raise ConflictError(f"ID already exists: {record['id']}") from exc

    def _update_record(self, table, record_id, data, merge, *, publish=None):
        with self._lock, self._conn:
            current = self._get_record(table, record_id)
            if current is None:
                raise KeyError(record_id)
            record = merge(current, {**data, "id": record_id})
            self._conn.execute(
                f"UPDATE {table} SET record = ? WHERE id = ?",
                (_encode(record), record_id),
            )
            if publish is not None:
                publish(record, data)
            return record

    def _delete_record(self, table, record_id):
        with self._lock, self._conn:
            result = self._conn.execute(f"DELETE FROM {table} WHERE id = ?", (record_id,))
            if not result.rowcount:
                raise KeyError(record_id)
        return True

    def list_model_cards(self):
        return [normalize_model_card(card) for card in self._list_records("model_cards")]

    def get_model_card(self, card_id):
        card = self._get_record("model_cards", card_id)
        return normalize_model_card(card) if card is not None else None

    def create_model_card(self, card, *, publish=None):
        return self._create_record("model_cards", card, normalize_model_card, publish=publish)

    def update_model_card(self, card_id, card, *, publish=None):
        return self._update_record(
            "model_cards", card_id, card,
            lambda current, changes: normalize_model_card(current, changes=changes),
            publish=publish,
        )

    def delete_model_card(self, card_id):
        return self._delete_record("model_cards", card_id)

    def list_templates(self, *, include_v3=False):
        records = self._list_records("templates")
        return records if include_v3 else [record for record in records if not _is_v3_workflow(record["workflow"])]

    def snapshot_templates_and_groups(self):
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                templates = self._list_records("templates")
                groups = self.flow_group_map()
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise
            return templates, groups

    def get_template(self, template_id):
        return self._get_record("templates", template_id)

    def create_template(self, template, *, group_ids=None):
        data, group_ids = _template_group_fields(template, group_ids)
        record = _normalize_stored_template({"id": uuid4().hex, **data})
        with self._lock, self._conn:
            self._insert_record("templates", record)
            self._sync_template_groups(record, group_ids)
        return record

    def update_template(self, template_id, template, *, group_ids=None):
        data, group_ids = _template_group_fields(template, group_ids)
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            current = self.get_template(template_id)
            if current is None:
                raise KeyError(template_id)
            workflow = current["workflow"]
            was_v3 = _is_v3_workflow(workflow)
            if was_v3 and data.keys() == {"name"} and group_ids is None:
                name = require_text(data["name"], "name")
                if name != current["name"] and any(
                    item["name"] == name and _is_v3_workflow(item["workflow"])
                    for item in self.list_templates(include_v3=True)
                ):
                    raise ConflictError(f"Workflow name already exists: {name}")
                record = {**current, "name": name, "workflow": {**workflow, "name": name}}
            else:
                record = _normalize_stored_template({**current, **data, "id": template_id})
            self._conn.execute(
                "UPDATE templates SET record = ? WHERE id = ?", (_encode(record), template_id),
            )
            self._sync_template_groups(record, group_ids, was_v3=was_v3)
        return record

    def delete_template(self, template_id):
        return self._delete_record("templates", template_id)

    def _sync_template_groups(self, record, group_ids, *, was_v3=False):
        flow_id = record["id"]
        if not _is_v3_workflow(record["workflow"]):
            if group_ids:
                raise ValueError("Flow groups require a V3 flow")
            if was_v3:
                self._replace_flow_groups(flow_id, [])
        elif group_ids is not None:
            self._replace_flow_groups(flow_id, group_ids)
        elif not was_v3:
            category = _legacy_flow_category(record)
            group_id = category if category and self.get_flow_group(category) else _default_flow_group(record)
            self._conn.execute(
                "INSERT INTO flow_group_members (group_id, flow_id) "
                "SELECT id, ? FROM flow_groups WHERE id = ?",
                (flow_id, group_id),
            )

    def list_flow_groups(self):
        with self._lock:
            return [dict(row) for row in self._conn.execute("SELECT id, name FROM flow_groups ORDER BY rowid")]

    def get_flow_group(self, group_id):
        with self._lock:
            row = self._conn.execute("SELECT id, name FROM flow_groups WHERE id = ?", (group_id,)).fetchone()
            return dict(row) if row else None

    def flow_group_map(self):
        with self._lock:
            memberships = {}
            for row in self._conn.execute(
                "SELECT flow_id, group_id FROM flow_group_members JOIN flow_groups ON id = group_id "
                "ORDER BY flow_groups.rowid"
            ):
                memberships.setdefault(row["flow_id"], []).append(row["group_id"])
            return memberships

    def create_flow_group(self, name):
        name = require_text(name, "name")
        if name in _RESERVED_FLOW_GROUP_NAMES:
            raise ValueError(f"Reserved flow group name: {name}")
        if "\0" in name:
            raise ValueError("Group name must not contain a null character")
        group_id = uuid4().hex
        with self._lock, self._conn:
            result = self._conn.execute(
                "INSERT INTO flow_groups (id, name) VALUES (?, ?) ON CONFLICT(name) DO NOTHING",
                (group_id, name),
            )
            if not result.rowcount:
                raise ConflictError(f"Flow group already exists: {name}")
        return {"id": group_id, "name": name}

    def delete_flow_group(self, group_id):
        return self._delete_record("flow_groups", _group_identifier(group_id, "group_id"))

    def _require_groupable_flow(self, flow_id):
        record = self.get_template(flow_id)
        if record is None:
            raise KeyError(flow_id)
        if not _is_v3_workflow(record["workflow"]):
            raise ValueError("Flow groups require a V3 flow")

    def _require_flow_group(self, group_id):
        if self.get_flow_group(group_id) is None:
            raise KeyError(group_id)

    def _flow_group_ids(self, flow_id):
        return [row["group_id"] for row in self._conn.execute(
            "SELECT group_id FROM flow_group_members JOIN flow_groups ON id = group_id "
            "WHERE flow_id = ? ORDER BY flow_groups.rowid", (flow_id,),
        )]

    def add_flow_to_group(self, group_id, flow_id):
        group_id = _group_identifier(group_id, "group_id")
        flow_id = _group_identifier(flow_id, "flow_id")
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            self._require_flow_group(group_id)
            self._require_groupable_flow(flow_id)
            self._conn.execute(
                "INSERT INTO flow_group_members (group_id, flow_id) VALUES (?, ?) "
                "ON CONFLICT(group_id, flow_id) DO NOTHING", (group_id, flow_id),
            )
            return self._flow_group_ids(flow_id)

    def remove_flow_from_group(self, group_id, flow_id):
        group_id = _group_identifier(group_id, "group_id")
        flow_id = _group_identifier(flow_id, "flow_id")
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            self._require_flow_group(group_id)
            self._require_groupable_flow(flow_id)
            self._conn.execute(
                "DELETE FROM flow_group_members WHERE group_id = ? AND flow_id = ?", (group_id, flow_id),
            )
            return self._flow_group_ids(flow_id)

    def _replace_flow_groups(self, flow_id, group_ids):
        for group_id in group_ids:
            self._require_flow_group(group_id)
        self._conn.execute("DELETE FROM flow_group_members WHERE flow_id = ?", (flow_id,))
        self._conn.executemany(
            "INSERT INTO flow_group_members (group_id, flow_id) VALUES (?, ?)",
            ((group_id, flow_id) for group_id in group_ids),
        )

    def set_flow_groups(self, flow_id, group_ids):
        flow_id = _group_identifier(flow_id, "flow_id")
        group_ids = _normalize_group_ids(group_ids)
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            self._require_groupable_flow(flow_id)
            self._replace_flow_groups(flow_id, group_ids)
            return self._flow_group_ids(flow_id)

    def export_workflow(self, data):
        workflow = data.get("workflow")
        name = data.get("name")
        description = data.get("description", "")
        with self._lock:
            if workflow is None and data.get("conversation_id") is not None:
                conversation_id = require_text(data["conversation_id"], "conversation_id")
                conversation = self.get_conversation(conversation_id)
                if conversation is None:
                    raise KeyError(conversation_id)
                workflow = conversation["workflow"]
                if name is None:
                    name = conversation["title"]
            name = require_text("Untitled workflow" if name is None else name, "name")
            if not isinstance(description, str):
                raise ValueError("description must be a string")
            _validate_portable_workflow(workflow)
            workflow = _portable_workflow(workflow)
            card_ids = dict.fromkeys(
                node_config(node)["model_card_id"]
                for node in workflow["nodes"] if node["type"] == "model"
            )
            catalog = {card["id"]: card for card in self.list_model_cards()}
            slots = []
            for card_id in filter(None, card_ids):
                card = catalog.get(card_id, {})
                slots.append({
                    "model_card_id": card_id,
                    **{field: card[field] for field in ("name", "provider", "model_id") if field in card},
                })
        return {
            "format_version": 2, "name": name, "description": description,
            "workflow": workflow, "model_slots": slots,
        }

    def import_workflow(self, data):
        bundle = data.get("bundle")
        if not isinstance(bundle, dict) or bundle.get("format_version") != 2:
            raise ValueError("bundle must be a version 2 workflow bundle")
        mapping = data.get("card_mapping", {})
        if not isinstance(mapping, dict) or any(
            not isinstance(old, str) or not old.strip()
            or not isinstance(local, str) or not local.strip()
            for old, local in mapping.items()
        ):
            raise ValueError("card_mapping must map source card IDs to local card IDs")
        save = data.get("save_as_template", False)
        if type(save) is not bool:
            raise ValueError("save_as_template must be a boolean")
        workflow = _portable_workflow(bundle.get("workflow"))
        _validate_portable_workflow(workflow)
        workflow = normalize_workflow(workflow)

        with self._lock:
            card_ids = {card["id"] for card in self.list_model_cards()}
            unmapped = []
            for node in workflow["nodes"]:
                if node["type"] != "model":
                    continue
                config = node["config"]
                card_id = mapping.get(config["model_card_id"], config["model_card_id"])
                config["model_card_id"] = card_id
                if "model_card_id" in node:
                    node["model_card_id"] = card_id
                if card_id not in card_ids:
                    unmapped.append({"node_id": node["id"], "model_card_id": card_id})
            result = {"workflow": workflow, "unmapped_nodes": unmapped}
            if save:
                result["template"] = self.create_template({
                    "name": bundle.get("name", "Imported workflow"),
                    "description": bundle.get("description", ""),
                    "workflow": workflow,
                })
        return result

    @staticmethod
    def _conversation(row):
        if row is None:
            return None
        return {**dict(row), "workflow": json.loads(row["workflow"])}

    def list_conversations(self):
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM conversations ORDER BY updated_at DESC, rowid DESC"
            )
            return [self._conversation(row) for row in rows]

    def get_conversation(self, conversation_id, *, include_turns=False):
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM conversations WHERE id = ?", (conversation_id,)
            ).fetchone()
            conversation = self._conversation(row)
            if conversation is not None and include_turns:
                conversation["turns"] = self.list_turns(conversation_id)
            return conversation

    def create_conversation(self, title="New conversation", workflow=None, *, template_id=None):
        if isinstance(title, dict):
            data = title
            title = data.get("title", "New conversation")
            workflow = data.get("workflow", workflow)
            template_id = data.get("template_id", template_id)
        self._validate_title(title)
        with self._lock, self._conn:
            if workflow is None:
                template = self.get_template(template_id or "direct_sol")
                if template is None and template_id is not None:
                    raise KeyError(template_id)
                if template is None:
                    defaults = (
                        DEFAULT_TEMPLATES.values()
                        if isinstance(DEFAULT_TEMPLATES, dict) else DEFAULT_TEMPLATES
                    )
                    template = next(record for record in defaults if record["id"] == "direct_sol")
                workflow = template["workflow"]
            workflow = normalize_workflow(require_legacy_conversation_workflow(workflow))
            conversation_id = uuid4().hex
            now = _now()
            self._conn.execute(
                "INSERT INTO conversations VALUES (?, ?, ?, 1, ?, ?)",
                (conversation_id, title.strip(), _encode(workflow), now, now),
            )
            return self.get_conversation(conversation_id)

    @staticmethod
    def _validate_title(title):
        if not isinstance(title, str) or not title.strip():
            raise ValueError("Conversation title must be a non-empty string.")

    def update_conversation(self, conversation_id, changes):
        with self._lock, self._conn:
            current = self.get_conversation(conversation_id)
            if current is None:
                raise KeyError(conversation_id)
            title = changes.get("title", current["title"])
            self._validate_title(title)
            version = changes.get("workflow_version")
            if version is not None:
                if type(version) is not int or version < 1:
                    raise ValueError("workflow_version must be a positive integer.")
                if version != current["workflow_version"]:
                    raise ConflictError("The workflow has changed. Reload the conversation.")
            workflow = current["workflow"]
            next_version = current["workflow_version"]
            if "workflow" in changes:
                workflow = normalize_workflow(require_legacy_conversation_workflow(changes["workflow"]))
                next_version += 1
            self._conn.execute(
                "UPDATE conversations SET title = ?, workflow = ?, workflow_version = ?, "
                "updated_at = ? WHERE id = ?",
                (title.strip(), _encode(workflow), next_version, _now(), conversation_id),
            )
            return self.get_conversation(conversation_id)

    def update_conversation_workflow(self, conversation_id, workflow, *, workflow_version=None):
        return self.update_conversation(
            conversation_id, {"workflow": workflow, "workflow_version": workflow_version}
        )

    def delete_conversation(self, conversation_id):
        return self._delete_record("conversations", conversation_id)

    def create_turn(self, conversation_id, turn=None, **fields):
        record = _redact_turn({
            **(turn or {}),
            **fields,
            "conversation_id": conversation_id,
        })
        record.setdefault("id", uuid4().hex)
        record.setdefault("created_at", _now())
        with self._lock, self._conn:
            self._append_turn(record)
        return record

    def _append_turn(self, record):
        try:
            self._conn.execute(
                "INSERT INTO turns (id, conversation_id, record) VALUES (?, ?, ?)",
                (record["id"], record["conversation_id"], _encode(record)),
            )
        except sqlite3.IntegrityError as exc:
            if self.get_conversation(record["conversation_id"]) is None:
                raise KeyError(record["conversation_id"]) from exc
            raise ConflictError(f"Turn ID already exists: {record['id']}") from exc

    def list_turns(self, conversation_id):
        with self._lock:
            rows = self._conn.execute(
                "SELECT record FROM turns WHERE conversation_id = ? ORDER BY rowid",
                (conversation_id,),
            )
            return [_redact_turn(json.loads(row["record"])) for row in rows]

    def get_turn(self, conversation_id, turn_id=None):
        with self._lock:
            if turn_id is None:
                row = self._conn.execute(
                    "SELECT record FROM turns WHERE id = ?", (conversation_id,)
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT record FROM turns WHERE conversation_id = ? AND id = ?",
                    (conversation_id, turn_id),
                ).fetchone()
            return _redact_turn(json.loads(row["record"])) if row else None

    def restore_turn_workflow(self, conv_id, turn_id):
        with self._lock, self._conn:
            turn = self.get_turn(conv_id, turn_id)
            if turn is None:
                raise KeyError(turn_id)
            self._conn.execute(
                "UPDATE conversations SET workflow = ?, workflow_version = workflow_version + 1, "
                "updated_at = ? WHERE id = ?",
                (_encode(turn["workflow_snapshot"]), _now(), conv_id),
            )
            return self.get_conversation(conv_id)

    def capture_run_context(self, conversation_id):
        with self._lock:
            conversation = self.get_conversation(conversation_id, include_turns=True)
            if conversation is None:
                raise KeyError(conversation_id)
            return conversation, {card["id"]: card for card in self.list_model_cards()}

    def set_redactor(self, *, registry=None, redactor=None):
        with self._lock:
            if registry is not None:
                self._registry = registry
            if redactor is not None:
                self._redactor = redactor

    def _redact_thread_data(self, value):
        if self._redactor is not None:
            return self._redactor(value)
        registry = self._registry if self._registry is not None else SharedRegistryBridge()
        return registry.redact_secrets(
            value, redact_keys=False, extra_cards=self.list_model_cards(),
        )

    def create_thread(self, title="New thread", *, project_id=None, workdir=None):
        title = require_text(title, "title")
        project_id = require_text(project_id, "project_id") if project_id is not None else None
        workdir = require_text(workdir, "workdir") if workdir is not None else None
        title, project_id, workdir = self._redact_thread_data([title, project_id, workdir])
        thread_id, now = uuid4().hex, _now()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO shared_threads (thread_id, title, project_id, workdir, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (thread_id, title, project_id, workdir, now, now),
            )
            return self.get_thread(thread_id)

    def history_thread(self, title, reference):
        """Create a shared thread once per archive position, without fabricating a workflow turn."""
        title, reference = self._redact_thread_data([require_text(title, "title"), reference])
        anchor = reference["cid"], reference["line"], reference["snapshot"]
        with self._lock, self._conn:
            # Serialise lookup and insertion across different MCP processes.
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT thread_id FROM shared_thread_history WHERE cid=? AND source_line=? AND snapshot=?",
                anchor,
            ).fetchone()
            if row is not None:
                return row["thread_id"], True
            thread_id, now = uuid4().hex, _now()
            self._conn.execute(
                "INSERT INTO shared_threads (thread_id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (thread_id, title, now, now),
            )
            self._conn.execute(
                "INSERT INTO shared_thread_history (thread_id, cid, source_line, snapshot, reference) "
                "VALUES (?, ?, ?, ?, ?)", (thread_id, *anchor, _encode(reference)),
            )
            return thread_id, False

    def list_threads(self):
        with self._lock:
            rows = self._conn.execute("SELECT * FROM shared_threads ORDER BY updated_at DESC, rowid DESC")
            return [dict(row) for row in rows]

    def get_thread(self, thread_id, *, include_entries=True, limit=None):
        if limit is not None and (type(limit) is not int or limit < 0):
            raise ValueError("limit must be a non-negative integer")
        with self._lock:
            row = self._conn.execute("SELECT * FROM shared_threads WHERE thread_id = ?", (thread_id,)).fetchone()
            if row is None:
                return None
            thread = dict(row)
            if include_entries:
                packet = self._conn.execute("SELECT record FROM project_handoffs WHERE id=?", (thread_id,)).fetchone()
                if packet:
                    thread["handoff"] = json.loads(packet["record"])
                source = self._conn.execute(
                    "SELECT reference FROM shared_thread_history WHERE thread_id=?", (thread_id,),
                ).fetchone()
                if source is not None:
                    thread["history_reference"] = json.loads(source["reference"])
                if packet or source:
                    from .history_links import filter_thread
                    filter_thread(self, thread)
                rows = self._conn.execute(
                    "SELECT * FROM shared_thread_entries WHERE thread_id = ? "
                    "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                    (thread_id, -1 if limit is None else limit),
                )
                thread["entries"] = [{**entry, "deliverables": json.loads(entry["deliverables"])} for entry in rows]
            return thread

    def rename_thread(self, thread_id, title):
        title = self._redact_thread_data(require_text(title, "title"))
        with self._lock, self._conn:
            result = self._conn.execute(
                "UPDATE shared_threads SET title = ?, updated_at = ? WHERE thread_id = ?",
                (title, _now(), thread_id),
            )
            if not result.rowcount:
                raise KeyError(thread_id)
            return self.get_thread(thread_id, include_entries=False)

    def clear_thread_entries(self, thread_id):
        with self._lock, self._conn:
            result = self._conn.execute(
                "UPDATE shared_threads SET updated_at = ? WHERE thread_id = ?", (_now(), thread_id),
            )
            if not result.rowcount:
                raise KeyError(thread_id)
            self._conn.execute("DELETE FROM shared_thread_history WHERE thread_id = ?", (thread_id,))
            self._conn.execute("DELETE FROM project_handoffs WHERE id = ?", (thread_id,))
            return self._conn.execute("DELETE FROM shared_thread_entries WHERE thread_id = ?", (thread_id,)).rowcount

    def delete_thread(self, thread_id):
        with self._lock, self._conn:
            result = self._conn.execute("DELETE FROM shared_threads WHERE thread_id = ?", (thread_id,))
            if not result.rowcount:
                raise KeyError(thread_id)
            return True

    def _append_thread_entry(self, record, entry):
        fields = self._redact_thread_data({
            field: entry[field] for field in ("flow_name", "harness", "user_message", "summary", "deliverables")
        })
        flow_id = self._redact_thread_data(record["flow_id"])
        now = _now()
        result = self._conn.execute(
            "INSERT INTO shared_thread_entries (entry_id, thread_id, session_id, flow_id, flow_name, turn, "
            "harness, user_message, summary, deliverables, created_at) "
            "SELECT ?, thread_id, ?, ?, ?, ?, ?, ?, ?, ?, ? FROM shared_threads WHERE thread_id = ? "
            "ON CONFLICT(session_id, turn) DO NOTHING",
            (uuid4().hex, record["session_id"], flow_id, fields["flow_name"][:160], entry["turn"],
             fields["harness"][:64], fields["user_message"][:320], fields["summary"][:640],
             _encode([item[:256] for item in fields["deliverables"][:4]]), now, entry["thread_id"]),
        )
        if result.rowcount:
            self._conn.execute(
                "UPDATE shared_threads SET updated_at = ? WHERE thread_id = ?", (now, entry["thread_id"]),
            )

    @staticmethod
    def _v3_session(row):
        if row is None:
            return None
        if row["schema_version"] != _V3_SESSION_TABLE_VERSION:
            raise ValueError("Unsupported V3 session schema version")
        return {
            "session_id": row["session_id"], "revision": row["revision"], "flow_id": row["flow_id"],
            "workflow_snapshot": json.loads(row["workflow_snapshot"]), "status": row["status"],
            "checkpoint_id": row["checkpoint_id"], "checkpoint": json.loads(row["checkpoint_json"]),
            "trace": json.loads(row["trace_json"]), "active_bindings": json.loads(row["active_bindings_json"]),
            "output": json.loads(row["output_json"]), "metadata": json.loads(row["metadata_json"]),
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _v3_session_values(record):
        return (
            record["flow_id"], _encode(record["workflow_snapshot"]), record["status"], record.get("checkpoint_id"),
            _encode(record.get("checkpoint")), _encode(record.get("trace", [])),
            _encode(record.get("active_bindings", {})), _encode(record.get("output")),
            _encode(record["metadata"]), _now(),
        )

    def _sync_task_control(self, record, revision):
        # Publish and retire the control row in the same transaction as the session.
        self._conn.execute("DELETE FROM task_controls WHERE session_id=?", (record["session_id"],))
        if record["status"] == "running" and record["metadata"].get("task_mode"):
            task_control.validate_claim(self)
            self._conn.execute(
                "INSERT INTO task_controls(session_id,revision) VALUES (?,?)",
                (record["session_id"], revision),
            )

    def create_v3_session(self, record):
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO v3_sessions (session_id, schema_version, revision, flow_id, workflow_snapshot, "
                "status, checkpoint_id, checkpoint_json, trace_json, active_bindings_json, output_json, "
                "metadata_json, updated_at) VALUES (?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (record["session_id"], _V3_SESSION_TABLE_VERSION, *self._v3_session_values(record)),
            )
            # INSERT has acquired the SQLite writer lock. Validate the pinned
            # source in the same transaction before publishing a worker claim.
            link = record["metadata"].get("reuse")
            if link and link["kind"] == "linked" and not self._conn.execute(
                "SELECT 1 FROM v3_sessions WHERE session_id=? AND revision=? AND status='completed'",
                (link["session_id"], link["revision"]),
            ).fetchone():
                raise ConflictError("复用来源已变化，请重新核对原会话。")
            self._sync_task_control(record, 0)
            return self.get_v3_session(record["session_id"])

    def update_v3_session(self, record, *, expected_revision, thread_entry=None, stop_metrics=False, inactive_since=None):
        """Compare and swap before a runner can execute a claimed checkpoint."""
        with self._lock, self._conn:
            result = self._conn.execute(
                "UPDATE v3_sessions SET revision = revision + 1, flow_id = ?, workflow_snapshot = ?, status = ?, "
                "checkpoint_id = ?, checkpoint_json = ?, trace_json = ?, active_bindings_json = ?, output_json = ?, "
                "metadata_json = ?, updated_at = ? WHERE session_id = ? AND revision = ? "
                "AND (? IS NULL OR NOT EXISTS (SELECT 1 FROM node_metrics n "
                "WHERE n.session_id = v3_sessions.session_id AND n.status = 'running' "
                "AND (julianday(n.updated_at) > julianday(?) "
                "OR julianday(n.created_at) + n.latency_ms / 86400000.0 > julianday(?))))",
                (*self._v3_session_values(record), record["session_id"], expected_revision,
                 inactive_since, inactive_since, inactive_since),
            )
            if result.rowcount != 1:
                raise ConflictError("Session changed concurrently. Fetch its current checkpoint.")
            self._sync_task_control(record, expected_revision + 1)
            if stop_metrics:
                metadata = record["metadata"]
                stopped = self._stop_session_metrics(
                    record["session_id"], record["status"], metadata["finished_at"], metadata["error_message"],
                )
                if stopped:
                    self._conn.execute("UPDATE v3_sessions SET trace_json = ? WHERE session_id = ?", (
                        _encode([*record["trace"], *stopped]), record["session_id"],
                    ))
            if thread_entry is not None and record["status"] in {"completed", "partial"}:
                self._append_thread_entry(record, thread_entry)
            return self.get_v3_session(record["session_id"])

    def get_v3_session(self, session_id):
        with self._lock:
            row = self._conn.execute("SELECT * FROM v3_sessions WHERE session_id = ?", (session_id,)).fetchone()
            return self._v3_session(row)

    def list_v3_sessions(self, *, running_only=False):
        where = "WHERE status = 'running' " if running_only else ""
        with self._lock:
            rows = self._conn.execute(f"SELECT * FROM v3_sessions {where}ORDER BY updated_at DESC, rowid DESC")
            return [self._v3_session(row) for row in rows]

    def _stop_session_metrics(self, session_id, status, finished_at, error_message):
        rows = self._conn.execute(
            "SELECT * FROM node_metrics WHERE session_id = ? AND status = 'running'", (session_id,),
        ).fetchall()
        stopped = []
        for row in rows:
            latency_ms = metric_elapsed_ms(row["created_at"], finished_at, row["latency_ms"])
            self._conn.execute(
                "UPDATE node_metrics SET status = ?, finished_at = ?, updated_at = ?, latency_ms = ?, error_message = ? "
                "WHERE id = ?", (status, finished_at, _now(), latency_ms, error_message, row["id"]),
            )
            stopped.append({
                "node_id": row["node_id"], "type": row["node_type"], "event": status, "metric_id": row["id"],
                "started_at": row["created_at"], "finished_at": finished_at, "latency_ms": latency_ms,
                "error_message": error_message,
                "binding": {key: row[key] for key in ("role", "card_id", "model_id", "provider", "effort")},
                "usage": {key: row[key] for key in (
                    "input_tokens", "cached_input_tokens", "uncached_input_tokens", "output_tokens",
                    "reasoning_tokens", "total_tokens",
                )},
                "prompt_chars": row["prompt_chars"], "output_chars": row["output_chars"],
            })
        return stopped

    def list_running_node_metrics(self, *, session_id=None, unattached=False):
        sql = "SELECT n.* FROM node_metrics n WHERE n.status = 'running'"
        params = ()
        if session_id is not None:
            sql += " AND n.session_id = ?"
            params = (session_id,)
        if unattached:
            sql += " AND NOT EXISTS (SELECT 1 FROM v3_sessions s WHERE s.session_id = n.session_id AND s.status = 'running')"
        with self._lock:
            return [dict(row) for row in self._conn.execute(sql, params)]

    def interrupt_unattached_metric(self, row, *, finished_at, error_message):
        latency_ms = metric_elapsed_ms(row["created_at"], finished_at, row["latency_ms"])
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE node_metrics SET status = 'interrupted', finished_at = ?, updated_at = ?, "
                "latency_ms = ?, error_message = ? WHERE id = ? AND status = 'running' AND updated_at IS ? "
                "AND latency_ms = ? "
                "AND NOT EXISTS (SELECT 1 FROM v3_sessions s WHERE s.session_id = node_metrics.session_id "
                "AND s.status = 'running')",
                (finished_at, _now(), latency_ms, error_message, row["id"], row["updated_at"], row["latency_ms"]),
            )

    def record_node_metric(self, metric, *, session_revision=None):
        now = _now()
        status = str(metric.get("status") or "completed")
        record = {
            "id": str(metric.get("id") or uuid4().hex),
            "session_id": str(metric.get("session_id") or ""),
            "flow_id": str(metric.get("flow_id") or ""),
            "flow_name": str(metric.get("flow_name") or ""),
            "node_id": str(metric.get("node_id") or ""),
            "node_label": str(metric.get("node_label") or ""),
            "node_type": str(metric.get("node_type") or "model"),
            "role": str(metric.get("role") or ""),
            "card_id": str(metric.get("card_id") or ""),
            "model_id": str(metric.get("model_id") or ""),
            "provider": str(metric.get("provider") or ""),
            "effort": str(metric.get("effort") or ""),
            "status": status,
            "input_tokens": max(0, int(metric.get("input_tokens") or 0)),
            "cached_input_tokens": max(0, int(metric.get("cached_input_tokens") or 0)),
            "uncached_input_tokens": max(0, int(metric.get("uncached_input_tokens") or 0)),
            "output_tokens": max(0, int(metric.get("output_tokens") or 0)),
            "reasoning_tokens": max(0, int(metric.get("reasoning_tokens") or 0)),
            "total_tokens": max(0, int(metric.get("total_tokens") or 0)),
            "prompt_chars": max(0, int(metric.get("prompt_chars") or 0)),
            "output_chars": max(0, int(metric.get("output_chars") or 0)),
            "latency_ms": max(0, int(metric.get("latency_ms") or 0)),
            "error_message": str(metric.get("error_message") or ""),
            "created_at": str(metric.get("created_at") or now),
            "worker_pid": metric.get("worker_pid"),
            "worker_host": metric.get("worker_host"),
            "worker_start_id": metric.get("worker_start_id"),
            "updated_at": now,
            "finished_at": None if status == "running" else str(metric.get("finished_at") or now),
            "recovery_timeout_s": metric.get("recovery_timeout_s"),
        }
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO node_metrics (id, session_id, flow_id, flow_name, node_id, node_label, node_type, "
                "role, card_id, model_id, provider, effort, status, input_tokens, cached_input_tokens, "
                "uncached_input_tokens, output_tokens, reasoning_tokens, total_tokens, prompt_chars, "
                "output_chars, latency_ms, error_message, created_at, worker_pid, worker_host, worker_start_id, "
                "updated_at, finished_at, recovery_timeout_s) "
                "SELECT :id, :session_id, :flow_id, :flow_name, :node_id, :node_label, :node_type, "
                ":role, :card_id, :model_id, :provider, :effort, :status, :input_tokens, :cached_input_tokens, "
                ":uncached_input_tokens, :output_tokens, :reasoning_tokens, :total_tokens, :prompt_chars, "
                ":output_chars, :latency_ms, :error_message, :created_at, :worker_pid, :worker_host, :worker_start_id, "
                ":updated_at, :finished_at, :recovery_timeout_s "
                "WHERE :revision IS NULL OR EXISTS (SELECT 1 FROM v3_sessions WHERE session_id = :session_id "
                "AND status = 'running' AND revision = :revision) "
                "ON CONFLICT(id) DO UPDATE SET "
                "status = excluded.status, "
                "input_tokens = excluded.input_tokens, "
                "cached_input_tokens = excluded.cached_input_tokens, "
                "uncached_input_tokens = excluded.uncached_input_tokens, "
                "output_tokens = excluded.output_tokens, "
                "reasoning_tokens = excluded.reasoning_tokens, "
                "total_tokens = excluded.total_tokens, "
                "prompt_chars = excluded.prompt_chars, "
                "output_chars = excluded.output_chars, "
                "latency_ms = excluded.latency_ms, "
                "error_message = excluded.error_message, "
                "updated_at = excluded.updated_at, finished_at = excluded.finished_at "
                "WHERE node_metrics.status NOT IN ('interrupted', 'cancelled')",
                {**record, "revision": session_revision},
            )
        return record

    def list_node_metrics(self, *, session_id=None, flow_id=None, card_id=None, limit=500):
        if type(limit) is not int or limit < 1 or limit > 2000:
            raise ValueError("limit must be an integer between 1 and 2000")
        clauses = []
        params = []
        for col, val in (("session_id", session_id), ("flow_id", flow_id), ("card_id", card_id)):
            if val is not None:
                text = require_text(val, col)
                clauses.append(f"n.{col} = ?")
                params.append(text)
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                "SELECT n.*, s.status AS session_status, "
                "json_extract(s.metadata_json, '$.finished_at') AS session_finished_at "
                "FROM node_metrics n LEFT JOIN v3_sessions s ON s.session_id = n.session_id "
                f"{where}ORDER BY n.created_at DESC, n.rowid DESC LIMIT ?",
                (*params, limit),
            )
            return [dict(row) for row in rows]

    def clear_node_metrics(self, *, session_id=None):
        with self._lock, self._conn:
            if session_id is not None:
                sid = require_text(session_id, "session_id")
                self._conn.execute("DELETE FROM node_metrics WHERE session_id = ?", (sid,))
            else:
                self._conn.execute("DELETE FROM node_metrics")
        return True
