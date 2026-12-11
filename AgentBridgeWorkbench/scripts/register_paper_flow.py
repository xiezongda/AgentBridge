"""Register the standalone paper revision workflow in a Workbench database."""

from contextlib import closing
from copy import deepcopy
from inspect import signature
import json
import os
from pathlib import Path
import sqlite3
import sys


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from workbench.adapters import build_agy_command
from workbench.registry_sync import SafeArgumentParser
from workbench.storage import ConflictError, WorkbenchStore
from workbench.workflow_v3 import WorkflowV3Executor, validate_workflow_v3


FLOW_ID = "paper_iterative_revision_flow"
TEMPLATE_PATH = ROOT / "templates" / f"{FLOW_ID}.json"
TRANSACTION_PATH = ROOT / "scripts" / "paper_revision_tx.py"
TRANSACTION_PLACEHOLDER = "@PAPER_REVISION_TX@"


def _require_supported_setting(workflow, scope, field, invalid_value):
    probe = deepcopy(workflow)
    if scope is None:
        config = probe
    elif scope == "schedule":
        config = probe["schedule"]
    else:
        config = next(node["config"] for node in probe["nodes"] if node["id"] == scope)
    config[field] = invalid_value
    try:
        validate_workflow_v3(probe)
    except ValueError:
        return
    raise ValueError(f"This Workbench engine does not validate {field}. Update it before registering the flow.")


def load_template():
    """Validate the packaged workflow and check the required engine capabilities."""
    template = json.loads(TEMPLATE_PATH.read_text(encoding="utf-8"))
    if template.get("id") != FLOW_ID or template.get("format_version") != 3:
        raise ValueError("Invalid paper revision template identity")
    workflow = validate_workflow_v3(template["workflow"])
    for scope, field, invalid in (
        ("schedule", "omit_skipped_inputs", "invalid"),
        ("schedule", "fail_on_compaction", "invalid"),
        (None, "prior_sections_context", "invalid"),
        (None, "journal_style_context", "invalid"),
        ("sol_intake", "include_thread_context", "invalid"),
        ("sol_intake", "parse_wrapped_json", "invalid"),
        ("sol_intake", "validate_resolved_card", "invalid"),
        ("sol_intake", "allowed_providers", ["invalid"]),
        ("sol_intake", "paper_intake", "invalid"),
        ("route_handoff", "paper_preflight", "invalid"),
        ("gate_author_decision", "require_checkpoint_id", "invalid"),
        ("gate_author_decision", "paper_local_rework", "invalid"),
        ("sol_apply_write", "approval_handoff", "invalid"),
        ("sol_apply_write", "paper_approval_only", "invalid"),
        ("sol_apply_write", "write_result_validation", "invalid"),
    ):
        _require_supported_setting(workflow, scope, field, invalid)
    for method, parameter in (
        (WorkflowV3Executor.run, "continuation_feedback"),
        (WorkflowV3Executor.resume, "approval_dir"),
        (build_agy_command, "truncate_prompt"),
    ):
        if parameter not in signature(method).parameters:
            raise ValueError(
                f"This Workbench engine is missing {method.__qualname__} support for {parameter}. "
                "Update it before registering the flow."
            )
    if not TRANSACTION_PATH.is_file():
        raise ValueError("The paper revision transaction script is missing")
    writer = next(node["config"] for node in workflow["nodes"] if node["id"] == "sol_apply_write")
    prompt = writer["system_prompt"]
    if prompt.count(TRANSACTION_PLACEHOLDER) != 1:
        raise ValueError("Invalid paper revision transaction script placeholder")
    writer["system_prompt"] = prompt.replace(TRANSACTION_PLACEHOLDER, str(TRANSACTION_PATH))
    return {**template, "workflow": workflow}


def _changed_fields(existing, template, path=""):
    if json.dumps(existing, sort_keys=True) == json.dumps(template, sort_keys=True):
        return []
    if isinstance(existing, dict) and isinstance(template, dict):
        paths = []
        for key in sorted(existing.keys() | template.keys()):
            child = f"{path}.{key}" if path else key
            if key in existing and key in template:
                paths.extend(_changed_fields(existing[key], template[key], child))
            else:
                paths.append(child)
        return paths
    if path in ("workflow.nodes", "workflow.edges") and isinstance(existing, list) and isinstance(template, list):
        if all(isinstance(item, dict) and isinstance(item.get("id"), str) for item in existing + template):
            current_items = {item["id"]: item for item in existing}
            expected_items = {item["id"]: item for item in template}
            paths = []
            for item_id in sorted(current_items.keys() | expected_items.keys()):
                child = f"{path}[{item_id}]"
                paths.extend(_changed_fields(current_items.get(item_id), expected_items.get(item_id), child))
            if list(current_items) != list(expected_items) and current_items.keys() == expected_items.keys():
                paths.append(f"{path} (order)")
            return paths or [path]
    return [path]


def register(db_path, *, update=False):
    """Register the packaged template, optionally updating its stored fields."""
    template = load_template()
    result = {"template_id": FLOW_ID}
    with closing(WorkbenchStore(db_path)) as store:
        existing = store.get_template(FLOW_ID)
        if existing is None:
            try:
                store.create_template(template)
            except ConflictError:
                existing = store.get_template(FLOW_ID)
                if existing is None:
                    raise
            else:
                return {**result, "status": "registered"}
        expected = {**existing, **template} if update else template
        changed = _changed_fields(existing, expected)
        if not changed:
            return {**result, "status": "unchanged"}
        if update:
            existing_groups = store.flow_group_map().get(FLOW_ID, [])
            store.update_template(FLOW_ID, template, group_ids=existing_groups)
        return {
            **result,
            "status": "updated" if update else "preserved_modified",
            "changed_fields": changed,
        }


def main(argv=None):
    parser = SafeArgumentParser(description=__doc__)
    parser.add_argument(
        "--db", type=Path,
        default=os.environ.get("AGENTBRIDGE_WORKBENCH_DB") or ROOT / "workbench.sqlite3",
        help="SQLite path (defaults to AGENTBRIDGE_WORKBENCH_DB or the project database)",
    )
    parser.add_argument(
        "--update", action="store_true",
        help="Apply the packaged template to an existing record while preserving its flow groups",
    )
    args = parser.parse_args(argv)
    try:
        result = register(args.db, update=args.update)
    except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
        print(f"Paper revision flow registration failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
