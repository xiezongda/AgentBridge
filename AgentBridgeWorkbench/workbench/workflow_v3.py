"""Declarative v3 workflow validation, capability compilation and execution."""

from bisect import bisect_left, bisect_right
from collections import deque
from collections.abc import Mapping
from contextvars import copy_context
from copy import deepcopy
from datetime import UTC, datetime
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
from inspect import Parameter, signature
import json
from math import isfinite
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from tempfile import NamedTemporaryFile, gettempdir
from threading import Lock
import time
from uuid import uuid4

from . import task_control
from .adapters import AdapterRegistry, agy_prompt_fits, _agy_prompt_note, AGY_TEXT_ONLY_RETRY_NOTE
from .graph import REFERENCE_SCOPE, build_node_prompt, thread_model_nodes, validate_v3_options, validate_workflow
from .models import (
    DEFAULT_SCHEDULE, SCHEDULE_MINIMUMS, WORKSPACE_DEFAULTS, is_integer_at_least, model_timeout_s,
    normalize_workflow,
)
from .telemetry import normalize_usage, sanitize_error_text
from .tool_plugins import (
    PAPER_STYLE_WRITE, ToolPluginRegistry, is_safe_run_id, validate_verification_commands, validate_zotero_apply,
)


CAPABILITY_PRESETS = {
    "read_only": {
        "agy_cli": {"agy_mode": "plan", "enable_plugins_and_skills": False},
        "codex_cli": {"sandbox_mode": "read-only", "codex_trust": False},
        "tool_policy": {"local_access": False, "workspace_write": False},
    },
    "workspace_edit": {
        "agy_cli": {"agy_mode": "accept-edits", "enable_plugins_and_skills": False},
        "codex_cli": {"sandbox_mode": "workspace-write", "codex_trust": False},
        "tool_policy": {"local_access": False, "workspace_write": True},
    },
    "local_tool_access": {
        "agy_cli": {"agy_mode": "plan", "enable_plugins_and_skills": False},
        "codex_cli": {"sandbox_mode": "read-only", "codex_trust": False},
        "tool_policy": {"local_access": True, "workspace_write": False},
    },
}

NODE_TYPES = frozenset({"user_input", "context", "model", "tool", "human_gate", "router", "final_output"})
DECISIONS = ("approve", "reject", "revise")
_MISSING = object()
_ROLE_ID = re.compile(r"[a-z][a-z0-9_]*")
_FENCE = re.compile(r"(?m)^[ \t]{0,3}(`{3,}|~{3,})([^\r\n]*)\r?$")
_APPROVAL_SCHEMA = "readonly_record_v1"
_JOURNAL_STYLE = "journal_style_context"
_SHA256 = re.compile(r"[0-9a-f]{64}")
_PAPER_TRANSACTION_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "paper_revision_tx.py"
_PAPER_TRANSACTION_IMPORT_LOCK = Lock()
_PERMISSION_FIELDS = {
    "agy_mode": ("agy_cli", "agy_mode"),
    "enable_plugins_and_skills": ("agy_cli", "enable_plugins_and_skills"),
    "sandbox_mode": ("codex_cli", "sandbox_mode"),
    "sandbox_mode_override": ("codex_cli", "sandbox_mode"),
    "codex_trust": ("codex_cli", "codex_trust"),
    "local_access": ("tool_policy", "local_access"),
    "workspace_write": ("tool_policy", "workspace_write"),
}
_LOCKED_WORKSPACE_FIELDS = {
    key: value for key, value in WORKSPACE_DEFAULTS.items()
    if key not in {*_PERMISSION_FIELDS, "workdir"}
}
_CONFIG_FIELDS = frozenset({
    "role", "card_id", "model_card_id", "effort_override", "system_prompt", "include_history",
    "history_turns", "input_order", "timeout_s_override", "max_retries_override", "reuse_agy_session",
    "project_id", "profile", "tool_name",
    "payload", "requires_gates", "prompt", "prompt_summary", "field", "field_type", "routes",
    "default", "requires_verifier", "verification_commands", "inputs", "text", "data", "capability_preset", "expert_overrides", "workspace",
    "workdir", "parse_wrapped_json", "include_thread_context", "validate_resolved_card", "allowed_providers",
    "require_checkpoint_id", "approval_handoff", "write_result_validation",
    "paper_intake", "paper_preflight", "paper_local_rework", "paper_approval_only",
    *_PERMISSION_FIELDS, *_LOCKED_WORKSPACE_FIELDS,
})
_UNSUPPORTED_OVERRIDE_FIELDS = frozenset({
    "capabilities", "capability_overrides", "permissions", "permission_overrides", "workspace_overrides",
    "allow_shell", "allow_write", "allow_mutation", "full_access", "shell", "mutation",
})


def _text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a nonempty string")
    return value.strip()


def _json_data(value):
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError("Expected serializable JSON data") from exc


def _prompt_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def compile_capability_preset(name, expert_overrides=None):
    """Allow preset values and explicit reductions of their permissions."""
    if not isinstance(name, str) or name not in CAPABILITY_PRESETS:
        raise ValueError(f"Unknown capability preset: {name!r}")
    settings = deepcopy(CAPABILITY_PRESETS[name])
    if expert_overrides is None:
        return settings
    if not isinstance(expert_overrides, dict):
        raise ValueError("expert_overrides must be an object")
    for group, values in expert_overrides.items():
        if group in _PERMISSION_FIELDS:
            provider, key = _PERMISSION_FIELDS[group]
            values = {key: values}
        elif group in settings and isinstance(values, dict):
            provider = group
        else:
            raise ValueError(f"Override {group} is unavailable under the {name} preset")
        for key, value in values.items():
            baseline = CAPABILITY_PRESETS["read_only"][provider].get(key, _MISSING)
            current = settings[provider].get(key, _MISSING)
            if not any(type(value) is type(option) and value == option for option in (baseline, current)):
                raise ValueError(f"Override {provider}.{key} exceeds the {name} preset")
            settings[provider][key] = value
    return settings


def _workspace(value, label):
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    for key, setting in value.items():
        if key == "workdir":
            if setting is not None:
                _text(setting, f"{label}.workdir")
        elif key not in _PERMISSION_FIELDS and (
            key not in _LOCKED_WORKSPACE_FIELDS or setting != _LOCKED_WORKSPACE_FIELDS[key]
        ):
            raise ValueError(f"{label}.{key} is unavailable under v3 capability presets")
    return value


def _capabilities(workflow, config):
    preset = config.get("capability_preset", workflow.get("capability_preset", "read_only"))
    if workflow.get("capability_preset") == "read_only" and preset != "read_only":
        raise ValueError("A node cannot widen a workflow's read_only preset")
    settings = compile_capability_preset(preset)
    for source in (
        {key: workflow[key] for key in _PERMISSION_FIELDS if key in workflow},
        {key: value for key, value in _workspace(workflow.get("workspace"), "Workflow workspace").items() if key in _PERMISSION_FIELDS},
        workflow.get("expert_overrides"),
        {key: config[key] for key in _PERMISSION_FIELDS if key in config},
        {key: value for key, value in _workspace(config.get("workspace"), "Node workspace").items() if key in _PERMISSION_FIELDS},
        config.get("expert_overrides"),
    ):
        narrowed = compile_capability_preset(preset, source)
        # Layers can narrow permissions. A later layer cannot undo an earlier reduction.
        for group, values in settings.items():
            for key in values:
                if narrowed[group][key] == CAPABILITY_PRESETS["read_only"][group][key]:
                    values[key] = narrowed[group][key]
    return settings


def _graph(workflow):
    nodes = {node["id"]: node for node in workflow["nodes"]}
    incoming = {node_id: [] for node_id in nodes}
    outgoing = {node_id: [] for node_id in nodes}
    for edge in workflow["edges"]:
        source, target = edge["source"], edge["target"]
        incoming[target].append(source)
        outgoing[source].append(target)
    degree = {node_id: len(sources) for node_id, sources in incoming.items()}
    ready = deque(node_id for node_id in nodes if degree[node_id] == 0)
    order = []
    while ready:
        node_id = ready.popleft()
        order.append(node_id)
        for target in outgoing[node_id]:
            degree[target] -= 1
            if degree[target] == 0:
                ready.append(target)
    if len(order) != len(nodes):
        raise ValueError("Workflow contains a cycle")
    return nodes, incoming, outgoing, order


def _reachable_execution_nodes(nodes, incoming, order, active, state):
    """Follow known router decisions and keep paths through pending gates eligible."""
    reachable = set()
    skipped = set(state["skipped"])
    routes, decisions = state["route_targets"], state["decisions"]
    for node_id in order:
        if node_id not in active or node_id in skipped:
            continue
        sources = incoming[node_id]
        if sources and not any(
            source in reachable
            and (nodes[source]["type"] != "router" or routes.get(source) == node_id)
            for source in sources
        ):
            continue
        if any(gate not in reachable or decisions.get(gate, {}).get("decision", "approve") != "approve"
               for gate in nodes[node_id]["config"].get("requires_gates", [])):
            continue
        reachable.add(node_id)
    return reachable


def _validate_node(node, workflow):
    if not isinstance(node, dict):
        raise ValueError("Each node must be an object")
    node_id = _text(node.get("id"), "Node id")
    if node_id != node["id"]:
        raise ValueError("Node id must not have surrounding whitespace")
    kind = node.get("type")
    if not isinstance(kind, str) or kind not in NODE_TYPES:
        raise ValueError(f"Node {node_id}: unknown node type")
    raw_config = node.get("config", {})
    if not isinstance(raw_config, dict):
        raise ValueError(f"Node {node_id}: config must be an object")
    if extra := (node.keys() | raw_config.keys()) & _UNSUPPORTED_OVERRIDE_FIELDS:
        raise ValueError(f"Node {node_id}: unsupported permission settings {', '.join(sorted(extra))}")
    inline_config = {key: node[key] for key in _CONFIG_FIELDS if key in node}
    for key in {*_PERMISSION_FIELDS, *_LOCKED_WORKSPACE_FIELDS, "capability_preset", "workspace", "expert_overrides"}:
        if key in inline_config and key in raw_config and inline_config[key] != raw_config[key]:
            raise ValueError(f"Node {node_id}: conflicting {key} settings")
    config = {**inline_config, **raw_config}
    node["config"] = config
    if "label" in node and not isinstance(node["label"], str):
        raise ValueError(f"Node {node_id}: label must be a string")
    _workspace({key: config[key] for key in {"workdir", *_LOCKED_WORKSPACE_FIELDS} if key in config}, f"Node {node_id}")
    _capabilities(workflow, config)
    if kind == "model":
        if "card_id" not in config and config.get("model_card_id"):
            config["card_id"] = config["model_card_id"]
        if config.get("effort_override") in (None, ""):
            config.pop("effort_override", None)
        for key in ("card_id", "effort_override", "project_id", "profile"):
            if key in config:
                _text(config[key], f"Model {node_id} {key}")
        role = config.get("role")
        if role in (None, ""):
            if not config.get("card_id"):
                raise ValueError(f"Model {node_id}: a role or card_id is required")
            config.pop("role", None)
        elif not isinstance(role, str) or not _ROLE_ID.fullmatch(role):
            raise ValueError(f"Model {node_id}: role must be a lowercase ASCII identifier")
        if "system_prompt" not in config and "prompt" in config:
            config["system_prompt"] = config["prompt"]
        if not isinstance(config.get("system_prompt", ""), str):
            raise ValueError(f"Model {node_id}: system_prompt must be a string")
        if type(config.get("include_history", True)) is not bool:
            raise ValueError(f"Model {node_id}: include_history must be a boolean")
        for key, minimum in (("timeout_s_override", 1), ("history_turns", 0)):
            if key in config and (type(config[key]) is not int or config[key] < minimum):
                raise ValueError(f"Model {node_id}: {key} must be an integer >= {minimum}")
        retries = config.get("max_retries_override")
        if retries is not None and not is_integer_at_least(retries, 0):
            raise ValueError(f"Model {node_id}: max_retries_override must be an integer >= 0")
        order = config.get("input_order", [])
        if not isinstance(order, list) or not all(isinstance(item, str) for item in order):
            raise ValueError(f"Model {node_id}: input_order must be an array of node IDs")
        for key in ("paper_intake", "paper_approval_only"):
            if key in config and type(config[key]) is not bool:
                raise ValueError(f"Model {node_id}: {key} must be a boolean")
        if config.get("paper_approval_only") and (
            config.get("approval_handoff") != _APPROVAL_SCHEMA or config.get("write_result_validation") != "receipt_v1"
        ):
            raise ValueError(f"Model {node_id}: paper_approval_only requires a frozen approval and receipt validation")
    elif kind == "tool":
        _text(config.get("tool_name"), f"Tool {node_id} tool_name")
        if not isinstance(config.get("payload", {}), dict):
            raise ValueError(f"Tool {node_id}: payload must be an object")
        if "verification_commands" in config:
            if config["tool_name"] != "run_verifier":
                raise ValueError(f"Tool {node_id}: verification_commands requires run_verifier")
            validate_verification_commands(config["verification_commands"])
    elif kind == "human_gate":
        config["prompt"] = _text(config.get("prompt", config.get("prompt_summary", node.get("label"))), f"Gate {node_id} prompt")
        if "paper_local_rework" in config:
            rework = config["paper_local_rework"]
            if not isinstance(rework, dict) or rework.keys() != {"router", "target"}:
                raise ValueError(f"Gate {node_id}: paper_local_rework requires router and target IDs")
            for key in rework:
                _text(rework[key], f"Gate {node_id} paper_local_rework {key}")
    elif kind == "router":
        field = _text(config.get("field"), f"Router {node_id} field")
        if any(not part for part in field.split(".")):
            raise ValueError(f"Router {node_id}: invalid field path")
        if config.get("field_type") not in (None, "boolean", "number", "string", "null"):
            raise ValueError(f"Router {node_id}: unknown field_type")
        if not isinstance(config.get("routes"), dict) or not config["routes"]:
            raise ValueError(f"Router {node_id}: routes must be a nonempty object")
        if "paper_preflight" in config and config["paper_preflight"] not in (
            "partition", "revision", "direct_apply", "local_rework",
        ):
            raise ValueError(f"Router {node_id}: invalid paper_preflight")


def _validate_prior_sections(workflow, nodes):
    field = "prior_sections_context"
    settings = workflow[field]
    keys = {"max_chars", "adjacent_excerpt_chars", "producers", "consumers"}
    if not isinstance(settings, dict) or settings.keys() != keys:
        raise ValueError(f"{field} requires max_chars, adjacent_excerpt_chars, producers and consumers")
    for key in ("max_chars", "adjacent_excerpt_chars"):
        if not is_integer_at_least(settings[key], 1):
            raise ValueError(f"{field}.{key} must be a positive integer")
    if settings["adjacent_excerpt_chars"] > settings["max_chars"]:
        raise ValueError(f"{field}.adjacent_excerpt_chars must not exceed max_chars")
    if "legacy_v2" in workflow or not workflow.get("schedule", {}).get("fail_on_compaction"):
        raise ValueError(f"{field} requires V3 fail_on_compaction")
    intake = nodes.get("sol_intake", {})
    if intake.get("type") != "model" or not intake["config"].get("paper_intake"):
        raise ValueError(f"{field} requires the sol_intake paper_intake model")
    for key in ("producers", "consumers"):
        ids = settings[key]
        if (not isinstance(ids, list) or not all(isinstance(item, str) for item in ids)
                or len(set(ids)) != len(ids)):
            raise ValueError(f"{field}.{key} must be a list of distinct model node IDs")
        for node_id in ids:
            node = nodes.get(node_id, {})
            config = node.get("config", {})
            capabilities = _capabilities(workflow, config)
            if (node.get("type") != "model" or config.get("paper_approval_only")
                    or config.get("approval_handoff") or config.get("paper_intake")
                    or capabilities["codex_cli"]["sandbox_mode"] != "read-only"
                    or capabilities["agy_cli"]["agy_mode"] != "plan"
                    or (key == "producers" and not config.get("parse_wrapped_json"))):
                raise ValueError(f"{field}.{key} cannot use node {node_id!r}")
    if not set(settings["producers"]).issubset(settings["consumers"]):
        raise ValueError(f"{field}.producers must also be consumers")


def _validate_journal_style(workflow, nodes):
    settings = workflow[_JOURNAL_STYLE]
    if not isinstance(settings, dict) or settings.keys() != {"max_chars", "consumers"}:
        raise ValueError(f"{_JOURNAL_STYLE} requires max_chars and consumers")
    if not is_integer_at_least(settings["max_chars"], 1):
        raise ValueError(f"{_JOURNAL_STYLE}.max_chars must be a positive integer")
    if "legacy_v2" in workflow or not workflow.get("schedule", {}).get("fail_on_compaction"):
        raise ValueError(f"{_JOURNAL_STYLE} requires V3 fail_on_compaction")
    intake = nodes.get("sol_intake", {})
    if intake.get("type") != "model" or not intake["config"].get("paper_intake"):
        raise ValueError(f"{_JOURNAL_STYLE} requires the sol_intake paper_intake model")
    consumers = settings["consumers"]
    if (not isinstance(consumers, list) or not consumers or not all(isinstance(item, str) for item in consumers)
            or len(set(consumers)) != len(consumers)):
        raise ValueError(f"{_JOURNAL_STYLE}.consumers must be a nonempty list of distinct model node IDs")
    for node_id in consumers:
        node = nodes.get(node_id, {})
        config = node.get("config", {})
        capabilities = _capabilities(workflow, config)
        if (node.get("type") != "model" or config.get("paper_intake")
                or config.get("paper_approval_only") or config.get("approval_handoff")
                or capabilities["codex_cli"]["sandbox_mode"] != "read-only"
                or capabilities["agy_cli"]["agy_mode"] != "plan"):
            raise ValueError(f"{_JOURNAL_STYLE}.consumers cannot use node {node_id!r}")


def validate_workflow_v3(workflow):
    """Return a validated copy with canonical node configuration and gate references."""
    if not isinstance(workflow, dict) or type(workflow.get("format_version")) is not int or workflow["format_version"] != 3:
        raise ValueError("Workflow must be an object with format_version 3")
    workflow = _json_data(workflow)
    workflow.setdefault("name", "Untitled workflow")
    _text(workflow["name"], "Workflow name")
    if type(workflow.get("require_explicit_workdir", False)) is not bool:
        raise ValueError("require_explicit_workdir must be a boolean")
    for key in ("flow_id", "project_id", "profile"):
        if key in workflow:
            _text(workflow[key], f"Workflow {key}")
    if extra := workflow.keys() & _UNSUPPORTED_OVERRIDE_FIELDS:
        raise ValueError(f"Unsupported workflow permission settings: {', '.join(sorted(extra))}")
    schedule = workflow.get("schedule", {})
    if not isinstance(schedule, dict):
        raise ValueError("Workflow schedule must be an object")
    for field in (
        "max_context_chars", "default_node_timeout_s", "turn_timeout_s", "max_calls_per_turn", "default_max_retries",
    ):
        minimum = SCHEDULE_MINIMUMS[field]
        if field in schedule and not is_integer_at_least(schedule[field], minimum):
            raise ValueError(f"schedule.{field} must be an integer >= {minimum}")
    _workspace({key: workflow[key] for key in {"workdir", *_LOCKED_WORKSPACE_FIELDS} if key in workflow}, "Workflow")
    _capabilities(workflow, {})
    if not isinstance(workflow.get("nodes"), list) or not workflow["nodes"]:
        raise ValueError("Workflow nodes must be a nonempty array")
    if not isinstance(workflow.get("edges"), list):
        raise ValueError("Workflow edges must be an array")
    for node in workflow["nodes"]:
        _validate_node(node, workflow)
    validate_v3_options(workflow)
    node_ids = {node["id"] for node in workflow["nodes"]}
    if len(node_ids) != len(workflow["nodes"]):
        raise ValueError("Duplicate node ids")
    connections, edge_ids = set(), set()
    for edge in workflow["edges"]:
        if not isinstance(edge, dict):
            raise ValueError("Each edge must be an object")
        source, target = edge.get("source"), edge.get("target")
        if not all(isinstance(node_id, str) and node_id in node_ids for node_id in (source, target)):
            raise ValueError("Edge references an unknown node")
        if (source, target) in connections:
            raise ValueError(f"Duplicate edge: {source} -> {target}")
        connections.add((source, target))
        if "id" in edge:
            edge_id = _text(edge["id"], "Edge id")
            if edge_id in edge_ids:
                raise ValueError(f"Duplicate edge id: {edge_id}")
            edge_ids.add(edge_id)
    nodes, incoming, outgoing, order = _graph(workflow)
    if "prior_sections_context" in workflow:
        _validate_prior_sections(workflow, nodes)
    if _JOURNAL_STYLE in workflow:
        _validate_journal_style(workflow, nodes)
    ancestors = {}
    for node_id in order:
        node = nodes[node_id]
        kind, config = node["type"], node["config"]
        sources = incoming[node_id]
        ancestors[node_id] = set(sources).union(*(ancestors[source] for source in sources))
        if kind == "user_input" and sources:
            raise ValueError(f"User input {node_id} must be a root")
        if kind == "final_output" and outgoing[node_id]:
            raise ValueError(f"Final output {node_id} must be a leaf")
        if kind == "router":
            targets = list(config["routes"].values())
            if "default" in config:
                targets.append(config["default"])
            for target in targets:
                if _text(target, f"Router {node_id} target") != target or target not in outgoing[node_id]:
                    raise ValueError(f"Router {node_id}: missing edge to {target}")
        if kind in ("router", "final_output") and "requires_verifier" in config:
            verifier = _text(config["requires_verifier"], f"Node {node_id} verifier")
            if (verifier not in ancestors[node_id] or nodes[verifier]["type"] != "tool"
                    or nodes[verifier]["config"]["tool_name"] != "run_verifier"):
                raise ValueError(f"Node {node_id}: requires_verifier must name an ancestor verification tool")
        if rework := config.get("paper_local_rework"):
            router, target = rework["router"], rework["target"]
            if (kind != "human_gate" or router not in sources or nodes[router]["type"] != "router"
                    or target not in outgoing[router] or target not in ancestors[node_id]
                    or target in nodes[router]["config"]["routes"].values()
                    or target == nodes[router]["config"].get("default")):
                raise ValueError(f"Gate {node_id}: paper_local_rework must enter an inactive branch before this gate")
        inputs = config.get("inputs", {})
        if not isinstance(inputs, dict) or any(
            not name.strip() or not isinstance(source, str) or source not in ancestors[node_id]
            for name, source in inputs.items()
        ):
            raise ValueError(f"Node {node_id}: named inputs must reference ancestors")
        gates = config.get("requires_gates", [])
        if not isinstance(gates, list) or any(
            not isinstance(gate, str) or gate not in ancestors[node_id]
            or nodes[gate]["type"] != "human_gate" for gate in gates
        ):
            raise ValueError(f"Node {node_id}: requires_gates must name ancestor human gates")
        if kind == "tool" and not gates and _capabilities(workflow, config)["tool_policy"]["workspace_write"]:
            raise ValueError(f"Tool {node_id}: workspace write requires an ancestor human gate")
        if kind == "tool" and config["tool_name"] == PAPER_STYLE_WRITE:
            if (not workflow.get("require_explicit_workdir") or len(gates) != 1
                    or not nodes[gates[0]]["config"].get("require_checkpoint_id")
                    or config.get("approval_handoff") != _APPROVAL_SCHEMA
                    or config.get("write_result_validation") != "receipt_v1"):
                raise ValueError(f"Tool {node_id}: paper_style_write requires a bound workdir and frozen checkpoint approval")
        if config.get("approval_handoff") == _APPROVAL_SCHEMA:
            settings = _capabilities(workflow, config)
            can_write = (settings["tool_policy"]["workspace_write"] if kind == "tool"
                         else settings["agy_cli"]["agy_mode"] == "accept-edits"
                         or settings["codex_cli"]["sandbox_mode"] == "workspace-write")
            if not can_write:
                raise ValueError(f"Node {node_id}: approval_handoff requires workspace_edit capability")
    if not any(node["type"] == "final_output" for node in nodes.values()):
        raise ValueError("Workflow must contain a final_output node")
    return workflow


def compile_intent_to_v3(intent):
    """Compile ordered intent steps into a DAG with an input and a final output."""
    if not isinstance(intent, dict):
        raise ValueError("Intent must be an object")
    name = _text(intent.get("name"), "Intent name")
    goal = _text(intent.get("goal"), "Intent goal")
    steps = intent.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ValueError("Intent steps must be a nonempty array")
    nodes = [{"id": "input", "type": "user_input", "label": "Input", "config": {}}]
    gates = []
    for index, step in enumerate(steps, 1):
        if not isinstance(step, dict):
            raise ValueError(f"Intent step {index} must be an object")
        kind = step.get("kind")
        if kind not in ("model", "tool", "human_gate", "context", "router"):
            raise ValueError(f"Intent step {index}: unknown kind")
        if extra := step.keys() & _UNSUPPORTED_OVERRIDE_FIELDS:
            raise ValueError(f"Intent step {index}: unsupported permission settings {', '.join(sorted(extra))}")
        node_id = _text(step.get("id", f"step_{index}"), f"Intent step {index} ID")
        config = {key: step[key] for key in _CONFIG_FIELDS if key in step}
        if kind == "model":
            config.setdefault("system_prompt", config.get("prompt", goal))
            if "card_id" not in config and "model_card_id" not in config:
                config.setdefault("role", "executor")
        elif kind == "tool" and gates:
            config.setdefault("requires_gates", gates[:])
        elif kind == "human_gate":
            config.setdefault("prompt", f"Approve continuing with {name}?")
            gates.append(node_id)
        nodes.append({
            "id": node_id, "type": kind, "label": step.get("label", kind.replace("_", " ").capitalize()),
            "position": {"x": 260 * index, "y": 100}, "config": config,
        })
    nodes[0]["position"] = {"x": 0, "y": 100}
    nodes.append({
        "id": "output", "type": "final_output", "label": "Output", "config": {},
        "position": {"x": 260 * (len(steps) + 1), "y": 100},
    })
    edges = []
    for index, (source, target) in enumerate(zip(nodes, nodes[1:]), 1):
        targets = [target["id"]]
        if source["type"] == "router" and isinstance(source["config"].get("routes"), dict):
            targets = list(source["config"]["routes"].values())
            if "default" in source["config"]:
                targets.append(source["config"]["default"])
        for offset, target_id in enumerate(targets):
            if not any(edge["source"] == source["id"] and edge["target"] == target_id for edge in edges):
                edges.append({"id": f"edge_{index}_{offset}", "source": source["id"], "target": target_id})
    return validate_workflow_v3({
        "format_version": 3, "name": name, "goal": goal, "nodes": nodes, "edges": edges,
        **{key: intent[key] for key in ("project_id", "profile", "capability_preset", "workspace", "expert_overrides", "schedule") if key in intent},
    })


def convert_v2_to_v3(workflow, *, name="Converted Flow"):
    """Preserve the V2 graph and prompt settings while compiling a safe workspace."""
    if not isinstance(workflow, dict) or workflow.get("format_version", 2) not in (1, 2):
        raise ValueError("Expected a version 1 or 2 Workbench workflow")
    validation = validate_workflow(workflow, require_executable=False)
    if not validation["valid"]:
        raise ValueError("\n".join(validation["errors"]))
    legacy = normalize_workflow(workflow)
    converted = deepcopy(legacy)
    converted.update(format_version=3, name=_text(name, "Workflow name"))
    workspace = converted.pop("workspace", None) or {}
    if workspace.get("workdir"):
        converted["workspace"] = {"workdir": workspace["workdir"]}
    diagnostics = []
    for key, value in workspace.items():
        if key not in {"workdir", "sandbox_mode", "sandbox_mode_override", "agy_mode"} and value != WORKSPACE_DEFAULTS.get(key):
            diagnostics.append(f"Workflow workspace.{key} retained in the V2 snapshot for review.")
    for node in converted["nodes"]:
        config = {**node["config"]}
        for key in {*_PERMISSION_FIELDS, *_LOCKED_WORKSPACE_FIELDS}:
            node.pop(key, None)
            config.pop(key, None)
        if node["type"] == "context_input":
            node["type"] = "context"
        elif node["type"] == "model":
            old_config = node["config"]
            card_id = config.pop("model_card_id")
            if card_id:
                config["card_id"] = card_id
            else:
                config["role"] = "executor"
            effective = {**workspace, **{key: value for key, value in old_config.items() if value is not None}}
            sandbox = (old_config.get("sandbox_mode_override") or old_config.get("sandbox_mode")
                       or workspace.get("sandbox_mode_override") or workspace.get("sandbox_mode"))
            codex_edits = sandbox in ("workspace-write", "danger-full-access")
            agy_edits = effective.get("agy_mode") in ("accept-edits", "auto")
            config["capability_preset"] = "workspace_edit" if codex_edits or agy_edits else "read_only"
            if codex_edits != agy_edits:
                config["expert_overrides"] = (
                    {"agy_cli": {"agy_mode": "plan"}} if codex_edits
                    else {"codex_cli": {"sandbox_mode": "read-only"}}
                )
            if sandbox == "danger-full-access" or effective.get("agy_mode") == "auto":
                diagnostics.append(f"Model {node['id']} full-access settings narrowed to workspace_edit.")
            for key, default in _LOCKED_WORKSPACE_FIELDS.items():
                if old_config.get(key) not in (None, default):
                    diagnostics.append(f"Model {node['id']} {key} retained in the V2 snapshot for review.")
            for key in ("effort_override", "timeout_s_override"):
                if config.get(key) is None:
                    config.pop(key, None)
            node.pop("model_card_id", None)
        node["config"] = config
    converted["legacy_v2"] = _json_data(workflow)
    if diagnostics:
        converted["conversion_warnings"] = diagnostics
    return validate_workflow_v3(converted)


def _workflow_digest(workflow):
    payload = json.dumps(workflow, sort_keys=True, ensure_ascii=True, allow_nan=False)
    return sha256(payload.encode("ascii")).hexdigest()


def _overrides(value):
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("model_overrides must be an object")
    result = {}
    for target, binding in value.items():
        target = _text(target, "Override node or role")
        if isinstance(binding, str):
            card_id, separator, effort = binding.partition(":")
            binding = {"card_id": card_id, **({"effort": effort} if separator else {})}
        if not isinstance(binding, dict) or set(binding) - {"card_id", "effort"}:
            raise ValueError(f"Override {target} accepts card_id and effort")
        result[target] = {key: _text(item, f"Override {target}.{key}") for key, item in binding.items()}
    return result


def _merge_overrides(saved, updates):
    result = deepcopy(saved)
    for key, value in _overrides(updates).items():
        if value:
            result.setdefault(key, {}).update(value)
        else:
            result.pop(key, None)
    return result


def _unique_object(pairs):
    result = {}
    for key, item in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key!r}")
        result[key] = item
    return result


def _reject_constant(value):
    raise ValueError(f"Nonfinite JSON number: {value}")


def _finite_number(value):
    result = float(value)
    if not isfinite(result):
        _reject_constant(value)
    return result


def _strict_json(value):
    return json.loads(value, object_pairs_hook=_unique_object, parse_constant=_reject_constant, parse_float=_finite_number)


def _fenced_json(value):
    """Separate prose from Markdown fences and select the final JSON fence."""
    exterior = []
    start = 0
    opened = None
    last_json = _MISSING
    for match in _FENCE.finditer(value):
        delimiter, info = match.groups()
        if opened is None:
            exterior.append(value[start:match.start()])
            is_json = info.strip().lower() == "json"
            opened = delimiter, match.end(), is_json
            if is_json:
                last_json = None
        else:
            marker, body_start, is_json = opened
            if delimiter[0] == marker[0] and len(delimiter) >= len(marker) and not info.strip():
                if is_json:
                    last_json = value[body_start:match.start()]
                opened = None
                start = match.end()
    if opened is None:
        exterior.append(value[start:])
    return last_json, exterior


def _external_objects(value):
    """Yield outer objects and reject unfinished or mismatched candidates."""
    matching = {"{": "}", "[": "]"}
    stack = []
    quoted = escaped = False
    for index, char in enumerate(value):
        if not stack:
            if char in matching:
                start = index
                stack.append(matching[char])
            elif char in "}]":
                raise ValueError("Mismatched JSON delimiters")
            continue
        if quoted:
            if char == '"' and not escaped:
                quoted = False
            escaped = char == "\\" and not escaped
        elif char == '"':
            quoted = True
        elif char in matching:
            stack.append(matching[char])
        elif char == stack[-1]:
            stack.pop()
            if not stack and value[start] == "{":
                yield value[start:index + 1]
        elif char in "}]":
            raise ValueError("Mismatched JSON delimiters")
    if stack:
        raise ValueError("Unclosed JSON candidate")


def _structured(value, *, parse_wrapped_json=False):
    if not isinstance(value, str):
        return value
    try:
        return _strict_json(value)
    except (ValueError, RecursionError):
        if not parse_wrapped_json:
            return value
    fence, exterior = _fenced_json(value)
    if fence is not _MISSING:
        if fence is None:
            return value
        try:
            return _strict_json(fence)
        except (ValueError, RecursionError):
            return value
    try:
        candidates = (candidate for prose in exterior for candidate in _external_objects(prose))
        candidate = next(candidates, None)
        if candidate is not None and next(candidates, None) is None:
            return _strict_json(candidate)
    except (ValueError, RecursionError):
        pass
    return value


def _route(config, value):
    parse_wrapped = config.get("parse_wrapped_json", False)
    selected = _structured(value, parse_wrapped_json=parse_wrapped)
    for index, segment in enumerate(config["field"].split(".")):
        if index == 1 and parse_wrapped and config.get("inputs"):
            selected = _structured(selected, parse_wrapped_json=True)
        selected = selected.get(segment, _MISSING) if isinstance(selected, dict) else _MISSING
    field_types = {"boolean": (bool,), "number": (int, float), "string": (str,), "null": (type(None),)}
    field_type = config.get("field_type")
    if field_type and type(selected) not in field_types[field_type]:
        return config.get("default")
    if isinstance(selected, str):
        key = selected
    elif type(selected) is float and not isfinite(selected):
        return config.get("default")
    elif selected is None or type(selected) in (bool, int, float):
        key = json.dumps(selected)
    else:
        return config.get("default")
    return config["routes"].get(key, config.get("default"))


def _router_source(config, upstream):
    first_field = config["field"].partition(".")[0]
    if config.get("inputs"):
        return config["inputs"].get(first_field)
    if len(upstream) == 1:
        return next(iter(upstream))
    return first_field if first_field in upstream else None


def _demo_model(node, resolved, prompt, context):
    data = {"offline_demo": True, "model_id": resolved["model_id"], "effort": resolved["effort"]}
    if node["id"] == "plan_topics":
        data["topics"] = [context["user_input"]]
    else:
        data["ok"] = bool(context["payload"].get("verified_count")) if isinstance(context["payload"], dict) else False
    return data


def _demo_tool(node, name, payload, capabilities):
    if name == "zotero_recall":
        return {"offline_demo": True, "candidates": [{"item_id": "demo-item", "title": "Synthetic PDF"}]}
    if name == "zotero_extract_preview":
        return {"offline_demo": True, "preview_id": "demo-preview", "verified_count": 1,
                "excerpts": [{"item_id": "demo-item", "page": 1, "text": "Synthetic excerpt."}]}
    if name == "zotero_apply":
        return {"offline_demo": True, "applied": False, "preview_id": payload.get("preview", {}).get("preview_id")}
    raise ValueError(f"No tool is registered under {name!r}")


def _unregistered_tool(node, name, payload, capabilities):
    raise ValueError(f"No tool is registered under {name!r}")


def _approved_zotero_run_id(workflow, outputs, approved_preview):
    if isinstance(approved_preview, dict) and "run_id" not in approved_preview:
        approved_preview = approved_preview.get("preview", approved_preview)
    if not isinstance(approved_preview, dict) or not is_safe_run_id(approved_preview.get("run_id")):
        return None
    for node in workflow["nodes"]:
        if (node["type"] == "tool" and node["config"]["tool_name"] == "zotero_extract_preview"
                and outputs.get(node["id"]) == approved_preview):
            return approved_preview["run_id"]
    return None


def _verification_passed(receipt):
    if not isinstance(receipt, dict):
        return False
    return receipt.get("passed", receipt.get("ok", receipt.get("status") == "passed")) is True


def _verification_outcome(receipt, expected_commands):
    if isinstance(receipt, dict) and receipt.get("offline_demo") is True:
        return "demo_only"
    if (not _verification_passed(receipt) or receipt.get("offline_demo") is not False
            or receipt.get("executed") is not True):
        return "failed"
    commands = receipt.get("commands")
    if not isinstance(commands, list) or len(commands) != len(expected_commands):
        return "failed"
    passed = all(
        isinstance(command, dict) and command.get("name") == name and command.get("executed") is True
        and command.get("passed") is True and type(command.get("returncode")) is int and command["returncode"] == 0
        for name, command in zip(expected_commands, commands)
    )
    return "passed" if passed else "failed"


def _node_workdir(workflow, config, state):
    value = (state["workdir"] or config.get("workdir") or (config.get("workspace") or {}).get("workdir")
             or (workflow.get("workspace") or {}).get("workdir") or workflow.get("workdir"))
    if value and str(value).startswith("~"):
        try:
            return str(Path(value).expanduser().resolve())
        except (RuntimeError, OSError) as exc:
            raise ValueError("无法解析节点工作目录。") from exc
    return value


def _resolve_existing_dir(workdir):
    if isinstance(workdir, (str, Path)) and str(workdir).strip():
        try:
            path = Path(workdir).expanduser().resolve(strict=True)
            if path.is_dir():
                return path
        except (OSError, RuntimeError, ValueError):
            pass
    return None


def bind_engineering_workdir(workflow, workdir):
    if not workflow.get("require_explicit_workdir"):
        return workdir
    if isinstance(workdir, (str, Path)) and Path(workdir).is_absolute():
        if directory := _resolve_existing_dir(workdir):
            return str(directory)
    raise ValueError("This workflow requires an explicit absolute workdir pointing to an existing directory.")


def _check_bound_workdir(workflow, state):
    workdir = state.get("workdir")
    if bind_engineering_workdir(workflow, workdir) != workdir:
        raise ValueError("The workdir no longer resolves to the bound directory.")


def _paper_inline_draft(value):
    request = _structured(value)
    if isinstance(request, dict):
        return request, request.get("author_draft_verbatim", request.get("final_text"))
    if isinstance(value, str):
        blocks = re.findall(r"(?ms)^(`{3,}|~{3,})(?:markdown|md|text)?[ \t]*\r?\n(.*?)^\1[ \t]*\r?$", value)
        if len(blocks) == 1:
            return {}, blocks[0][1]
    return {}, None


def _paper_intake_draft(result, user_input, workdir, *, continuation_feedback=None):
    if not isinstance(result, dict):
        return result
    request, declared = _paper_inline_draft(user_input)
    if request.get("mode") in ("author_polish", "direct_apply"):
        if result.get("mode") == "missing_evidence":
            return result
        result = {**result, "mode": request["mode"]}
        if isinstance(request.get("section_id"), str):
            result["section_id"] = request["section_id"]
    if result.get("mode") not in ("author_polish", "direct_apply"):
        return result
    try:
        declared_path = request.get("author_draft_path", request.get("final_text_path"))
        draft = result.get("author_draft_verbatim")
        if declared is not None and declared_path is not None:
            raise ValueError("Choose one author draft text or path")
        if declared is None and declared_path is None:
            echo = isinstance(draft, str) and draft == user_input
            continuing_revision = (isinstance(continuation_feedback, dict)
                                   and continuation_feedback.get("decision") == "revise"
                                   and continuation_feedback.get("gate_id") == "gate_author_decision")
            if continuing_revision:
                previous_input = continuation_feedback.get("user_input")
                previous_request, previous_draft = _paper_inline_draft(previous_input)
                previous_path = previous_request.get("author_draft_path", previous_request.get("final_text_path"))
                if previous_draft is not None and previous_path is not None:
                    raise ValueError("Choose one author draft text or path")
                if previous_draft is None and previous_path is None:
                    if not previous_request and isinstance(previous_input, str) and draft == previous_input and not echo:
                        previous_draft = previous_input
                if previous_draft is not None or previous_path is not None:
                    previous_section = previous_request.get("section_id")
                    if request.get("mode") == "direct_apply" or (
                        previous_section and request.get("section_id") not in (None, previous_section)
                    ):
                        raise ValueError("Supply an explicit author draft for the requested mode or section")
                    if previous_draft is not None:
                        declared = previous_draft
                    else:
                        declared_path = previous_path
                    result = {**result, "mode": "author_polish"}
                    if previous_section:
                        result["section_id"] = previous_section
                elif echo or (isinstance(draft, str) and isinstance(user_input, str)
                              and draft.strip("。.!?！？ \t\r\n") == user_input.strip("。.!?！？ \t\r\n")):
                    raise ValueError("Supply the author draft as a single Markdown block, JSON text, or a project-relative path")
                elif result.get("author_draft_path") is not None:
                    raise ValueError("Supply the author draft as a single Markdown block, JSON text, or a project-relative path")
            elif echo:
                declared = draft
        draft_path = declared_path if declared_path is not None else result.get("author_draft_path")
        if declared is not None:
            draft = declared
            result = {key: value for key, value in result.items() if key != "author_draft_path"}
        elif draft_path is not None:
            root = _resolve_existing_dir(workdir)
            if root is None or not isinstance(draft_path, str) or Path(draft_path).is_absolute():
                raise ValueError("The author draft path must be relative to the bound paper workdir")
            path = (root / draft_path).resolve(strict=True)
            if not path.is_relative_to(root) or not path.is_file():
                raise ValueError("The author draft must be a file inside the bound paper workdir")
            draft = path.read_bytes().decode("utf-8")
            result = {key: value for key, value in result.items() if key != "author_draft_path"}
        elif draft is not None:
            raise ValueError("Supply the complete author draft as a single Markdown block, JSON text, or a project-relative path")
        if draft is None and result["mode"] == "author_polish":
            return result
        if not isinstance(draft, str) or not draft.strip():
            raise ValueError("Supply the exact author draft or an existing UTF-8 draft file")
    except (OSError, RuntimeError, ValueError) as exc:
        return {"mode": "missing_evidence", "missing_evidence": [str(exc)]}
    return {**result, "author_draft_verbatim": draft}


def _paper_comparisons(proposal):
    rows = proposal.get("comparisons", proposal.get("changes"))
    if not isinstance(rows, list) or not rows:
        raise ValueError("The proposal needs numbered comparisons for local rework")
    indexed = {}
    for row in rows:
        item = row.get("id") if isinstance(row, dict) else None
        if not isinstance(item, str) or not item.strip() or item in indexed:
            raise ValueError("Local rework comparison IDs must be unique nonempty strings")
        indexed[item] = row
    return indexed


def _with_paper_review_notes(proposal, *reports):
    notes = []
    for report in (*reports, proposal):
        entries = report.get("review_notes") if isinstance(report, dict) else None
        if entries is None:
            continue
        if not isinstance(entries, list):
            entries = [entries]
        for note in entries:
            if note not in notes:
                notes.append(note)
    return {**proposal, "review_notes": notes} if notes else proposal


def _paper_tx():
    # Load the same shipped script used by preflight, only for the opt-in paper workflow.
    name = "workbench._paper_revision_tx"
    with _PAPER_TRANSACTION_IMPORT_LOCK:
        if name not in sys.modules:
            spec = spec_from_file_location(name, _PAPER_TRANSACTION_SCRIPT)
            module = module_from_spec(spec)
            sys.modules[name] = module  # Dataclasses resolve annotations through the module registry.
            try:
                spec.loader.exec_module(module)
            except BaseException:
                sys.modules.pop(name, None)
                raise
        return sys.modules[name]


def _paper_context_snapshot(settings, workdir, section_id):
    snapshot = _paper_tx().inspect_sections(workdir, section_id)
    sections = snapshot["sections"]
    target = next(index for index, row in enumerate(sections) if row["section_id"] == section_id)
    if sections[target].get("baseline_missing"):
        raise ValueError(f"Missing current section baseline: {sections[target]['path']}")
    for index, row in enumerate(sections):
        row["position"] = "prior" if index < target else "later" if index > target else "current"
    adjacent = snapshot.pop("predecessor")
    if adjacent is not None:
        adjacent["position"] = "prior"
        paragraph = adjacent.get("paragraph")
        if paragraph and len(paragraph["text"]) > settings["adjacent_excerpt_chars"]:
            adjacent["paragraph"] = {key: value for key, value in paragraph.items() if key != "text"}
    return {**snapshot, "adjacent": adjacent, "items": [], "conflicts": []}


def _paper_bound_root(state):
    # Use the explicit run binding, never a node default or the process directory.
    return _paper_tx()._workdir(state["workdir"])


def _paper_bound_text(root, path):
    transaction = _paper_tx()
    raw = transaction._read(root, path)
    return None if raw is None else transaction._text(raw, path)


def _journal_style_snapshot(state, intake):
    from .paper_style_profile import applicable_rules, load_profile

    try:
        root = _paper_bound_root(state)
        profile = load_profile(root)
        if profile["status"] == "missing":
            return None
        section_id = _paper_tx()._identifier(intake.get("section_id"), "section_id")
        request, _ = _paper_inline_draft(state["user_input"])
        explicit = request.get("section_types", intake.get("section_types"))
        text = None
        try:
            text = _paper_bound_text(root, f"parts/{section_id}.md")
        except (OSError, RuntimeError, ValueError) as exc:
            profile["diagnostics"].append({"code": "section_read_error", "message": str(exc)})
        selected = applicable_rules(profile, section_id, explicit=explicit, text=text)
        if selected.get("fallback") == "unrecognized_section" and isinstance(intake.get("author_draft_verbatim"), str):
            selected = applicable_rules(profile, section_id, explicit=explicit, text=intake["author_draft_verbatim"])
        return {key: selected[key] for key in (
            "status", "global_rules", "section_rules", "section_types", "fallback", "diagnostics",
        ) if key in selected}
    except (OSError, RuntimeError, ValueError) as exc:
        return {"status": "invalid", "diagnostics": [{"code": "profile_read_error", "message": str(exc)}]}


def _strip_journal_style(value):
    if isinstance(value, dict):
        return {key: _strip_journal_style(item) for key, item in value.items() if key != _JOURNAL_STYLE}
    if isinstance(value, list):
        return [_strip_journal_style(item) for item in value]
    return value


def _journal_style_rule_needles(style):
    if not isinstance(style, Mapping):
        return []
    units = list(style.get("global_rules") or ())
    for rules in (style.get("section_rules") or {}).values():
        if isinstance(rules, list):
            units.extend(rules)
    needles = []
    for unit in units:
        if not isinstance(unit, str):
            continue
        raw = _paper_lines(unit).strip()
        body = re.sub(r"^(?:[-*+]|\d+[.)])\s+", "", raw).strip()
        for candidate in (raw, body):
            if len(candidate) >= 6 and candidate not in needles:
                needles.append(candidate)
    return needles


def _check_no_journal_style_leak(state, payload, root):
    style = state.get("journal_style_snapshot")
    needles = _journal_style_rule_needles(style)
    if not needles or not isinstance(payload, Mapping):
        return
    intake = state.get("outputs", {}).get("sol_intake", {})
    sources = []
    if isinstance(intake, Mapping) and isinstance(intake.get("author_draft_verbatim"), str):
        sources.append(_paper_lines(intake["author_draft_verbatim"]))
    section_id = payload.get("section_id") or (intake.get("section_id") if isinstance(intake, Mapping) else None)
    if isinstance(section_id, str) and section_id:
        baseline = _paper_bound_text(root, f"parts/{section_id}.md")
        if isinstance(baseline, str):
            sources.append(_paper_lines(baseline))
    active_needles = [needle for needle in needles if not any(needle in src for src in sources)]
    if not active_needles:
        return
    fields = []
    for key in ("reference_section", "final_text"):
        if isinstance(payload.get(key), str):
            fields.append((key, _paper_lines(payload[key])))
    for list_key in ("comparisons", "changes"):
        rows = payload.get(list_key)
        if isinstance(rows, list):
            for index, row in enumerate(rows):
                if isinstance(row, Mapping) and isinstance(row.get("after"), str):
                    fields.append((f"{list_key}[{index}].after", _paper_lines(row["after"])))
    for field_name, text in fields:
        for needle in active_needles:
            if needle in text:
                raise ValueError(
                    f"Proposal field {field_name} echoes an injected journal_style_context rule verbatim; "
                    "remove style instructions from manuscript prose before author review."
                )


def _paper_lines(text):
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _paper_block_breaks(lines):
    """Locate blank separators outside Markdown fences and display equations."""
    breaks = [0]
    closer = None
    for number, line in enumerate(lines, 1):
        text = line.strip()
        if closer is not None:
            if (text.endswith(closer) if closer in ("$$", r"\]")
                    else text.startswith(closer) and not text.strip(closer[0])):
                closer = None
        elif match := _FENCE.fullmatch(text):
            closer = match[1]
        elif text.startswith(("$$", r"\[")):
            marker = "$$" if text.startswith("$$") else r"\]"
            if not text[2:].endswith(marker):
                closer = marker
        elif not text:
            breaks.append(number)
    return [*breaks, len(lines) + 1]


def _paper_quote_location(text, quote):
    if not text or not quote:
        return None
    start = text.find(quote)
    if start < 0 or text.find(quote, start + 1) >= 0:
        return None
    first = text.count("\n", 0, start) + 1
    return first, first + quote.count("\n")


def _paper_proposed_text(proposal, root):
    transaction = _paper_tx()
    mode, _, _ = transaction._section_mode(proposal, None)
    if mode == "section_merge":
        if "final_text" in proposal:
            return proposal["final_text"]
        return _paper_bound_text(root, proposal["final_text_path"])
    baselines = transaction._baselines(proposal)
    _, _, path, baseline = transaction._section_baseline(proposal, baselines)
    text = transaction._text(baseline, path)
    changes, spans, _ = transaction._patch_proposal(text, proposal)
    rows = [{"id": item, "decision": "ACCEPT"} for item in changes]
    proposed, _ = transaction._revised_text(text, changes, spans, rows)
    return transaction._text(proposed, path)


def _paper_pinned_text(transaction, root, row):
    current = transaction._read(root, row["path"])
    archived = transaction._read(root, row["archive_path"])
    if current is None or current != archived:
        return None
    if (digest := row.get("archive_digest")) and transaction._digest(archived) != digest:
        return None
    return transaction._text(archived, row["archive_path"])


def _capture_paper_context_delta(state, node_id, result, *, producer, sent_context=None):
    # The side channel is consumed once here. It is never propagated via graph outputs.
    result = dict(result)
    result.pop("prior_sections_context", None)
    delta = result.pop("prior_sections_delta", None)
    snapshot = state["paper_context"]
    if not producer or not isinstance(delta, list) or not delta:
        return result
    sent = {row["section_id"]: row for row in (sent_context or snapshot)["sections"]}
    sources = {row["section_id"]: row for row in snapshot["sections"]
               if row["state"] == "committed_clean" and row["position"] != "current"
               and row == sent.get(row["section_id"])}
    root = _paper_bound_root(state)
    transaction = _paper_tx()
    intake = state["outputs"]["sol_intake"]
    draft = intake.get("author_draft_verbatim")
    if any(isinstance(entry, dict) and isinstance(entry.get("conflict"), dict)
           and entry["conflict"].get("source") == "draft" for entry in delta):
        try:
            if node_id in ("sol_prepare_revision", "sol_prepare_local_rework") and result.get("status") == "ready":
                draft = _paper_proposed_text(result, root)
            elif draft is None and intake["mode"] in ("author_polish", "revise"):
                draft = _paper_bound_text(root, f"parts/{intake['section_id']}.md")
        except (KeyError, OSError, ValueError):
            # The existing proposal preflight reports invalid write proposals.
            draft = None
    loaded = {}
    brief = _MISSING
    items, conflicts = [], []
    for entry in delta:
        if not isinstance(entry, dict) or not isinstance(entry.get("section_id"), str):
            continue
        section_id = entry["section_id"]
        source = sources.get(section_id)
        start, end, quote = (entry.get(key) for key in ("start_line", "end_line", "quote"))
        if not source or not (type(start) is int and type(end) is int and 1 <= start <= end
                              and isinstance(quote, str) and quote.strip()):
            continue
        if section_id not in loaded:
            text = _paper_pinned_text(transaction, root, source)
            lines = _paper_lines(text).split("\n") if text is not None else []
            loaded[section_id] = lines, _paper_block_breaks(lines)
        lines, breaks = loaded[section_id]
        if end > len(lines) or _paper_lines(quote) != "\n".join(lines[start - 1:end]):
            continue
        # A selected line can depend on the rest of its prose block or table header.
        start = breaks[bisect_left(breaks, start) - 1] + 1
        end = breaks[bisect_right(breaks, end)] - 1
        item = {"section_id": section_id, "path": source["path"], "start_line": start, "end_line": end,
                "op_id": source["op_id"], "quote": "\n".join(lines[start - 1:end])}
        if item not in items:
            items.append(item)
        conflict = entry.get("conflict")
        if not isinstance(conflict, dict):
            continue
        kind, other, summary = (conflict.get(key) for key in ("source", "quote", "summary"))
        if not all(isinstance(value, str) and value.strip() for value in (kind, other, summary)):
            continue
        if kind == "paper_brief.md":
            if brief is _MISSING:
                brief = _paper_bound_text(root, kind)
            counterpart = brief
        elif kind == "draft":
            counterpart = draft
        else:
            continue
        other = _paper_lines(other)
        location = _paper_quote_location(_paper_lines(counterpart), other) if isinstance(counterpart, str) else None
        if location and other.strip() != _paper_lines(quote).strip():
            conflicts.append({"locked": item, "other": {"source": kind, "quote": other,
                                                         "start_line": location[0], "end_line": location[1]},
                              "summary": summary.strip()})
    snapshot["items"] = items + [item for item in snapshot["items"] if item not in items]
    for conflict in reversed(conflicts):
        identity = (conflict["locked"], conflict["other"])
        snapshot["conflicts"] = [conflict] + [
            item for item in snapshot["conflicts"] if (item["locked"], item["other"]) != identity
        ]
    return result


def _refresh_paper_context(workflow, state):
    previous = state["paper_context"]
    settings = workflow["prior_sections_context"]
    target = state["outputs"]["sol_intake"]["section_id"]
    fresh = _paper_context_snapshot(settings, state["workdir"], target)
    old = {row["section_id"]: row for row in previous["sections"] if row["position"] != "current"}
    current = {row["section_id"]: row for row in fresh["sections"] if row["position"] != "current"}
    changed = {key for key in old.keys() | current.keys() if old.get(key) != current.get(key)}
    referenced = {row["section_id"] for row in previous["items"]}
    referenced.update(row["locked"]["section_id"] for row in previous["conflicts"])
    watched = {key for rows in (old, current) for key, row in rows.items() if row["position"] == "prior"} | referenced
    if previous["adjacent"] != fresh["adjacent"]:
        changed.update(row["section_id"] for row in (previous["adjacent"], fresh["adjacent"]) if row)
    fresh["items"] = [row for row in previous["items"] if row["section_id"] not in changed]
    fresh["conflicts"] = [row for row in previous["conflicts"] if row["locked"]["section_id"] not in changed]
    state["paper_context"] = fresh
    notes = []
    for key in sorted(changed & watched):
        before, after = old.get(key, {}), current.get(key, {})
        path = (after or before)["path"]
        old_state, new_state = before.get("state", "未列入"), after.get("state", "未列入")
        detail = f"{old_state} → {new_state}" if old_state != new_state else "定位或版本已更新"
        notes.append(f"跨节来源版本变化，请复核 {path}（{detail}）")
    return notes


def _recheck_paper_context(workflow, state):
    snapshot = state["paper_context"]
    transaction = _paper_tx()
    root = _paper_bound_root(state)
    if not transaction.section_context_changed(root, snapshot):
        pinned = {item["section_id"] for item in snapshot["items"]}
        adjacent = snapshot["adjacent"]
        if adjacent and (adjacent.get("paragraph") or {}).get("text"):
            pinned.add(adjacent["section_id"])
        if all(_paper_pinned_text(transaction, root, row) is not None
               for row in snapshot["sections"] if row["section_id"] in pinned):
            return
    if notes := _refresh_paper_context(workflow, state):
        state.setdefault("paper_drift_notes", []).extend(notes)


def _paper_current_conflicts(snapshot, root, draft):
    if not snapshot["conflicts"]:
        return []
    brief = _MISSING
    verified = []
    for row in snapshot["conflicts"]:
        right = row["other"]
        other_source = right["source"]
        if other_source == "draft":
            other_text = draft
        else:
            if brief is _MISSING:
                brief = _paper_bound_text(root, other_source)
            other_text = brief
        location = _paper_quote_location(_paper_lines(other_text), right["quote"]) if isinstance(other_text, str) else None
        if location:
            verified.append({**row, "other": {**right, "start_line": location[0], "end_line": location[1]}})
    return verified


def _paper_consumer_context(state, node_id):
    snapshot = state["paper_context"]
    root = _paper_bound_root(state)
    outputs = state["outputs"]
    draft = None
    if any(row["other"]["source"] == "draft" for row in snapshot["conflicts"]):
        intake = outputs["sol_intake"]
        if "paper_rework" in state:
            draft = _paper_proposed_text(outputs[state["paper_rework"]["router"]], root)
        elif node_id == "sol_prepare_revision":
            neon = outputs.get("neon_author_polish", outputs.get("neon_revise_draft", {}))
            if isinstance(neon, dict):
                draft = neon.get("reference_section") if isinstance(neon.get("reference_section"), str) else None
        if draft is None and intake["mode"] in ("author_polish", "revise"):
            draft = intake.get("author_draft_verbatim")
            if draft is None:
                draft = _paper_bound_text(root, f"parts/{intake['section_id']}.md")
    view = {**snapshot, "conflicts": _paper_current_conflicts(snapshot, root, draft)}
    if drift := state.get("paper_drift_notes"):
        view["drift"] = list(dict.fromkeys(drift))
    return view


def _paper_context_preview(state, payload):
    existing = payload.get("review_notes")
    if not isinstance(existing, list):
        existing = [] if existing is None else [existing]
    snapshot = state["paper_context"]
    seen_summaries = snapshot.setdefault("seen_conflict_summaries", [])
    for row in snapshot["conflicts"]:
        summary = row.get("summary")
        if isinstance(summary, str) and summary.strip() and summary.strip() not in seen_summaries:
            seen_summaries.append(summary.strip())
    root = _paper_bound_root(state)
    draft = (_paper_proposed_text(payload, root)
             if any(row["other"]["source"] == "draft" for row in snapshot["conflicts"]) else None)
    snapshot["conflicts"] = _paper_current_conflicts(snapshot, root, draft)
    notes = [
        note for note in existing
        if not isinstance(note, str)
        or (not note.startswith("跨节冲突 · ") and not any(summary in note for summary in seen_summaries))
    ]
    conflict_notes = []
    for row in snapshot["conflicts"]:
        left, right = row["locked"], row["other"]
        label = f"本节拟稿 parts/{payload['section_id']}.md" if right["source"] == "draft" else right["source"]
        conflict_notes.append(f"跨节冲突 · {left['path']}:L{left['start_line']}–{left['end_line']} ↔ "
                              f"{label}:L{right['start_line']}–{right['end_line']}。{row['summary']}")
    return _with_paper_review_notes(
        {**payload, **({"review_notes": notes} if "review_notes" in payload else {})},
        {"review_notes": [*state.get("paper_drift_notes", ()), *conflict_notes]},
    )


def _fit_paper_context(snapshot, settings, fits, *, evidence_first=False, baseline_only=False):
    """Add whole entries in index, predecessor, then evidence order."""
    budget = {key: settings[key] for key in ("max_chars", "adjacent_excerpt_chars")}
    index = [{key: row[key] for key in ("section_id", "title", "path", "position", "state", "op_id", "author_signoff")}
             for row in snapshot["sections"]]
    adjacent = snapshot["adjacent"]
    paragraph = adjacent.get("paragraph") if adjacent else None
    pointer = None
    if adjacent:
        pointer = {key: adjacent[key] for key in ("section_id", "path", "state", "op_id", "author_signoff")}
        pointer["paragraph"] = {key: value for key, value in paragraph.items() if key != "text"} if paragraph else None
    value = {"budget": budget, "order_source": snapshot["order_source"], "sections": [], "adjacent": pointer,
             "items": [], "conflicts": []}
    if drift := snapshot.get("drift"):
        value["drift"] = drift
    covered = []

    def report():
        counts = {
            "sections": len(index) - len(value["sections"]),
            "adjacent_excerpt": int(paragraph is not None and "text" not in value["adjacent"]["paragraph"]),
            "items": sum(item not in covered and item not in value["items"] for item in snapshot["items"]),
            "conflicts": len(snapshot["conflicts"]) - len(value["conflicts"]),
        }
        omitted = {key: count for key, count in counts.items() if count}
        if omitted:
            omitted["locations"] = "parts/<section_id>.md; paper_brief.md" if counts["conflicts"] else "parts/<section_id>.md"
            return {**value, "omitted": omitted}
        return dict(value)

    overhead = len(',"prior_sections_context":')

    def within_budget():
        candidate = report()
        return len(_prompt_json(candidate)) + overhead <= budget["max_chars"] and fits(candidate)

    def add_index():
        for row in index:
            value["sections"].append(row)
            if not within_budget():
                value["sections"].pop()

    if not evidence_first and not baseline_only:
        add_index()
        if paragraph and "text" in paragraph:
            pointer["paragraph"]["text"] = paragraph["text"]
            if not within_budget():
                pointer["paragraph"].pop("text")
    for conflict in snapshot["conflicts"]:
        value["conflicts"].append(conflict)
        covered.append(conflict["locked"])
        if not within_budget():
            value["conflicts"].pop()
            covered.pop()
        elif baseline_only:
            break
    for item in snapshot["items"]:
        if baseline_only and (value["conflicts"] or value["items"]):
            break
        if item in covered:
            continue
        value["items"].append(item)
        if not within_budget():
            value["items"].pop()
    if evidence_first and not baseline_only:
        if paragraph and "text" in paragraph:
            pointer["paragraph"]["text"] = paragraph["text"]
            if not within_budget():
                pointer["paragraph"].pop("text")
        add_index()
    result = report()
    if omitted := result.get("omitted"):
        paths = [row["path"] for row in index if row not in value["sections"]]
        if omitted.get("adjacent_excerpt"):
            paths.append(paragraph["path"])
        paths.extend(row["path"] for row in snapshot["items"] if row not in covered and row not in value["items"])
        for row in snapshot["conflicts"]:
            if row not in value["conflicts"]:
                paths.append(row["locked"]["path"])
                if row["other"]["source"] == "paper_brief.md":
                    paths.append("paper_brief.md")
        precise = {**result, "omitted": {**omitted, "locations": list(dict.fromkeys(paths))}}
        if len(_prompt_json(precise)) + overhead <= budget["max_chars"] and fits(precise):
            return precise
    return result


def _context_size(key, value):
    return len(_prompt_json(value)) + len(_prompt_json(key)) + 2  # Comma and colon.


def _fit_journal_style(snapshot, max_chars, fits):
    global_rules = snapshot["global_rules"]
    section_types = snapshot["section_types"]
    blocks = snapshot["section_rules"]
    value = {
        "matched_section_types": section_types,
        "fallback": snapshot.get("fallback"),
        "global_rules": [], "section_rules": {},
    }
    groups = [(value["section_rules"].setdefault(key, []), blocks.get(key, [])) for key in section_types]
    total = len(global_rules) + sum(len(blocks.get(key, [])) for key in section_types)

    def report():
        sections = {key: rules for key, rules in value["section_rules"].items() if rules}
        used = len(value["global_rules"]) + sum(map(len, sections.values()))
        return {**value, "section_rules": sections, "omitted_rules": total - used}

    def add(target, rule):
        target.append(rule)
        candidate = report()
        if _context_size(_JOURNAL_STYLE, candidate) > max_chars or not fits(candidate):
            target.pop()

    # Complete global rules have priority. Cycle through the section lists so a
    # combined section gets guidance from each applicable block when space permits.
    for rule in global_rules:
        add(value["global_rules"], rule)
    for index in range(max((len(rules) for _, rules in groups), default=0)):
        for target, rules in groups:
            if index < len(rules):
                add(target, rules[index])
    result = report()
    if result["global_rules"] or result["section_rules"]:
        return result
    return None


def _fit_manuscript_contexts(model_input, context, paper_settings, style_settings, render, fits,
                             max_chars, measure, meta, node_id):
    prior_key = "prior_sections_context"
    prior = context.get(prior_key)
    style = context.get(_JOURNAL_STYLE)
    style_value = None
    if style:
        style_limit = style_settings["max_chars"]
        baseline = {}
        if prior:
            baseline[prior_key] = _fit_paper_context(
                prior, paper_settings, lambda value: fits(render({**model_input, prior_key: value})),
                baseline_only=True,
            )
        style_value = _fit_journal_style(
            style, style_limit, lambda value: fits(render({**model_input, **baseline, _JOURNAL_STYLE: value})),
        )
    if prior:
        reserved = {_JOURNAL_STYLE: style_value} if style_value else {}
        value = _fit_paper_context(
            prior, paper_settings, lambda value: fits(render({**model_input, prior_key: value, **reserved})),
            evidence_first=bool(style_value),
        )
        size = _context_size(prior_key, value)
        if size > paper_settings["max_chars"]:
            raise ValueError(f"{node_id}: {prior_key} metadata uses {size} characters; "
                             f"limit {paper_settings['max_chars']}")
        # In an unusually tight two-context request, leave the full draft
        # intact even if the prior-context index itself has no room.
        if not style or fits(render({**model_input, prior_key: value, **reserved})):
            model_input[prior_key] = value
    if style:
        effective_max = min(style_limit, max(0, max_chars - measure(render(model_input))))
        value = style_value or _fit_journal_style(
            style, effective_max, lambda value: fits(render({**model_input, _JOURNAL_STYLE: value})),
        )
        if value is not None:
            model_input[_JOURNAL_STYLE] = value
        if meta is not None:
            meta[_JOURNAL_STYLE] = {
                "effective_max_chars": effective_max,
                "used_chars": _context_size(_JOURNAL_STYLE, value) if value is not None else 0,
                "matched_section_types": style["section_types"],
                "fallback": style.get("fallback") if value is not None else "prompt_budget",
                "omitted_rules": value["omitted_rules"] if value is not None else (
                    len(style["global_rules"]) + sum(len(style["section_rules"].get(key, ()))
                                                     for key in style["section_types"])
                ),
            }


def _paper_author_polish_preview(proposal, intake, facts, polish):
    preview = _with_paper_review_notes(proposal, facts, polish)
    if not isinstance(polish, dict):
        return preview
    preview = {**preview, **{key: polish[key] for key in ("comparisons", "reference_section") if key in polish}}
    patch = preview.get("mode", "patch") == "patch"
    comparisons = preview.get("comparisons", preview.get("changes", []) if patch else [])
    if not isinstance(comparisons, list):
        raise ValueError("The author review comparisons must be a list")
    if comparisons:
        rows = _paper_comparisons(preview)
        section = f"parts/{preview['section_id']}.md"
        baselines = preview.get("baselines")
        baseline = baselines.get(section) if isinstance(baselines, dict) else None
        draft = intake.get("author_draft_verbatim")
        if draft is None and isinstance(baseline, dict):
            draft = baseline.get("text")
        if not isinstance(draft, str):
            raise ValueError("The author review needs the exact draft as a comparison baseline")
        offset = 0
        external_patch = patch and isinstance(baseline, dict) and draft != baseline.get("text")
        for item, row in rows.items():
            before = row.get("before")
            after = row.get("after", row.get("proposed"))
            start = draft.find(before, offset) if isinstance(before, str) and before else -1
            if start < 0 or not isinstance(after, str):
                raise ValueError(f"Author comparison {item} requires an exact source and suggestion in draft order")
            if external_patch and (draft.find(before) != start or draft.find(before, start + 1) >= 0):
                raise ValueError(f"Author comparison {item} is ambiguous in the external draft; use section_merge")
            offset = start + len(before)
    reference = preview.get("reference_section")
    if (isinstance(reference, str) and preview.get("mode") == "section_merge"
            and preview.get("final_text") != reference):
        raise ValueError("The whole-section approval text must match the displayed author reference")
    return preview


_PAPER_SPACE = r"[^\S\r\n]"
_PAPER_NUMBER = r"[-+−]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][-+−]?\d+)?"
_PAPER_UNIT_LETTERS = "A-Za-zµμÅ°%‰ΩΩ℃Å"
_PAPER_SUPERSCRIPTS = "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻"
_PAPER_UNIT_SYMBOL = rf"[{_PAPER_UNIT_LETTERS}][{_PAPER_UNIT_LETTERS}0-9]*"
_PAPER_UNIT_POWER = (
    rf"(?:{_PAPER_SPACE}*\^{_PAPER_SPACE}*(?:\{{{_PAPER_SPACE}*[-+−]?\d+{_PAPER_SPACE}*\}}|[-+−]?\d+)"
    rf"|{_PAPER_SPACE}*[{_PAPER_SUPERSCRIPTS}]+|[-+−]\d+)"
)
_PAPER_UNIT = rf"{_PAPER_UNIT_SYMBOL}{_PAPER_UNIT_POWER}?"
_PAPER_UNIT_PART = rf"(?:{_PAPER_NUMBER}{_PAPER_SPACE}*)?{_PAPER_UNIT}"
_PAPER_UNIT_DIVIDE = r"[/⁄∕／]"
_PAPER_UNIT_MULTIPLY = r"(?:[·⋅∙×*]|\\cdot|\\times)"
_PAPER_UNIT_GROUP = (
    rf"[(（]{_PAPER_SPACE}*{_PAPER_UNIT_PART}"
    rf"(?:{_PAPER_SPACE}*(?:{_PAPER_UNIT_DIVIDE}|{_PAPER_UNIT_MULTIPLY}){_PAPER_SPACE}*{_PAPER_UNIT_PART}"
    rf"|{_PAPER_SPACE}+{_PAPER_UNIT_SYMBOL}{_PAPER_UNIT_POWER})*"
    rf"{_PAPER_SPACE}*[)）]{_PAPER_UNIT_POWER}?"
)
_PAPER_UNIT_FACTOR = rf"(?:{_PAPER_UNIT_PART}|{_PAPER_UNIT_GROUP})"
_PAPER_CHINESE_UNIT = r"(?:小时|分钟|毫秒|微秒|纳秒|秒|分|天|年|次|层|格|步|周期|单位|原子|粒子)"
_PAPER_UNIT_DIVIDE_FACTOR = rf"(?:{_PAPER_UNIT_FACTOR}|(?:{_PAPER_NUMBER}{_PAPER_SPACE}*)?{_PAPER_CHINESE_UNIT})"
_PAPER_QUANTITY = re.compile(
    rf"(?<![A-Za-z0-9.+−/^\-]){_PAPER_NUMBER}{_PAPER_SPACE}*{_PAPER_UNIT}"
    rf"(?:{_PAPER_SPACE}*{_PAPER_UNIT_DIVIDE}{_PAPER_SPACE}*(?>{_PAPER_UNIT_DIVIDE_FACTOR})"
    # A slash before a label and its own measurement separates measurements.
    rf"(?!{_PAPER_SPACE}*(?:[:：=为]|is|was)?{_PAPER_SPACE}*{_PAPER_NUMBER}{_PAPER_SPACE}*[{_PAPER_UNIT_LETTERS}])"
    rf"|{_PAPER_SPACE}*{_PAPER_UNIT_MULTIPLY}{_PAPER_SPACE}*{_PAPER_UNIT_FACTOR}"
    rf"|{_PAPER_SPACE}+{_PAPER_UNIT_SYMBOL}{_PAPER_UNIT_POWER}"
    rf"|{_PAPER_SPACE}+(?i:per){_PAPER_SPACE}+{_PAPER_UNIT_FACTOR}"
    rf"|{_PAPER_SPACE}*每{_PAPER_SPACE}*(?:{_PAPER_NUMBER}{_PAPER_SPACE}*)?"
    rf"(?:小时|分钟|毫秒|微秒|纳秒|周期|单位|[\u3400-\u9fff]|{_PAPER_UNIT}))*"
)
_PAPER_SENTENCE_SEPARATOR = re.compile(r"[。；！？;\r\n]|[.!?](?=\s|$)")
_PAPER_CONJUNCTION = re.compile(r"\b(?:and|versus|vs\.?)\b|以及|与|和|及", re.IGNORECASE)
_PAPER_CONTEXT_SEPARATOR = re.compile(
    r"[，。；、！？,;|/⁄∕／\r\n]|[.!?](?=\s|$)|\b(?:and|whereas|while|versus|vs\.?)\b|以及|而",
    re.IGNORECASE,
)
_PAPER_CONTEXT_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_-]*|[\u3400-\u9fff]+")
_PAPER_ENTITY_LABEL = re.compile(r"[A-Z](?:[-_]?[A-Z0-9]+)*|[A-Za-z]+[-_]?\d+[A-Za-z0-9_-]*")
_PAPER_SIMPLE_ENTITY = re.compile(
    rf"[ \t]*(?:(?i:sample|film|layer)[ \t]+|(?:样品|试样|薄膜)[ \t]*)?({_PAPER_ENTITY_LABEL.pattern})"
    r"[ \t]*(?:[:：=为]|(?i:is|was|measured))?[ \t]*"
)
_PAPER_CONTEXT_FILLER = frozenset("a an the of for is are was were be by at with in as to about approximately".split())
_PAPER_RESPECTIVELY = re.compile(r"\brespectively\b|分别", re.IGNORECASE)


def _paper_protected_fragments(items):
    if isinstance(items, dict):
        items = list(items.values())
    if not isinstance(items, list):
        return set()
    fragments = set()
    for item in items:
        if isinstance(item, str):
            texts = [item]
        elif isinstance(item, dict):
            texts = [item.get(key) for key in (
                "text", "fact", "content", "fragment", "quote", "verbatim", "source_text", "protected_text", "formula",
            )]
            value, unit = item.get("value"), item.get("unit", item.get("units"))
            if type(value) in (int, float, str):
                if isinstance(unit, str) and unit.strip():
                    texts.extend((f"{value} {unit}", f"{value}{unit}"))
                else:
                    texts.append(str(value))
        else:
            continue
        for value in texts:
            if isinstance(value, str) and value.strip():
                fragments.add(value.strip())
                fragments.update(_PAPER_QUANTITY.findall(value))
    return fragments


def _paper_quantity_bindings(text, quantities):
    """Associate quantities with labels and words in their neighboring clauses."""
    labels, terms = {}, {}
    prefix = _PAPER_CONTEXT_SEPARATOR.split(text[:quantities[0].start()])[-1]
    for index, quantity in enumerate(quantities):
        prev_end = quantities[index - 1].end() if index > 0 else 0
        next_start = quantities[index + 1].start() if index + 1 < len(quantities) else len(text)
        gap = _PAPER_CONTEXT_SEPARATOR.split(text[quantity.end():next_start])
        suffix = gap[0] if len(gap) > 1 or index + 1 == len(quantities) else ""
        value = quantity.group()
        leading_words = _PAPER_CONTEXT_WORD.findall(prefix)
        trailing_words = _PAPER_CONTEXT_WORD.findall(suffix)
        clause_labels = [word for word in leading_words if _PAPER_ENTITY_LABEL.fullmatch(word)]
        if not clause_labels:
            clause_labels = [word for word in trailing_words if _PAPER_ENTITY_LABEL.fullmatch(word)]
        if not clause_labels:
            sentence_prefix = _PAPER_SENTENCE_SEPARATOR.split(text[prev_end:quantity.start()])[-1]
            sentence_words = _PAPER_CONTEXT_WORD.findall(sentence_prefix)
            clause_labels = [word for word in sentence_words if _PAPER_ENTITY_LABEL.fullmatch(word)]
        for word in clause_labels:
            labels.setdefault(word, set()).add(value)
        for word in leading_words + trailing_words:
            if word.isascii():
                word = word.lower()
                if word not in _PAPER_CONTEXT_FILLER:
                    terms.setdefault(word, set()).add(value)
            else:
                for offset in range(len(word) - 1):
                    terms.setdefault(word[offset:offset + 2], set()).add(value)
        prefix = gap[-1]
    if _PAPER_RESPECTIVELY.search(text):
        for region in (text[:quantities[0].start()], text[quantities[-1].end():]):
            ordered = list(dict.fromkeys(word for word in _PAPER_CONTEXT_WORD.findall(region)
                                         if _PAPER_ENTITY_LABEL.fullmatch(word)))
            if len(ordered) == len(quantities):
                labels = {entity: {quantity.group()} for entity, quantity in zip(ordered, quantities)}
                break
            parts = [part.strip() for part in _PAPER_CONJUNCTION.split(region) if part.strip()]
            if len(parts) == len(quantities):
                paired_terms = {}
                for part, quantity in zip(parts, quantities):
                    for word in _PAPER_CONTEXT_WORD.findall(part):
                        if word.isascii():
                            key = word.lower()
                            if key not in _PAPER_CONTEXT_FILLER:
                                paired_terms.setdefault(key, set()).add(quantity.group())
                        else:
                            for offset in range(len(word) - 1):
                                paired_terms.setdefault(word[offset:offset + 2], set()).add(quantity.group())
                if len({next(iter(v)) for v in paired_terms.values() if len(v) == 1}) == len(quantities):
                    terms = paired_terms
                    break
    return labels, terms


def _paper_quantity_binding_changed(before, after, previous, current, protected):
    if len(previous) == len(current) == 1:
        old_entity = _PAPER_SIMPLE_ENTITY.fullmatch(before[:previous[0].start()])
        new_entity = _PAPER_SIMPLE_ENTITY.fullmatch(after[:current[0].start()])
        return bool(old_entity and new_entity and old_entity[1] != new_entity[1])
    if min(len(previous), len(current)) < 2:
        return False
    old_bindings = _paper_quantity_bindings(before, previous)
    new_bindings = _paper_quantity_bindings(after, current)
    for index, (old_anchors, new_anchors) in enumerate(zip(old_bindings, new_bindings)):
        pairs = {
            (next(iter(old_anchors[anchor])), next(iter(new_anchors[anchor])))
            for anchor in old_anchors.keys() & new_anchors.keys()
            if len(old_anchors[anchor]) == len(new_anchors[anchor]) == 1
        }
        moved = {(old, new) for old, new in pairs if old != new and ({old, new} & protected)}
        if index == 0:
            # A surviving explicit label can take another value or be repeated beside both values.
            old_labeled_values = {next(iter(values)) for values in old_anchors.values() if len(values) == 1}
            if len(old_labeled_values) > 1:
                for anchor, old_values in old_anchors.items():
                    added_values = new_anchors.get(anchor, set()) - old_values
                    if len(old_values) == 1 and added_values and (added_values | old_values) & protected:
                        return True
        if len({old for old, _ in pairs}) < 2 or len({new for _, new in pairs}) < 2:
            continue
        if protected <= {old for old, new in pairs if old == new}:
            # Incidental surrounding words can move when each value keeps a stable anchor.
            return any((new, old) in moved for old, new in moved)
        if moved:
            return True
    return [item.group() for item in previous if item.group() in protected] != [
        item.group() for item in current if item.group() in protected
    ]


def _check_paper_protected_text(before, after, fragments, label, *, check_bindings=False):
    previous = list(_PAPER_QUANTITY.finditer(before))
    current = list(_PAPER_QUANTITY.finditer(after))
    protected_quantities = set()
    for fragment in sorted(fragments):
        if _PAPER_QUANTITY.fullmatch(fragment):
            expected = sum(item.group() == fragment for item in previous)
            observed = sum(item.group() == fragment for item in current)
            if check_bindings and expected:
                protected_quantities.add(fragment)
        else:
            pattern = re.escape(fragment)
            if fragment[0] in "+−-.0123456789":
                pattern = r"(?<![A-Za-z0-9.+−/^\-])" + pattern
            elif fragment[0].isascii() and fragment[0].isalnum():
                pattern = r"(?<![A-Za-z0-9])" + pattern
            if (fragment[-1].isascii() and fragment[-1].isalnum()) or fragment[-1] in "µμÅ°%":
                pattern += r"(?![A-Za-z0-9µμÅ°%/^·⁰¹²³⁻]|[.+−-]\d)"
            expected = len(re.findall(pattern, before))
            observed = len(re.findall(pattern, after))
        if expected and observed != expected:
            raise ValueError(f"Local rework changed protected fact {fragment!r} in {label}: {before!r} -> {after!r}")
    if check_bindings and protected_quantities and _paper_quantity_binding_changed(
        before, after, previous, current, protected_quantities
    ):
        raise ValueError(f"Local rework changed protected fact assignments in {label}: {before!r} -> {after!r}")


def _check_paper_rework(original, revised, candidate, request, facts):
    for key in ("operation_type", "section_id", "sequence", "source", "evidence", "baselines"):
        if original.get(key) != revised.get(key):
            raise ValueError(f"Local rework changed the frozen proposal field {key}")
    previous, current = _paper_comparisons(original), _paper_comparisons(revised)
    if list(previous) != list(current):
        raise ValueError("Local rework must keep the same comparison IDs and ordering")
    if not isinstance(candidate, dict) or candidate.get("status") != "ready":
        raise ValueError("Neon did not return a ready local rework draft")
    fact_items = facts.get("protected_items") if isinstance(facts, dict) else None
    original_items = original.get("protected_items", fact_items)
    for result in (revised, candidate):
        if "protected_items" in result and result["protected_items"] != original_items:
            raise ValueError(f"Local rework changed protected_items: {original_items!r} -> {result['protected_items']!r}")
    fragments = _paper_protected_fragments(fact_items) | _paper_protected_fragments(original_items)
    edited_rows = _paper_comparisons(candidate)
    if edited_rows.keys() != set(request["rework_items"]):
        raise ValueError("Neon must return only the selected local comparisons")
    reference = original.get("reference_section", original.get("final_text"))
    if not isinstance(reference, str):
        raise ValueError("Local rework requires the first gate's complete reference_section")
    if original.get("mode") == "section_merge" and original.get("final_text") != reference:
        raise ValueError("The first whole-section preview and its reference must have identical text for local rework")
    spans = []
    offset = 0
    for item, old in previous.items():
        new = current[item]
        anchor = old.get("after")
        start = reference.find(anchor, offset) if isinstance(anchor, str) and anchor else -1
        if anchor and start < 0:
            raise ValueError(f"The first reference must contain comparison {item} in order and without overlap")
        if start >= 0:
            offset = start + len(anchor)
        if item not in request["rework_items"]:
            if new != old:
                raise ValueError(f"Local rework changed locked comparison {item}")
            continue
        replacement = new.get("after")
        if new.get("before") != old.get("before") or not isinstance(replacement, str):
            raise ValueError(f"Local rework must keep the author source for {item}")
        if (edited_rows[item].get("before") != new.get("before")
                or edited_rows[item].get("after") != replacement):
            raise ValueError(f"The prepared comparison must preserve the Neon local edit for {item}")
        protected = old.get("protected_item_ids")
        if new.get("protected_item_ids") != protected or edited_rows[item].get("protected_item_ids") != protected:
            raise ValueError(f"Local rework changed the protected items for comparison {item}")
        row_items = old.get("protected_items")
        for row in (new, edited_rows[item]):
            if "protected_items" in row and row["protected_items"] != row_items:
                raise ValueError(f"Local rework changed protected_items for comparison {item}: "
                                 f"{row_items!r} -> {row['protected_items']!r}")
        if replacement != anchor:
            if start < 0 or reference.find(anchor) != start or reference.find(anchor, start + 1) >= 0:
                raise ValueError(f"Local rework requires a unique reference match for {item}")
            row_fragments = fragments | _paper_protected_fragments(row_items)
            if protected and not any(fragment in anchor for fragment in row_fragments):
                row_fragments.update(_PAPER_QUANTITY.findall(anchor))
            _check_paper_protected_text(anchor, replacement, row_fragments, f"comparison {item}", check_bindings=True)
            spans.append((start, offset, replacement))
    original_reference = reference
    for start, stop, replacement in reversed(spans):
        reference = reference[:start] + replacement + reference[stop:]
    if reference != original_reference:
        _check_paper_protected_text(original_reference, reference, fragments, "the reference section")
    if (revised.get("mode") != "section_merge" or revised.get("reference_section") != reference
            or revised.get("final_text") != reference or revised.get("changes")):
        raise ValueError("The new whole-section preview must contain exactly the selected local edits")


def _paper_transaction(command, args, *, data=None, deadline=None):
    script = _PAPER_TRANSACTION_SCRIPT
    timeout = 30
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic())
        if timeout <= 0:
            raise TimeoutError(f"Paper transaction {command} deadline exceeded before execution.")
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(script), command, *args],
            input=None if data is None else _prompt_json(data).encode("utf-8"),
            capture_output=True, timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Paper transaction {command} timed out") from exc
    try:
        receipt = _strict_json(result.stdout.decode("utf-8"))
    except ValueError as exc:
        raise RuntimeError(f"Paper transaction {command} returned no usable receipt") from exc
    if not isinstance(receipt, dict) or result.returncode or receipt.get("ok") is not True:
        reason = receipt.get("error") if isinstance(receipt, dict) else None
        raise ValueError(reason or f"Paper transaction {command} failed")
    return receipt


def _paper_preflight(workdir, proposal, *, author_input=_MISSING, deadline=None):
    if workdir is None:
        raise ValueError("Paper preflight requires an existing paper workdir")
    args = ["--workdir", str(workdir), "--proposal", "-"]
    if author_input is not _MISSING:
        args.append("--with-author-input")
        proposal = {"proposal": proposal, "author_input": author_input}
    return _paper_transaction("preflight", args, data=proposal, deadline=deadline)


def _gate_downstream_nodes(workflow, checkpoint, gate_id):
    """Return active nodes reachable from gate_id once this gate is approved."""
    nodes, incoming, _, order = _graph(workflow)
    finals = [node_id for node_id in order if nodes[node_id]["type"] == "final_output"]
    active = set(finals)
    for node_id in reversed(order):
        if node_id in active:
            active.update(incoming[node_id])
    skipped = set(checkpoint.get("skipped", ()))
    routes = checkpoint.get("route_targets", {})
    decisions = {**checkpoint.get("decisions", {}), gate_id: {"decision": "approve"}}
    downstream = {gate_id}
    for node_id in order:
        if node_id == gate_id or node_id not in active or node_id in skipped:
            continue
        sources = incoming[node_id]
        if not any(source in downstream and routes.get(source, node_id) == node_id for source in sources):
            continue
        if any(decisions.get(req, {}).get("decision", "approve") != "approve"
               for req in nodes[node_id]["config"].get("requires_gates", [])):
            continue
        downstream.add(node_id)
    downstream.discard(gate_id)
    return [nodes[node_id] for node_id in order if node_id in downstream]


def _approval_workdirs(workflow, checkpoint, *, require_live_workdir=False, require_workspace_model_workdir=False):
    """Resolve all writer directories before claiming a gate or creating approval files."""
    gate_id = checkpoint["awaiting_gate"]["node_id"]
    _check_bound_workdir(workflow, checkpoint)
    workdirs = {}
    for node in workflow["nodes"]:
        config = node["config"]
        if config.get("approval_handoff") != _APPROVAL_SCHEMA or config.get("requires_gates") != [gate_id]:
            continue
        path = _resolve_existing_dir(_node_workdir(workflow, config, checkpoint))
        if path is not None:
            workdirs[node["id"]] = path
            continue
        raise ValueError(f"Write approval for node {node['id']} requires an existing project directory (workdir).")
    if require_live_workdir or require_workspace_model_workdir:
        for node in _gate_downstream_nodes(workflow, checkpoint, gate_id):
            config = node["config"]
            preset = config.get("capability_preset", workflow.get("capability_preset", "read_only"))
            needs_workdir = (
                ((require_live_workdir or require_workspace_model_workdir)
                 and node["type"] == "model" and preset == "workspace_edit"
                 and gate_id in config.get("requires_gates", []))
                or (require_live_workdir and node["type"] == "tool" and config.get("tool_name") == "run_verifier")
            )
            if needs_workdir and _resolve_existing_dir(_node_workdir(workflow, config, checkpoint)) is None:
                raise ValueError(f"Write approval for node {node['id']} requires an existing project directory (workdir).")
    return workdirs


def _canonical_record(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _verify_frozen_record(path, expected_digest):
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH):
        raise ValueError("Approval record must be a read-only regular file")
    content = path.read_bytes()
    if sha256(content).hexdigest() != expected_digest:
        raise ValueError("Approval record digest does not match the frozen approval")
    return content


def _publish_frozen_record(path, content, digest):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        if not os.path.lexists(path):
            with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.chmod(0o444)
            try:
                if os.name == "nt":
                    temporary.rename(path)  # Windows rename cannot replace an existing destination.
                else:
                    os.link(temporary, path)
            except FileExistsError:
                pass
        _verify_frozen_record(path, digest)
    finally:
        if temporary is not None and temporary.exists():
            if os.name == "nt":
                temporary.chmod(0o600)
            temporary.unlink()


def _freeze_approval(gate, decision, workdir, approval_dir):
    root = Path(approval_dir).resolve() if approval_dir is not None else workdir / ".agentbridge-approvals"
    if approval_dir is None and root.is_symlink():
        raise ValueError("Project approval directory must not be a symbolic link")
    record = {
        "schema": _APPROVAL_SCHEMA,
        "gate_id": gate["node_id"],
        "checkpoint_id": gate["checkpoint_id"],
        "workdir": str(workdir),
        "preview": gate["preview"],
        "user_choice": decision,
    }
    content = _canonical_record(record)
    op_id = sha256(content).hexdigest()
    path = root / f"{op_id}.json"
    _publish_frozen_record(path, content, op_id)
    return {
        "schema": _APPROVAL_SCHEMA, "path": str(path), "op_id": op_id,
        "gate_id": gate["node_id"], "checkpoint_id": gate["checkpoint_id"],
    }


def _read_write_approval_record(approval):
    if not isinstance(approval, dict) or approval.get("schema") != _APPROVAL_SCHEMA:
        raise ValueError("Missing frozen write approval")
    op_id, path = approval.get("op_id"), approval.get("path")
    if (not isinstance(op_id, str) or not _SHA256.fullmatch(op_id)
            or not isinstance(path, str) or not Path(path).is_absolute() or Path(path).name != f"{op_id}.json"):
        raise ValueError("Invalid frozen write approval reference")
    record = _strict_json(_verify_frozen_record(Path(path), op_id))
    if (not isinstance(record, dict) or any(record.get(key) != approval.get(key)
            for key in ("schema", "checkpoint_id", "gate_id"))
            or record.get("user_choice", {}).get("decision") != "approve"):
        raise ValueError("Frozen approval record does not match the pending write")
    return record


def _validate_write_approval(workflow, node_id, config, state):
    approval = state.get("write_approvals", {}).get(node_id)
    record = _read_write_approval_record(approval)
    if record["gate_id"] != config["requires_gates"][0]:
        raise ValueError("Invalid frozen write approval gate")
    workdir = _node_workdir(workflow, config, state)
    if workdir is None or record.get("workdir") != str(Path(workdir).resolve()):
        raise ValueError("Write workdir does not match the frozen approval")
    return approval


def _require_write_receipt(result, approval):
    if not isinstance(result, dict) or result.get("status") != "written":
        raise ValueError("Writer did not return a successful receipt_v1")
    if result.get("op_id") != approval["op_id"]:
        raise ValueError("Writer receipt op_id does not match the frozen approval")


def _build_zotero_template():
    workflow = compile_intent_to_v3({
        "name": "Zotero 审批演示", "goal": "Review selected literature and approve an excerpt preview.",
        "project_id": "zotero_intro_lib", "steps": [
            {"id": "plan_topics", "kind": "model", "role": "planner", "label": "规划检索"},
            {"id": "zotero_recall", "kind": "tool", "tool_name": "zotero_recall", "label": "检索候选", "capability_preset": "local_tool_access"},
            {"id": "gate_confirm_extract", "kind": "human_gate", "label": "确认候选", "prompt": "确认候选条目并生成摘录预览？"},
            {"id": "zotero_extract_preview", "kind": "tool", "tool_name": "zotero_extract_preview", "label": "摘录预览", "capability_preset": "local_tool_access"},
            {"id": "evidence_review", "kind": "model", "role": "reviewer", "label": "审核证据"},
            {"id": "gate_confirm_write", "kind": "human_gate", "label": "确认预览", "prompt": "确认该预览并生成应用回执？", "inputs": {"preview": "zotero_extract_preview", "review": "evidence_review"}},
            {"id": "zotero_apply", "kind": "tool", "tool_name": "zotero_apply", "label": "应用预览", "capability_preset": "workspace_edit"},
        ],
    })
    return {
        "id": "zotero_v3_gated", "format_version": 3, "name": workflow["name"],
        "description": "使用模拟数据演示候选确认和预览审批。", "workflow": workflow,
    }


ZOTERO_V3_TEMPLATE = _build_zotero_template()


def _curated_template(flow_id, name, category, description, steps, *, project_id=None, blocked=None):
    sequence = [("input", "user_input", "提出任务", {}), *steps,
                ("final_output", "final_output", "交付结果", {})]
    nodes = [
        {"id": node_id, "type": kind, "label": label, "config": config,
         "position": {"x": 260 * index, "y": 100}}
        for index, (node_id, kind, label, config) in enumerate(sequence)
    ]
    pairs = [(source[0], target[0]) for source, target in zip(sequence, sequence[1:])]
    if blocked is not None:
        router, branch_id, label = blocked
        router_index = next(index for index, step in enumerate(sequence) if step[0] == router)
        nodes.append({"id": branch_id, "type": "final_output", "label": label, "config": {},
                      "position": {"x": 260 * (router_index + 1), "y": 300}})
        pairs.append((router, branch_id))
    edges = [{"id": f"edge_{index}", "source": source, "target": target}
             for index, (source, target) in enumerate(pairs, 1)]
    project = {"project_id": project_id} if project_id is not None else {}
    workflow = validate_workflow_v3({
        "format_version": 3, "name": name, "category": category, "goal": description,
        "nodes": nodes, "edges": edges, **project,
    })
    return {"id": flow_id, "format_version": 3, "name": name, "category": category,
            "description": description, "workflow": workflow, **project}


CURATED_V3_TEMPLATES = (
    _curated_template(
        "zotero_obsidian_live", "Zotero → Obsidian 文献素材库流", "literature",
        "规划主题、确认文献候选、核对摘录证据，经批准后应用预览。",
        [
            ("plan_topics", "model", "规划检索主题", {
                "role": "planner", "capability_preset": "read_only",
                "system_prompt": '从用户问题提取检索主题。仅输出 JSON 对象 {"topics":[{"name":"主题","keywords":["检索词"]}]}，按需增加 collections、existing_file 和 evidence_needs。',
            }),
            ("zotero_recall", "tool", "召回文献候选", {
                "tool_name": "zotero_recall", "capability_preset": "local_tool_access",
                "inputs": {"plan": "plan_topics"},
            }),
            ("gate_confirm_extract", "human_gate", "确认候选条目", {
                "prompt": "检查候选条目的标题和来源，确认后生成摘录预览。",
            }),
            ("zotero_extract_preview", "tool", "生成摘录预览", {
                "tool_name": "zotero_extract_preview", "capability_preset": "local_tool_access",
                "requires_gates": ["gate_confirm_extract"],
                "inputs": {"plan": "plan_topics", "candidates": "zotero_recall"},
            }),
            ("evidence_review", "model", "审核摘录证据", {
                "role": "reviewer", "capability_preset": "read_only",
                "system_prompt": '检查预览摘录的来源、页码及证据与主题的对应关系。输出 JSON 对象 {"ok":布尔值,"feedback":"审核意见"}。证据可核对且预览有效时将 ok 设为 true，说明需要复核的条目。',
            }),
            ("route_evidence", "router", "按证据审核结果分流", {
                "field": "ok", "field_type": "boolean", "routes": {"true": "gate_confirm_write"},
                "default": "review_blocked",
            }),
            ("gate_confirm_write", "human_gate", "确认写入 Obsidian", {
                "prompt": "核对预览中的摘录、页码、目标文件与审核意见，确认后应用本次预览。",
                "inputs": {"preview": "zotero_extract_preview", "review": "evidence_review"},
            }),
            ("zotero_apply", "tool", "应用已批准的预览", {
                "tool_name": "zotero_apply", "capability_preset": "workspace_edit",
                "requires_gates": ["gate_confirm_extract", "gate_confirm_write"],
                "inputs": {"preview": "zotero_extract_preview"},
            }),
        ], project_id="zotero_intro_lib", blocked=("route_evidence", "review_blocked", "证据待复核"),
    ),
    _curated_template(
        "research_project_flow", "科研课题研究与计算流", "research",
        "审核可检验假设，锁定方案，实施计算并运行独立验证，审计结论后审批交付。",
        [
            ("scientific_hypothesis_review", "model", "审核科学假设", {
                "role": "scientist", "capability_preset": "read_only",
                "system_prompt": "说明可检验的假设、可观测量、对照组、误差来源和否决条件。区分已有观测与待验证机制。",
            }),
            ("plan_research_architecture", "model", "规划研究与计算", {
                "role": "coordinator", "capability_preset": "read_only",
                "system_prompt": "基于假设审查列出最小验证方案、输入、单位、输出、可复现条件和独立验收步骤。",
                "inputs": {"question": "input", "hypothesis": "scientific_hypothesis_review"},
            }),
            ("gate_lock_hypothesis", "human_gate", "锁定假设和验收标准", {
                "prompt": "确认假设、对照、单位、工作目录与验收标准，批准后开始实施。",
                "inputs": {"hypothesis": "scientific_hypothesis_review", "plan": "plan_research_architecture"},
            }),
            ("implement_simulation", "model", "实施最小可复现计算", {
                "role": "executor", "capability_preset": "workspace_edit", "requires_gates": ["gate_lock_hypothesis"],
                "system_prompt": "在批准的工作范围内实施最小计算，报告输入、运行状态、输出路径和已知偏差。保持独立验收文件和只读输入完整。",
            }),
            ("run_independent_verifier", "tool", "运行独立验证", {
                "tool_name": "run_verifier", "capability_preset": "local_tool_access",
            }),
            ("scientific_claim_audit", "model", "审计科学结论", {
                "role": "scientist", "capability_preset": "read_only",
                "system_prompt": '核对假设、实施结果和独立验证回执，区分模拟观测、候选机制、已验证机制。输出 JSON 对象 {"ok":布尔值,"feedback":"证据与修订意见"}。达到锁定的验收标准才把 ok 设为 true，注明演示回执的证据范围。',
                "inputs": {"plan": "gate_lock_hypothesis", "implementation": "implement_simulation", "verification": "run_independent_verifier"},
            }),
            ("route_scientific_verdict", "router", "按科学审计结果分流", {
                "field": "ok", "field_type": "boolean", "routes": {"true": "gate_confirm_release"},
                "default": "scientific_revision_needed", "requires_verifier": "run_independent_verifier",
            }),
            ("gate_confirm_release", "human_gate", "确认交付", {
                "prompt": "检查验证回执和结论的适用范围，确认后交付。",
                "inputs": {"audit": "scientific_claim_audit", "verification": "run_independent_verifier"},
            }),
        ], blocked=("route_scientific_verdict", "scientific_revision_needed", "按审计意见修订"),
    ),
    _curated_template(
        "engineering_build_flow", "工程与工具构建流", "engineering",
        "审批变更范围后实施并运行测试，再交付代码审查结果。",
        [
            ("plan_engineering", "model", "拟定工程方案", {
                "role": "coordinator", "capability_preset": "read_only",
                "system_prompt": "列出交付项、工作目录、兼容性要求、变更范围和可验证的验收条件。",
            }),
            ("gate_confirm_scope", "human_gate", "批准变更范围", {
                "prompt": "确认变更范围、工作目录和验收条件，批准后开始修改代码。",
            }),
            ("implement_code", "model", "实施代码改动", {
                "role": "executor", "capability_preset": "workspace_edit", "requires_gates": ["gate_confirm_scope"],
                "system_prompt": "按批准的范围实施并说明变更文件、关键行为和兼容性验证。",
            }),
            ("run_tests", "tool", "运行项目测试", {
                "tool_name": "run_verifier", "capability_preset": "local_tool_access",
            }),
            ("review_code", "model", "审查变更和测试", {
                "role": "reviewer", "capability_preset": "read_only",
                "system_prompt": "检查实际变更和测试回执，报告复现步骤、失败项与是否满足验收条件。",
                "inputs": {"scope": "gate_confirm_scope", "implementation": "implement_code", "verification": "run_tests"},
            }),
        ],
    ),
)


def _load_template_file(filename):
    path = Path(__file__).resolve().parents[1] / "templates" / filename
    template = json.loads(path.read_text(encoding="utf-8"))
    template["workflow"] = validate_workflow_v3(template["workflow"])
    return template


ENGINEERING_ASTRA_FIRST_TEMPLATE = _load_template_file("engineering_build_astra_first_flow.json")
RESEARCH_DUAL_AUDIT_TEMPLATE = _load_template_file("research_project_dual_audit_flow.json")
NEON_DISPATCH_TEMPLATE = _load_template_file("neon_understand_dispatch_flow.json")


class WorkflowNodeExecutionError(RuntimeError):
    """Raised when a V3 node fails while preserving completed-node checkpoint state."""

    def __init__(self, message, *, node_id, state):
        super().__init__(message)
        self.node_id = node_id
        self.checkpoint = state
        self.trace = state.get("trace", [])
        self.active_bindings = state.get("active_bindings", {})


class _ModelInvocationError(RuntimeError):
    def __init__(self, message, details):
        super().__init__(message)
        self.details = details


class _RoundLimits:
    def __init__(self, schedule, state=None):
        allowance = schedule.get("turn_timeout_s", DEFAULT_SCHEDULE["turn_timeout_s"])
        saved = (state or {}).get("remaining_turn_budget_s")
        if type(saved) in (int, float) and isfinite(saved):
            allowance = min(allowance, max(0, saved))
        self.deadline = time.monotonic() + allowance
        self._state = state
        max_calls = schedule.get("max_calls_per_turn")
        if max_calls is None:
            self.calls_remaining = None
        else:
            used = max(0, int((state or {}).get("calls_used", 0)))
            self.calls_remaining = max(0, max_calls - used)

    def check_deadline(self, kind):
        if time.monotonic() >= self.deadline:
            raise TimeoutError(f"{kind.capitalize()} deadline exceeded before execution.")

    def save_remaining(self):
        self._state["remaining_turn_budget_s"] = max(0, self.deadline - time.monotonic())

    def check_calls(self):
        if self.calls_remaining == 0:
            raise RuntimeError("Model call budget exhausted (max_calls_per_turn).")

    def reserve_call(self):
        self.check_calls()
        if self.calls_remaining is not None:
            self.calls_remaining -= 1
        if self._state is not None:
            self._state["calls_used"] = int(self._state.get("calls_used", 0)) + 1


class WorkflowV3Executor:
    """Execute a declared graph and retain only serializable, redacted state."""

    def __init__(self, registry, model_runner=None, tool_runner=None, *, adapter_registry=None, extra_cards=None,
                 tool_plugins=None, on_node_event=None, before_external_node=None):
        self.registry = registry
        self.extra_cards = extra_cards or (lambda: ())
        self.adapter_registry = adapter_registry if adapter_registry is not None else AdapterRegistry()
        self.model_runner = model_runner
        self.tool_runner = tool_runner
        self.tool_plugins = tool_plugins
        self.on_node_event = on_node_event
        self.before_external_node = before_external_node

    def _safe(self, value, *cards):
        return _json_data(self.registry.redact_secrets(value, extra_cards=(*self.extra_cards(), *cards)))

    def run(
        self, workflow, user_input, *, model_overrides=None, workdir=None, history=None, project_id=None,
        flow_id=None, thread_context=None, continuation_context=None, continuation_feedback=None,
    ):
        workflow = validate_workflow_v3(workflow)
        workdir = bind_engineering_workdir(workflow, workdir)
        state = {
            "version": 1, "workflow_digest": _workflow_digest(workflow),
            "user_input": self._safe(user_input), "workdir": self._safe(workdir),
            "history": self._safe(history or []), "model_overrides": self._safe(_overrides(model_overrides)),
            "outputs": {}, "skipped": [], "route_targets": {}, "decisions": {},
            "trace": [], "active_bindings": {}, "agy_conversations": {}, "retry_notes": {},
            "calls_used": 0,
        }
        if project_id is not None:
            state["project_id"] = self._safe(project_id)
        if thread_context is not None:
            state["thread_context"] = self._safe(thread_context)
        if continuation_context is not None:
            state["continuation_context"] = self._safe(continuation_context)
        if continuation_feedback is not None:
            state["continuation_feedback"] = self._safe(continuation_feedback)
        if thread_context is not None or continuation_context is not None:
            state["thread_context_nodes"] = sorted(thread_model_nodes(flow_id, workflow))
        return self._execute(workflow, state)

    def validate_checkpoint(self, workflow, checkpoint, *, allow_failed=False):
        expected_key = "failed_node" if allow_failed else "awaiting_gate"
        if (
            not isinstance(checkpoint, dict) or checkpoint.get("version") != 1
            or checkpoint.get("workflow_digest") != _workflow_digest(workflow)
            or not checkpoint.get(expected_key)
        ):
            raise ValueError(
                "Checkpoint does not match a failed workflow" if allow_failed
                else "Checkpoint does not match a paused workflow"
            )

    def retry(self, workflow, checkpoint, *, model_overrides=None, user_input=""):
        workflow = validate_workflow_v3(workflow)
        self.validate_checkpoint(workflow, checkpoint, allow_failed=True)
        state = deepcopy(checkpoint)
        round_limits = _RoundLimits(workflow.get("schedule", {}), state=state)
        _check_bound_workdir(workflow, state)
        failed = state.pop("failed_node")
        node_id = failed.get("node_id")
        # Drop one-shot effort overrides from the failed attempt so omitting effort on retry
        # re-resolves the node's effective effort; explicit retry overrides still apply.
        prior_without_effort = {
            slot: {key: value for key, value in binding.items() if key != "effort"}
            for slot, binding in (state.get("model_overrides") or {}).items()
            if isinstance(binding, dict) and any(key != "effort" for key in binding)
        }
        state["model_overrides"] = self._safe(_merge_overrides(prior_without_effort, model_overrides))
        state.setdefault("agy_conversations", {})
        retry_notes = state.setdefault("retry_notes", {})
        note = user_input.strip() if isinstance(user_input, str) else user_input
        if note and node_id:
            retry_notes[node_id] = self._safe(note)
        if node_id:
            state["outputs"].pop(node_id, None)
            if node_id in state["skipped"]:
                state["skipped"] = [item for item in state["skipped"] if item != node_id]
        state["trace"].append({
            "node_id": node_id, "type": failed.get("type", "model"), "event": "retry",
        })
        return self._execute(workflow, state, round_limits=round_limits)

    @staticmethod
    def validate_paper_gate(workflow, checkpoint, *, decision, user_input, deadline=None):
        gate = checkpoint["awaiting_gate"]
        config = next(node["config"] for node in workflow["nodes"] if node["id"] == gate["node_id"])
        if (decision == "approve" and (user_input.strip() if isinstance(user_input, str) else user_input)
                and any(node["type"] == "tool" and node["config"]["tool_name"] == PAPER_STYLE_WRITE
                        and node["config"].get("requires_gates") == [gate["node_id"]] for node in workflow["nodes"])):
            raise ValueError("Approve the frozen style card without edits, or use decision=revise for changes.")
        if not (branch := config.get("paper_local_rework")):
            return None
        effective_deadline = (
            deadline if deadline is not None
            else _RoundLimits(workflow.get("schedule", {}), state=checkpoint).deadline
        )
        request = _structured(user_input)
        if decision == "approve":
            if isinstance(request, dict) and "action" in request:
                raise ValueError("Use decision=revise to request another edit or local rework")
            preview = gate["preview"]
            workdir = _resolve_existing_dir(_node_workdir(workflow, config, checkpoint))
            _paper_preflight(workdir, preview, author_input=user_input, deadline=effective_deadline)
            return None
        if decision != "revise":
            return None
        if not isinstance(request, dict) or request.get("action") != "local_rework":
            return None
        if "paper_rework" in checkpoint:
            raise ValueError("This section has already used its one local rework round")
        router = branch["router"]
        preview = gate["preview"]
        if (not isinstance(preview, dict) or preview.get("operation_type") != "author_polish"
                or checkpoint["route_targets"].get(router) != gate["node_id"]):
            raise ValueError("Local rework is available only for the first author_polish preview")
        items = _paper_comparisons(preview)
        locked, selected = request.get("locked_items", []), request.get("rework_items")
        instruction = _text(request.get("instruction"), "Local rework instruction")
        if (not isinstance(locked, list) or not isinstance(selected, list) or not selected
                or any(not isinstance(item, str) or item not in items for item in [*locked, *selected])
                or len(set(locked + selected)) != len(locked) + len(selected)):
            raise ValueError("Lock and rework lists must use distinct existing comparison IDs")
        workdir = _resolve_existing_dir(_node_workdir(workflow, config, checkpoint))
        _paper_preflight(workdir, preview, deadline=effective_deadline)
        return {
            "router": router, "target": branch["target"], "instruction": instruction,
            "rework_items": selected, "locked_items": [item for item in items if item not in selected],
        }

    def resume(self, workflow, checkpoint, *, decision="approve", checkpoint_id=None, user_input="", model_overrides=None,
               approval_dir=None):
        if decision not in DECISIONS:
            raise ValueError("decision must be approve, reject, or revise")
        workflow = validate_workflow_v3(workflow)
        self.validate_checkpoint(workflow, checkpoint)
        state = deepcopy(checkpoint)
        round_limits = _RoundLimits(workflow.get("schedule", {}), state=state)
        gate = state.pop("awaiting_gate")
        if checkpoint_id is not None and checkpoint_id != gate["checkpoint_id"]:
            raise ValueError("Stale checkpoint_id")
        node_id = gate["node_id"]
        gate_node = next(node for node in workflow["nodes"] if node["id"] == node_id)
        if gate_node["config"].get("require_checkpoint_id") and checkpoint_id is None:
            raise ValueError("Pass the pending checkpoint_id to decide this human gate")
        if decision == "approve" and gate_node["config"].get("paper_local_rework") and "paper_context" in state:
            notes = _refresh_paper_context(workflow, state)
            if notes:
                state.setdefault("paper_drift_notes", []).extend(notes)
            refreshed = _paper_context_preview(state, gate["preview"])
            if notes or refreshed != gate["preview"]:
                refreshed_id = uuid4().hex
                state["awaiting_gate"] = {**gate, "checkpoint_id": refreshed_id, "preview": refreshed}
                state["trace"].append({"node_id": node_id, "type": "human_gate", "event": "awaiting_human",
                                       "checkpoint_id": refreshed_id})
                round_limits.save_remaining()
                return self._result(state, "awaiting_human")
        rework = self.validate_paper_gate(
            workflow, checkpoint, decision=decision, user_input=user_input, deadline=round_limits.deadline,
        )
        incoming = _overrides(model_overrides)
        base_overrides = {
            slot: (
                {key: value for key, value in binding.items() if key != "effort"}
                if slot in incoming and "effort" not in incoming[slot]
                else dict(binding)
            )
            for slot, binding in (state.get("model_overrides") or {}).items()
            if isinstance(binding, dict)
        }
        base_overrides = {slot: binding for slot, binding in base_overrides.items() if binding}
        state["model_overrides"] = self._safe(_merge_overrides(base_overrides, incoming))
        state["decisions"][node_id] = {"decision": decision, "user_input": self._safe(user_input)}
        state["trace"].append({
            "node_id": node_id, "type": "human_gate", "event": "decision", "decision": decision,
            "checkpoint_id": gate["checkpoint_id"],
        })
        if rework:
            if "paper_context" in state:
                state.setdefault("paper_drift_notes", []).extend(_refresh_paper_context(workflow, state))
            state["paper_rework"] = rework
            state["decisions"][node_id]["user_input"] = {
                key: rework[key] for key in ("locked_items", "rework_items", "instruction")
            }
            state["route_targets"][rework["router"]] = rework["target"]
            _, _, outgoing, order = _graph(workflow)
            branch = {rework["target"]}
            for candidate in order:
                if candidate in branch:
                    branch.update(outgoing[candidate])
            state["skipped"] = [item for item in state["skipped"] if item not in branch]
            return self._execute(workflow, state, round_limits=round_limits)
        if decision != "approve":
            return self._result(state, "rejected" if decision == "reject" else "revision_requested")
        if node_id == "gate_confirm_write" and workflow != ZOTERO_V3_TEMPLATE["workflow"]:
            run_id = _approved_zotero_run_id(workflow, state["outputs"], gate["preview"])
            if run_id is not None:
                state["approved_run_id"] = run_id
        workdirs = _approval_workdirs(workflow, checkpoint)
        preview = gate["preview"]
        if gate_node["config"].get("paper_local_rework") and preview.get("operation_type") in (
            "revise", "author_polish", "direct_apply",
        ):
            preview = {**preview, "source_mode": preview.get("source_mode", preview["operation_type"])}
            gate = {**gate, "preview": preview}
        style_writers = {node["id"] for node in workflow["nodes"]
                         if node["type"] == "tool" and node["config"]["tool_name"] == PAPER_STYLE_WRITE}
        style_approval_dir = approval_dir
        if style_writers.intersection(workdirs):
            # SessionRuntime supplies its external state directory. Low-level
            # callers can resume without it and still keep records off-project.
            default_dir = Path(gettempdir()) / "agentbridge-paper-style-approvals"
            style_approval_dir = Path(approval_dir or default_dir).resolve()
            for writer_id in style_writers.intersection(workdirs):
                if style_approval_dir.is_relative_to(workdirs[writer_id]):
                    style_approval_dir = default_dir.resolve()
                if style_approval_dir.is_relative_to(workdirs[writer_id]):
                    raise ValueError("Style approval records require a directory outside the paper project")
        approved_writers = {
            writer_id: _freeze_approval(gate, state["decisions"][node_id], workdir,
                                        style_approval_dir if writer_id in style_writers else approval_dir)
            for writer_id, workdir in workdirs.items()
        }
        gate_output = gate["preview"]
        if approved_writers:
            state.setdefault("write_approvals", {}).update(approved_writers)
            refs = next(iter(approved_writers.values())) if len(approved_writers) == 1 else approved_writers
            gate_output = {"write_approval": refs}
        state["outputs"][node_id] = gate_output
        return self._execute(workflow, state, round_limits=round_limits)

    @staticmethod
    def _result(state, status, output=None):
        gate = state.get("awaiting_gate") or {}
        return {
            "status": status, "output": output, "awaiting_gate": gate or None,
            "checkpoint_id": gate.get("checkpoint_id"), "gate_id": gate.get("node_id"),
            "prompt_summary": gate.get("prompt_summary"), "preview": gate.get("preview"),
            "trace": state["trace"], "active_bindings": state["active_bindings"], "checkpoint": state,
        }

    def _execute(self, workflow, state, *, round_limits=None):
        if round_limits is None:
            round_limits = _RoundLimits(workflow.get("schedule", {}), state=state)
        nodes, incoming, _, order = _graph(workflow)
        finals = [node_id for node_id in order if nodes[node_id]["type"] == "final_output"]
        active = set(finals)
        for node_id in reversed(order):
            if node_id in active:
                active.update(incoming[node_id])
        outputs, routes, trace = state["outputs"], state["route_targets"], state["trace"]
        skipped = set(state["skipped"])
        reference_key = next((key for key in ("thread_context", "continuation_context") if state.get(key)), None)
        reference_targets = {
            node_id for node_id in state.get("thread_context_nodes", [])
            if node_id in active and nodes[node_id]["type"] == "model"
            and nodes[node_id]["config"].get("include_thread_context") is not False
        }
        if reference_key:
            reference_targets.update(node_id for node_id in active if nodes[node_id]["type"] == "model"
                                     and nodes[node_id]["config"].get("include_thread_context") is True)
        for node_id in order:
            if node_id not in active or node_id in outputs or node_id in skipped:
                continue
            node = nodes[node_id]
            kind, config = node["type"], node["config"]
            sources = incoming[node_id]
            upstream = {
                source: outputs[source] for source in sources
                if source in outputs and (source not in routes or routes[source] == node_id)
            }
            if (sources and not upstream) or any(
                state["decisions"].get(gate, {}).get("decision") != "approve"
                for gate in config.get("requires_gates", [])
            ):
                state["skipped"].append(node_id)
                skipped_id = uuid4().hex
                trace.append({
                    "node_id": node_id, "type": kind, "event": "skipped",
                    **({"metric_id": skipped_id} if kind == "model" else {}),
                })
                if kind == "model":
                    self._emit_metric(
                        workflow, node,
                        {
                            "role": config.get("role") or "",
                            "card_id": config.get("card_id") or "",
                            "model_id": "",
                            "provider": "",
                            "effort": config.get("effort_override") or "",
                        },
                        {
                            "usage": normalize_usage(None),
                            "prompt_chars": 0,
                            "output_chars": 0,
                            "started_at": datetime.now(UTC).isoformat(timespec="milliseconds"),
                        },
                        metric_id=skipped_id, latency_ms=0, status="skipped",
                    )
                continue
            payload = next(iter(upstream.values())) if len(upstream) == 1 else upstream
            if not sources:
                payload = state["user_input"]
            if config.get("inputs"):
                omit_skipped = workflow.get("schedule", {}).get("omit_skipped_inputs", False)
                payload = {
                    key: outputs.get(source) for key, source in config["inputs"].items()
                    if not omit_skipped or source in outputs
                }
            if kind == "human_gate":
                checkpoint_id = uuid4().hex
                if workflow.get("require_explicit_workdir"):
                    _check_bound_workdir(workflow, state)
                    payload = {"workdir": state["workdir"], "plan": payload}
                state["awaiting_gate"] = {
                    "node_id": node_id, "gate_id": node_id, "checkpoint_id": checkpoint_id,
                    "prompt_summary": self._safe(config["prompt"]), "preview": payload,
                }
                trace.append({"node_id": node_id, "type": kind, "event": "awaiting_human", "checkpoint_id": checkpoint_id})
                round_limits.save_remaining()
                return self._result(state, "awaiting_human")
            node_reference = None
            if kind == "model" and reference_key:
                include_reference = config.get("include_thread_context")
                if include_reference is None:
                    include_reference = node_id in reference_targets
                    if not include_reference and not (reference_targets and reference_targets.intersection(
                        _reachable_execution_nodes(nodes, incoming, order, active, state)
                    )):
                        include_reference = state.setdefault("context_model_id", node_id) == node_id
                if include_reference:
                    node_reference = reference_key
            try:
                # Pause only between nodes. An explicit pause does not consume turn time.
                round_limits.deadline += task_control.boundary()
                value, details = self._invoke(
                    workflow, node, payload, upstream, state, round_limits=round_limits, reference_key=node_reference,
                )
            except Exception as exc:
                error_text = sanitize_error_text(self._safe(str(exc) or type(exc).__name__))
                state["failed_node"] = {
                    "node_id": node_id,
                    "type": kind,
                    "label": node.get("label") or node_id,
                    "error_message": error_text,
                }
                details = exc.details if isinstance(exc, _ModelInvocationError) else {}
                trace.append(self._safe({
                    "node_id": node_id, "type": kind, "event": "failed", "error_message": error_text, **details,
                }))
                round_limits.save_remaining()
                raise WorkflowNodeExecutionError(error_text, node_id=node_id, state=self._safe(deepcopy(state))) from None
            outputs[node_id] = self._safe(value)
            trace.append(self._safe({"node_id": node_id, "type": kind, "event": "completed", **details}))
        values = {node_id: outputs[node_id] for node_id in finals if node_id in outputs}
        output = next(iter(values.values())) if len(values) == 1 else values or None
        round_limits.save_remaining()
        return self._result(state, "completed", output)

    def _invoke(self, workflow, node, payload, upstream, state, *, round_limits, reference_key=None):
        node_id, kind, config = node["id"], node["type"], node["config"]
        if kind == "user_input":
            return state["user_input"], {}
        if kind == "context":
            if "text" in config:
                return config["text"], {}
            return {"input": payload, "context": config.get("data", {})}, {}
        if kind == "router":
            if _router_source(config, upstream) in state.get("invalid_structured_outputs", ()):
                target = config.get("default")
            else:
                target = _route(config, payload)
            if (preflight := config.get("paper_preflight")) and target and target != config.get("default"):
                try:
                    intake = state["outputs"].get("sol_intake", {})
                    section = intake.get("section_id")
                    if preflight != "partition" and section and payload.get("section_id") != section:
                        raise ValueError("The proposal must use the single section identified during intake")
                    if preflight == "direct_apply":
                        draft = intake["author_draft_verbatim"]
                        if (payload.get("operation_type") != "direct_apply" or payload.get("mode") != "section_merge"
                                or payload.get("final_text") != draft):
                            raise ValueError("Direct apply must preview the exact locked author text")
                    elif preflight == "local_rework":
                        request = state["paper_rework"]
                        original = state["outputs"][request["router"]]
                        candidate = state["outputs"].get(request["target"])
                        _check_paper_rework(original, payload, candidate, request, state["outputs"].get("astra_fact_check"))
                        payload = _with_paper_review_notes(payload, original, candidate)
                    elif preflight == "revision":
                        if payload.get("operation_type") != intake.get("mode"):
                            raise ValueError("The proposal must use the edit mode identified during intake")
                        if intake.get("mode") == "author_polish":
                            payload = _paper_author_polish_preview(
                                payload, intake, state["outputs"].get("astra_fact_check"),
                                state["outputs"].get("neon_author_polish"),
                            )
                    elif preflight == "partition" and payload.get("operation_type") != "partition":
                        raise ValueError("The partition route requires a partition proposal")
                    workdir = _resolve_existing_dir(_node_workdir(workflow, config, state))
                    receipt = _paper_preflight(workdir, payload, deadline=round_limits.deadline)
                    if "comparison_ids" in receipt:
                        rows = zip(payload["comparisons"], receipt["comparison_ids"], strict=True)
                        payload = {**payload, "comparisons": [{**row, "id": item} for row, item in rows]}
                    if preflight in ("revision", "local_rework"):
                        _check_no_journal_style_leak(state, payload, workdir)
                    if "paper_context" in state and preflight in ("revision", "local_rework"):
                        _recheck_paper_context(workflow, state)
                        payload = self._safe(_paper_context_preview(state, payload))
                except TimeoutError:
                    raise
                except (KeyError, OSError, RuntimeError, ValueError) as exc:
                    target = config.get("default")
                    payload = {"status": "preflight_failed", "review_notes": [str(exc)]}
            if verifier := config.get("requires_verifier"):
                receipt = state["outputs"].get(verifier)
                if not _verification_passed(receipt):
                    target = config.get("default")
                    payload = {"ok": False, "audit": payload, "verification": receipt}
            state["route_targets"][node_id] = target
            return payload, {"target": target}
        if kind == "final_output":
            if "legacy_v2" in workflow:
                return "\n\n".join(
                    value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
                    for value in upstream.values() if value is not None and value != ""
                ), {}
            if verifier := config.get("requires_verifier"):
                receipt = state["outputs"].get(verifier)
                verifier_node = next(candidate for candidate in workflow["nodes"] if candidate["id"] == verifier)
                commands = verifier_node["config"].get("verification_commands", ["unittest"])
                verdict = _verification_outcome(receipt, commands)
                return {
                    "status": verdict, "verification_passed": verdict == "passed", "demo_only": verdict == "demo_only",
                    "review": payload, "verification": receipt,
                }, {}
            return payload, {}
        round_limits.check_deadline(kind)
        task_control.check(force=True)
        if self.before_external_node is not None:
            self.before_external_node()
        _check_bound_workdir(workflow, state)
        capabilities = _capabilities(workflow, config)
        preset = config.get("capability_preset", workflow.get("capability_preset", "read_only"))
        write_approval = None
        if config.get("approval_handoff") == _APPROVAL_SCHEMA:
            write_approval = _validate_write_approval(workflow, node_id, config, state)
        demo = workflow == ZOTERO_V3_TEMPLATE["workflow"]
        if kind == "tool":
            name = config["tool_name"]
            data = payload if isinstance(payload, dict) else {"input": payload}
            data = {**config.get("payload", {}), **data}
            if write_approval:
                data["write_approval"] = write_approval
            metric_id = uuid4().hex
            started = time.monotonic()
            meta = {"started_at": datetime.now(UTC).isoformat(timespec="milliseconds")}
            self._emit_metric(workflow, node, {}, meta, metric_id=metric_id, latency_ms=0, status="running")
            try:
                round_limits.check_deadline(kind)
                result = self._invoke_tool(workflow, node, name, data, capabilities, state, demo=demo,
                                           deadline=round_limits.deadline)
                if config.get("write_result_validation") == "receipt_v1":
                    _validate_write_approval(workflow, node_id, config, state)
                    _require_write_receipt(result, write_approval)
            except Exception as exc:
                message = sanitize_error_text(self._safe(str(exc) or type(exc).__name__))
                self._emit_metric(
                    workflow, node, {}, meta, metric_id=metric_id,
                    latency_ms=round((time.monotonic() - started) * 1_000), status="failed", error_message=message,
                )
                raise RuntimeError(message) from None
            latency_ms = round((time.monotonic() - started) * 1_000)
            meta["finished_at"] = datetime.now(UTC).isoformat(timespec="milliseconds")
            self._emit_metric(
                workflow, node, {}, meta, metric_id=metric_id, latency_ms=latency_ms, status="completed",
            )
            return result, {
                "tool_name": name, "capability_preset": preset, "metric_id": metric_id,
                "latency_ms": latency_ms, **meta,
            }

        started = time.monotonic()
        started_at = datetime.now(UTC).isoformat(timespec="milliseconds")
        role, overrides = config.get("role"), state["model_overrides"]
        override = {**overrides.get(role, {}), **overrides.get(node_id, {})}
        run_effort = override.get("effort")
        node_effort = config.get("effort_override")
        options = {
            "project_id": state.get("project_id") or config.get("project_id", workflow.get("project_id")),
            "card_override": override.get("card_id", config.get("card_id")),
            "effort_override": run_effort or node_effort,
            "workbench_cards": self.extra_cards(),
        }
        if profile := config.get("profile", workflow.get("profile")):
            options["profile"] = profile
        if config.get("validate_resolved_card") and "card_id" not in config:
            options["include_role_card"] = True
        resolved = self.registry.resolve_role(role, **options)
        binding = self._safe({
            **{key: resolved[key] for key in ("role", "card_id", "model_id", "provider", "effort", "source")},
            "effort_source": (
                "run_override" if run_effort else "node_override" if node_effort else resolved.get("effort_source")
            ),
        })
        state["active_bindings"][node_id] = binding
        workdir = _node_workdir(workflow, config, state)
        approval_only = config.get("paper_approval_only", False)
        context = deepcopy({
            "user_input": None if approval_only else state["user_input"],
            "payload": None if approval_only else payload, "upstream": {} if approval_only else upstream,
            "human_feedback": {} if approval_only else state["decisions"],
            "capabilities": capabilities, "workdir": workdir,
            "history": state["history"] if not approval_only and config.get("include_history", True) else [],
        })
        if write_approval:
            context["write_approval"] = deepcopy(write_approval)
        continuation_feedback = state.get("continuation_feedback")
        if not approval_only and continuation_feedback is not None and state.get("continuation_feedback_node", node_id) == node_id:
            context["continuation_feedback"] = deepcopy(continuation_feedback)
        if reference_key and not approval_only:
            context[reference_key] = deepcopy(state[reference_key])
            context["reference_scope"] = REFERENCE_SCOPE
        paper_settings = workflow.get("prior_sections_context")
        style_settings = workflow.get(_JOURNAL_STYLE)
        card = resolved["card"]
        metric_id = uuid4().hex
        meta = {"usage": normalize_usage(None), "prompt_chars": 0, "output_chars": 0, "started_at": started_at}
        event_lock = Lock()
        event_context = copy_context()
        finished = False

        def emit_running(usage_update=None, *, recovery=None):
            with event_lock:
                if finished:
                    return
                if isinstance(usage_update, Mapping) and usage_update:
                    meta["usage"] = normalize_usage(usage_update)
                if recovery is not None:
                    recovery = self._safe(recovery, card)
                    state["trace"].append({
                        "node_id": node_id, "type": "model_recovery", "event": "recovery",
                        "metric_id": metric_id, "recovery": recovery,
                    })
                event_context.run(
                    self._emit_metric,
                    workflow, node, binding, meta, metric_id=metric_id, recovery=recovery,
                    latency_ms=round((time.monotonic() - started) * 1_000), status="running",
                )

        final_usage = None
        error_text = None
        launched = [False]

        def mark_launch():
            launched[0] = True
            if "continuation_feedback" in context:
                state.setdefault("continuation_feedback_node", node_id)

        try:
            style = state.get("journal_style_snapshot")
            if style_settings and style and node_id in style_settings["consumers"]:
                if style.get("global_rules") or style.get("section_rules"):
                    context[_JOURNAL_STYLE] = style
                else:
                    meta[_JOURNAL_STYLE] = {
                        "effective_max_chars": 0, "used_chars": 0, "matched_section_types": style.get("section_types", []),
                        "fallback": "unusable_profile", "omitted_rules": 0,
                    }
            if paper_settings and "paper_context" in state and node_id in paper_settings["consumers"]:
                _recheck_paper_context(workflow, state)
                context["prior_sections_context"] = _paper_consumer_context(state, node_id)
            if "prior_sections_context" in context or _JOURNAL_STYLE in context:
                intake = state["outputs"]["sol_intake"]
                if node_id == "neon_author_polish" and intake.get("author_draft_verbatim") is None:
                    path = f"parts/{intake['section_id']}.md"
                    text = _paper_bound_text(_paper_bound_root(state), path)
                    if text is None:
                        raise ValueError(f"Missing current author_polish draft: {path}")
                    context["author_polish_draft"] = {"source": "disk_current", "path": path, "text": self._safe(text)}
            if config.get("validate_resolved_card"):
                expected = config.get("card_id", resolved.get("role_card_id"))
                if not expected or resolved["card_id"] != expected:
                    raise ValueError(f"Resolved card does not match the configured role card: {expected!r}")
            if "allowed_providers" in config and card["provider"] not in config["allowed_providers"]:
                raise ValueError(f"Resolved provider {card['provider']!r} is outside allowed_providers")
            timeout_s = model_timeout_s(config, resolved.get("timeout_s"), workflow.get("schedule", {}))
            deadline = min(started + timeout_s, round_limits.deadline)
            if time.monotonic() >= deadline:
                raise TimeoutError("Model deadline exceeded before execution.")
            round_limits.check_calls()
            runner = self.model_runner or (_demo_model if demo else None)
            if runner:
                max_chars = workflow.get("schedule", {}).get("max_context_chars", DEFAULT_SCHEDULE["max_context_chars"])
                retry_note = None if approval_only else state.get("retry_notes", {}).get(node_id)
                fits = lambda prompt: len(prompt) <= max_chars
                prompt = self._render_model_prompt(
                    workflow, node, context, retry_note, max_chars, card["provider"], fits, meta,
                )
                if _JOURNAL_STYLE in context:
                    system = config.get("system_prompt", "")
                    rendered = _strict_json(prompt[len(system) + 2:] if system.strip() else prompt)
                    context.pop(_JOURNAL_STYLE)
                    if _JOURNAL_STYLE in rendered:
                        context[_JOURNAL_STYLE] = rendered[_JOURNAL_STYLE]
                if retry_note:
                    context["retry_note"] = retry_note
                if time.monotonic() >= deadline:
                    raise TimeoutError("Model deadline exceeded before execution.")
                task_control.check(force=True)
                round_limits.reserve_call()
                mark_launch()
                emit_running()
                result = runner(deepcopy(node), resolved, config.get("system_prompt", ""), context)
                out_text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
                meta["output_chars"] = len(out_text)
                if config.get("parse_wrapped_json") and isinstance(result, str):
                    parsed = _structured(result, parse_wrapped_json=True)
                    if isinstance(parsed, (dict, list)):
                        result = parsed
            else:
                result, final_usage = self._invoke_adapter(
                    workflow, node, resolved, context, meta, timeout_s=timeout_s, deadline=deadline,
                    on_start=emit_running, on_usage=emit_running,
                    on_recovery=lambda recovery: emit_running(recovery=recovery), state=state,
                    round_limits=round_limits, on_launch=mark_launch,
                )
            if config.get("write_result_validation") == "receipt_v1":
                _validate_write_approval(workflow, node_id, config, state)
                _require_write_receipt(result, write_approval)
                if approval_only:
                    verified = _paper_transaction("verify", [
                        "--approval-dir", str(Path(write_approval["path"]).parent),
                        "--op-id", write_approval["op_id"],
                    ], deadline=round_limits.deadline)
                    result = {key: value for key, value in verified.items() if key != "ok"}
                    result.update(status="written", verification=verified)
            safe_result = self._safe(result, card)
            if style_settings:
                safe_result = _strip_journal_style(safe_result)
            if isinstance(safe_result, dict) and paper_settings and not approval_only:
                if "paper_context" in state:
                    producer = node_id in paper_settings["producers"]
                    if producer and safe_result.get("prior_sections_delta"):
                        _recheck_paper_context(workflow, state)
                    safe_result = _capture_paper_context_delta(
                        state, node_id, safe_result, producer=producer, sent_context=context.get("prior_sections_context"),
                    )
                elif "prior_sections_context" in safe_result:
                    safe_result = {key: value for key, value in safe_result.items() if key != "prior_sections_context"}
        except Exception as exc:
            failed_usage = getattr(exc, "usage", None)
            if isinstance(failed_usage, Mapping) and failed_usage:
                final_usage = failed_usage
            error_text = sanitize_error_text(self._safe(str(exc) or type(exc).__name__, card))
        with event_lock:
            finished = True
            if isinstance(final_usage, Mapping) and final_usage:
                meta["usage"] = normalize_usage(final_usage)
            latency_ms = round((time.monotonic() - started) * 1_000)
            meta["finished_at"] = datetime.now(UTC).isoformat(timespec="milliseconds")
        failed = error_text is not None
        self._emit_metric(
            workflow, node, binding, meta, metric_id=metric_id, latency_ms=latency_ms,
            status="failed" if failed else "completed", error_message=error_text or "",
            model_launched=launched[0],
        )
        details = {
            "binding": binding,
            "capability_preset": preset,
            "metric_id": metric_id,
            "started_at": started_at,
            "finished_at": meta["finished_at"],
            "usage": meta["usage"],
            "latency_ms": latency_ms,
            "prompt_chars": meta["prompt_chars"],
            "output_chars": meta["output_chars"],
            **({"prompt_compacted": meta["prompt_compacted"]} if "prompt_compacted" in meta else {}),
            **({"reference_entries_omitted": meta["reference_entries_omitted"]} if "reference_entries_omitted" in meta else {}),
            **({"reference_entries_sent": meta["reference_entries_sent"]} if "reference_entries_sent" in meta else {}),
            **({_JOURNAL_STYLE: meta[_JOURNAL_STYLE]} if _JOURNAL_STYLE in meta else {}),
            "model_launched": launched[0],
        }
        if failed:
            raise _ModelInvocationError(error_text, details) from None
        if meta.get("invalid_structured_output"):
            state.setdefault("invalid_structured_outputs", []).append(node_id)
        if config.get("paper_intake"):
            safe_result = _paper_intake_draft(
                safe_result, state["user_input"], workdir, continuation_feedback=context.get("continuation_feedback"),
            )
            if (paper_settings and isinstance(safe_result, dict)
                    and safe_result.get("mode") in ("revise", "author_polish")):
                try:
                    section_id = _text(safe_result.get("section_id"), "Paper section_id")
                    if safe_result["section_id"] != section_id:
                        raise ValueError("Paper section_id must not have surrounding whitespace")
                    snapshot = _paper_context_snapshot(paper_settings, state["workdir"], section_id)
                except (OSError, RuntimeError, ValueError) as exc:
                    safe_result = {"mode": "missing_evidence", "missing_evidence": [str(exc)]}
                else:
                    state["paper_context"] = self._safe(snapshot, card)
            if (style_settings and isinstance(safe_result, dict)
                    and safe_result.get("mode") in ("revise", "author_polish")):
                if snapshot := _journal_style_snapshot(state, safe_result):
                    snapshot = self._safe(snapshot, card)
                    state["journal_style_snapshot"] = snapshot
                    if diagnostics := snapshot.get("diagnostics"):
                        state["trace"].append({
                            "node_id": node_id, "type": _JOURNAL_STYLE, "event": "diagnostics",
                            "diagnostics": diagnostics,
                        })
        return safe_result, details

    def _emit_metric(
        self, workflow, node, binding, meta, *, metric_id, latency_ms, status,
        error_message="", recovery=None, model_launched=True,
    ):
        if self.on_node_event is None:
            return
        usage = normalize_usage(meta.get("usage"))
        event = self._safe({
            "id": metric_id,
            "created_at": meta["started_at"],
            "finished_at": meta.get("finished_at"),
            "flow_name": workflow.get("name") or "",
            "node_id": node["id"],
            "node_label": node.get("label") or node["id"],
            "node_type": node["type"],
            "role": binding.get("role") or "",
            "card_id": binding.get("card_id") or "",
            "model_id": binding.get("model_id") or "",
            "provider": binding.get("provider") or "",
            "effort": binding.get("effort") or "",
            "status": status,
            **usage,
            "prompt_chars": meta.get("prompt_chars", 0),
            "output_chars": meta.get("output_chars", 0),
            "latency_ms": latency_ms,
            "error_message": error_message,
            **({"recovery": recovery} if recovery is not None else {}),
            **({"model_launched": False} if not model_launched else {}),
        })
        try:
            self.on_node_event(event)
        except Exception:
            pass

    def _invoke_tool(self, workflow, node, name, data, capabilities, state, *, demo, deadline):
        if demo:
            runner = self.tool_runner or _demo_tool
            return runner(deepcopy(node), name, deepcopy(data), capabilities)

        approved_gates = [gate for gate, details in state["decisions"].items() if details["decision"] == "approve"]
        approved_run_id = state.get("approved_run_id")
        if name == "zotero_apply":
            preview = data.get("preview")
            if "run_id" not in data and isinstance(preview, dict) and "run_id" in preview:
                data["run_id"] = preview["run_id"]
            data.setdefault("run_id", approved_run_id)
            validate_zotero_apply(data["run_id"], approved_gates=approved_gates, approved_run_id=approved_run_id)
            data.pop("approved_gates", None)
            data.pop("approved_run_id", None)
        if self.tool_runner is not None:
            if name == "zotero_apply":
                if not capabilities["tool_policy"]["workspace_write"]:
                    raise ValueError("zotero_apply requires workspace_edit capability")
                data.update(approved_gates=approved_gates, approved_run_id=approved_run_id)
            if name == PAPER_STYLE_WRITE:
                data["approved_gates"] = approved_gates
            runner_node = deepcopy(node)
            if workflow.get("require_explicit_workdir"):
                runner_node["config"]["workdir"] = state["workdir"]
            return self.tool_runner(runner_node, name, deepcopy(data), capabilities)
        if self.tool_plugins is None:
            return _unregistered_tool(node, name, data, capabilities)
        options = {}
        if isinstance(self.tool_plugins, ToolPluginRegistry):
            options["deadline"] = deadline
            if "verification_commands" in node["config"]:
                options["verification_commands"] = node["config"]["verification_commands"]
        task_control.check(force=True)
        return self.tool_plugins.run(
            name, deepcopy(data), approved_gates=approved_gates, approved_run_id=approved_run_id,
            workdir=_node_workdir(workflow, node["config"], state), capabilities=capabilities, **options,
        )

    @staticmethod
    def _trim_text(text, max_chars):
        marker = "\n...[omitted]...\n"
        if len(_prompt_json(marker)) > max_chars:
            marker = ""
        best = marker
        low, high = 1, min(len(text) - 1, max_chars - 2)
        while low <= high:
            kept = (low + high) // 2
            head = (kept * 3 + 3) // 4 if marker else kept
            tail = text[len(text) - (kept - head):]
            candidate = text[:head] + marker + tail
            if len(_prompt_json(candidate)) <= max_chars:
                best = candidate
                low = kept + 1
            else:
                high = kept - 1
        return best

    @classmethod
    def _compact_payload(cls, payload, max_chars):
        if len(_prompt_json(payload)) <= max_chars:
            return payload
        if isinstance(payload, str):
            return cls._trim_text(payload, max_chars)
        if not isinstance(payload, (dict, list)):
            return None

        is_array = isinstance(payload, list)
        entries = enumerate(payload) if is_array else payload.items()
        compact = {}
        remaining = max_chars - 2  # Brackets or braces.
        for index, (key, value) in enumerate(entries):
            if remaining < 4:
                break
            overhead = bool(compact) + (0 if is_array else len(_prompt_json(key)) + 1)
            if remaining - overhead < 4:
                continue
            # Split space among siblings and leave room for useful text when there are many entries.
            value_budget = min(remaining - overhead, max(64, remaining // (len(payload) - index) - overhead))
            value = cls._compact_payload(value, value_budget)
            compact[key] = value
            remaining -= overhead + len(_prompt_json(value))
        return list(compact.values()) if is_array else compact

    @staticmethod
    def _compact_feedback(decisions):
        compact = {}
        for gate_id, details in (decisions or {}).items():
            if not isinstance(details, dict):
                continue
            entry = {"decision": details.get("decision")}
            note = details.get("user_input")
            if isinstance(note, str):
                note = note.strip()
            if note is not None and note != "":
                entry["user_input"] = note
            compact[gate_id] = entry
        return compact

    @classmethod
    def _model_prompt(cls, config, context, retry_note, max_chars, fits, meta=None, strict=False, *,
                      paper_settings=None, style_settings=None, node_id=None, measure=len):
        system = config.get("system_prompt", "")
        prefix = f"{system}\n\n" if system.strip() else ""
        payload = context["payload"]
        required = {"input": cls._compact_payload(payload, 2)}
        if context["human_feedback"]:
            required["human_feedback"] = cls._compact_feedback(context["human_feedback"])
        for key in ("continuation_feedback", "write_approval", "author_polish_draft"):
            if key in context:
                required[key] = context[key]
        if retry_note:
            required["retry_note"] = retry_note
        history = None
        if context["history"]:
            count = config.get("history_turns", 2)
            history = context["history"][-count:] if count else []
        reference_key = next((key for key in ("thread_context", "continuation_context") if context.get(key)), None)
        reference = context[reference_key] if reference_key else []

        def render(data):
            return prefix + _prompt_json(data)

        def add_reference(data, prompt):
            for count in range(len(reference), 0, -1):
                candidate = render({**data, "reference_scope": REFERENCE_SCOPE, reference_key: reference[:count]})
                if fits(candidate):
                    if meta is not None and count < len(reference):
                        meta["reference_entries_omitted"] = len(reference) - count
                    return candidate
            if meta is not None and reference:
                meta["reference_entries_omitted"] = len(reference)
            return prompt

        model_input = {**required, "input": payload}
        if history is not None:
            model_input["history"] = history
        prompt = render(model_input)
        if paper_settings is not None or _JOURNAL_STYLE in context:
            def require_fit(candidate):
                if not fits(candidate):
                    size = measure(candidate)
                    if meta is not None:
                        meta["prompt_chars"] = size
                    reason = " (provider transport limit)" if size <= max_chars else ""
                    raise ValueError(f"{node_id}: required prompt uses {size} characters; limit {max_chars}{reason}")

            require_fit(prompt)
            _fit_manuscript_contexts(model_input, context, paper_settings, style_settings, render, fits,
                                     max_chars, measure, meta, node_id)
            prompt = render(model_input)
            require_fit(prompt)
            return add_reference(model_input, prompt)
        if fits(prompt):
            return add_reference(model_input, prompt)
        if meta is not None:
            meta["prompt_compacted"] = True
            meta["prompt_chars"] = len(prompt)
        if strict:
            raise ValueError(f"Required inputs exceed the workflow prompt budget ({max_chars} characters or provider limit)")

        best = render(required)
        if not fits(best):
            raise ValueError(
                f"V3 required instructions and JSON input cannot fit the prompt budget "
                f"({max_chars} characters, subject to the provider's limit)"
            )

        minimum_input_chars = len(_prompt_json(required["input"]))
        history_overhead = len(',"history":')

        def compacted(budget):
            history_budget = budget // 4 - history_overhead
            input_budget = budget
            if history and history_budget >= 4:
                input_budget -= history_budget + history_overhead
            value = cls._compact_payload(payload, input_budget)
            data = {**required, "input": value}
            history_budget = budget - len(_prompt_json(value)) - history_overhead
            if history is not None and history_budget >= 2:
                # Keep the newest turns first when the budget cannot hold every selected turn.
                data["history"] = cls._compact_payload(history[::-1], history_budget)[::-1]
            return data

        available = max_chars - len(best) + minimum_input_chars
        data = compacted(available)
        prompt = render(data)
        if fits(prompt):
            return add_reference(data, prompt)

        # Legacy argv-only AGY preparation can need a smaller escaped JSON budget.
        best_data = required
        low, high = minimum_input_chars, available - 1
        while low <= high:
            mid = (low + high) // 2
            data = compacted(mid)
            prompt = render(data)
            if fits(prompt):
                best = prompt
                best_data = data
                low = mid + 1
            else:
                high = mid - 1
        return add_reference(best_data, best)

    def _render_model_prompt(self, workflow, node, context, retry_note, max_chars, provider, fits, meta, *, measure=len):
        strict = workflow.get("schedule", {}).get("fail_on_compaction", False)
        if strict:
            meta["prompt_compacted"] = False
        if "legacy_v2" not in workflow:
            options = {}
            if "prior_sections_context" in workflow:
                options["paper_settings"] = workflow["prior_sections_context"]
            if _JOURNAL_STYLE in context:
                options["style_settings"] = workflow[_JOURNAL_STYLE]
            if options:
                options.update(node_id=node["id"], measure=measure)
            prompt = self._model_prompt(
                node["config"], context, retry_note, max_chars, fits, meta, strict, **options,
            )
        else:
            try:
                rendered = build_node_prompt(
                    node, workflow, context["upstream"], context["history"], max_context_chars=max_chars,
                    provider=provider, thread_context=context.get("thread_context"),
                    continuation_context=context.get("continuation_context"),
                    human_feedback=self._compact_feedback(context["human_feedback"]),
                    continuation_feedback=context.get("continuation_feedback"),
                    write_approval=context.get("write_approval"),
                    retry_note=retry_note, fits=fits, strict_compaction=strict,
                )
            except ValueError as exc:
                if strict:
                    meta["prompt_compacted"] = True
                    meta["prompt_chars"] = getattr(exc, "prompt_chars", 0)
                raise
            prompt = rendered["prompt"]
            if rendered["truncated"] and not strict:
                meta["prompt_compacted"] = True
        for key in ("thread_context", "continuation_context"):
            if context.get(key):
                entries = context[key]
                if "legacy_v2" in workflow:
                    sent = rendered.get("reference_entries_sent", 0)
                    if sent < len(entries):
                        meta["reference_entries_omitted"] = len(entries) - sent
                else:
                    sent = len(entries) - meta.get("reference_entries_omitted", 0)
                meta["reference_entries_sent"] = sent
                # Custom runners receive the same optional references that fit
                # in the rendered prompt, including a completely omitted packet.
                if not sent:
                    context.pop(key)
                    context.pop("reference_scope", None)
                else:
                    context[key] = entries[:sent]
        meta["prompt_chars"] = len(prompt)
        return prompt

    def _invoke_adapter(
        self, workflow, node, resolved, context, meta, *, timeout_s, deadline,
        on_start, on_usage, on_recovery, state, round_limits, on_launch=None,
    ):
        card = resolved["card"]
        config = node["config"]
        provider = card["provider"]
        capabilities = context["capabilities"]
        sandbox_mode = capabilities["codex_cli"]["sandbox_mode"]
        if provider in ("agy_cli", "codex_cli"):
            # Copy only execution identity from the registry. The workflow controls CLI permissions.
            card = {
                key: card[key]
                for key in ("id", "name", "provider", "model_id", "executable", "base_url")
                if key in card
            }
            card.update(capabilities[provider])
        if provider == "agy_cli":
            sandbox_mode = "read-only" if card["agy_mode"] == "plan" else "workspace-write"
        max_chars = workflow.get("schedule", {}).get("max_context_chars", DEFAULT_SCHEDULE["max_context_chars"])
        conv_key = None
        resume_conv_id = None
        if (
            provider == "agy_cli"
            and card.get("agy_mode") == "plan"
            and config.get("reuse_agy_session", True)
        ):
            conv_key = f"{resolved.get('card_id') or ''}:{card.get('model_id') or ''}:{context.get('workdir') or ''}"
            resume_conv_id = (state.get("agy_conversations") or {}).get(conv_key)
        strict = workflow.get("schedule", {}).get("fail_on_compaction", False)

        def fits(prompt):
            return len(prompt) <= max_chars and (
                provider != "agy_cli" or agy_prompt_fits(
                    card, prompt, effort=resolved["effort"], timeout_s=timeout_s,
                    resume_conversation_id=resume_conv_id, max_chars=max_chars, argv_only=not strict,
                )
            )

        def measure(prompt):
            if provider != "agy_cli":
                return len(prompt)
            note = _agy_prompt_note(card)
            prefix = "[input]\n" if (card.get("agy_mode") == "plan" and not card.get("enable_plugins_and_skills")
                                      and prompt.lstrip().startswith("/")) else ""
            return len(prompt) + len(prefix) + (len(note + AGY_TEXT_ONLY_RETRY_NOTE) if note else 0)

        retry_note = None if config.get("paper_approval_only") else state.get("retry_notes", {}).get(node["id"])
        prompt = self._render_model_prompt(workflow, node, context, retry_note, max_chars, provider, fits, meta,
                                           measure=measure)
        invoke = self.adapter_registry.invoke
        try:
            parameters = signature(invoke).parameters
        except (TypeError, ValueError):
            parameters = {}
        accepts_keywords = any(item.kind == Parameter.VAR_KEYWORD for item in parameters.values())
        retries = config.get("max_retries_override")
        if retries is None:
            retries = workflow.get("schedule", {}).get("default_max_retries")
        max_attempts = retries + 1 if retries is not None else None
        if round_limits.calls_remaining is not None:
            if max_attempts is None:
                max_attempts = round_limits.calls_remaining
            else:
                max_attempts = min(max_attempts, round_limits.calls_remaining)
        recovery_settings = {"deadline": deadline, "on_recovery": on_recovery}
        if provider == "agy_cli" and workflow.get("schedule", {}).get("fail_on_compaction"):
            recovery_settings["truncate_prompt"] = False
        if max_attempts is not None:
            recovery_settings["max_attempts"] = max_attempts
        reserve_in_adapter = "before_attempt" in parameters
        started_once = [False]

        def reserve_and_mark():
            if time.monotonic() >= deadline:
                raise TimeoutError("Model deadline exceeded before execution.")
            round_limits.reserve_call()
            if on_launch is not None:
                on_launch()
            if not started_once[0]:
                started_once[0] = True
                on_start()

        if reserve_in_adapter:
            recovery_settings["before_attempt"] = reserve_and_mark
        recovery_options = {
            key: value for key, value in recovery_settings.items()
            if accepts_keywords or key in parameters
        }
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Model deadline exceeded before execution.")
        if not reserve_in_adapter:
            reserve_and_mark()
        result = invoke(
            card, prompt, effort=resolved["effort"],
            timeout_s=min(timeout_s, remaining),
            sandbox_mode=sandbox_mode,
            workdir=context["workdir"], node_id=node["id"],
            on_usage=on_usage, resume_conversation_id=resume_conv_id,
            **recovery_options,
        )
        if conv_key and isinstance(result, dict) and isinstance(result.get("session_id"), str) and result["session_id"].strip():
            state.setdefault("agy_conversations", {})[conv_key] = result["session_id"].strip()
        usage = result.get("usage") if isinstance(result, dict) else None
        if isinstance(result, dict) and "output_text" in result:
            output_text = result["output_text"]
            meta["output_chars"] = len(output_text or "")
            if config.get("parse_wrapped_json"):
                parsed = _structured(output_text, parse_wrapped_json=True)
            elif "legacy_v2" in workflow or not isinstance(output_text, str):
                parsed = output_text
            else:
                try:
                    parsed = _strict_json(output_text)
                except (ValueError, RecursionError):
                    try:
                        parsed = json.loads(output_text)
                    except (ValueError, RecursionError):
                        parsed = output_text
                    if isinstance(parsed, (dict, list)):
                        # Keep legacy values available to downstream consumers, but routing must
                        # distinguish them from strictly parsed values after duplicate keys collapse.
                        meta["invalid_structured_output"] = True
                        try:
                            _prompt_json(parsed)
                        except (ValueError, RecursionError):
                            parsed = output_text
            return (parsed if isinstance(parsed, (dict, list)) else output_text), usage
        raw_out = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        meta["output_chars"] = len(raw_out)
        return result, usage
