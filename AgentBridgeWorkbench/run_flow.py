"""Run an AgentBridge Workbench template or exported JSON workflow bundle from the CLI.

Enables Antigravity, Codex, scripts, and terminal users to execute visual DAG workflows
built in AgentBridge Workbench directly from the command line.
"""

from __future__ import annotations

import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
import sys

PROJECT_DIR = Path(__file__).resolve().parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from workbench.adapters import AdapterRegistry
from workbench.delegation import compact_result
from workbench.executor import WorkflowExecutor
from workbench.registry_sync import SafeArgumentParser, SharedRegistryBridge, mcp_config_snippet
from workbench import task_control
from workbench.session_runtime import SessionExecutionError, SessionRuntime, graceful_worker_signals
from workbench.storage import WorkbenchStore
from workbench.worker import WorkerInterrupted


def _default_db_path() -> Path:
    env_db = os.environ.get("AGENTBRIDGE_WORKBENCH_DB", "").strip()
    return Path(env_db) if env_db else PROJECT_DIR / "workbench.sqlite3"


def _parse_mappings(items: list[str] | None) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for item in items or []:
        if "=" not in item:
            raise ValueError(f"Invalid --map entry {item!r}; expected OLD_CARD_ID=LOCAL_CARD_ID")
        source, target = item.split("=", 1)
        source, target = source.strip(), target.strip()
        if not source or not target:
            raise ValueError(f"Invalid --map entry {item!r}; both sides must be non-empty")
        mapping[source] = target
    return mapping


def _parse_model_overrides(items: list[str]) -> dict:
    overrides = {}
    for item in items:
        slot, separator, selection = item.partition("=")
        card_id, effort_separator, effort = selection.partition(":")
        slot, card_id, effort = slot.strip(), card_id.strip(), effort.strip()
        if not separator or not slot or not card_id or (effort_separator and not effort):
            raise ValueError("Invalid --model-override entry; expected NODE_OR_ROLE=CARD[:EFFORT]")
        overrides[slot] = {"card_id": card_id, **({"effort": effort} if effort else {})}
    return overrides


def _read_prompt(args: argparse.Namespace) -> str:
    if args.prompt is not None and args.prompt_file is not None:
        raise ValueError("Specify only one of --prompt or --prompt-file")
    if args.prompt_file is not None:
        text = Path(args.prompt_file).read_text(encoding="utf-8-sig")
    elif args.prompt == "-":
        text = sys.stdin.read()
    elif args.prompt is not None:
        text = args.prompt
    else:
        raise ValueError("Missing prompt: pass --prompt <text>, --prompt -, or --prompt-file <path>")
    if not text.strip():
        raise ValueError("Prompt must be non-empty")
    return text


def _resolve_workflow(
    store: WorkbenchStore,
    *,
    template_ref: str | None,
    bundle_path: Path | None,
    card_mapping: dict[str, str],
    workdir: str | None,
) -> tuple[dict, str, str | None]:
    if bool(template_ref) == bool(bundle_path):
        raise ValueError("Specify exactly one of --template or --bundle")

    if bundle_path is not None:
        raw = json.loads(Path(bundle_path).read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict) and "workflow" in raw:
            bundle = {"format_version": 2, **raw}
        else:
            bundle = {"format_version": 2, "name": Path(bundle_path).stem, "workflow": raw}
        imported = store.import_workflow({
            "bundle": bundle,
            "card_mapping": card_mapping,
            "save_as_template": False,
        })
        unmapped = imported.get("unmapped_nodes") or []
        if unmapped:
            available = ", ".join(card["id"] for card in store.list_model_cards())
            details = ", ".join(f"{item['node_id']}->{item['model_card_id']}" for item in unmapped)
            raise ValueError(
                f"Unmapped model cards in bundle ({details}). "
                f"Pass --map OLD_ID=LOCAL_ID. Available local cards: {available}"
            )
        workflow = imported["workflow"]
        label = bundle.get("name") or Path(bundle_path).stem
        flow_id = None
    else:
        templates = store.list_templates(include_v3=False)
        match = next(
            (tpl for tpl in templates if tpl["id"] == template_ref or tpl["name"] == template_ref),
            None,
        )
        if match is None:
            available = ", ".join(f"{tpl['id']} ({tpl['name']})" for tpl in templates)
            raise ValueError(f"Template not found: {template_ref!r}. Available: {available}")
        workflow = deepcopy(match["workflow"])
        if card_mapping:
            for node in workflow.get("nodes", []):
                if node.get("type") == "model":
                    cfg = node.setdefault("config", {})
                    old_id = cfg.get("model_card_id")
                    if old_id in card_mapping:
                        cfg["model_card_id"] = card_mapping[old_id]
        label = match["name"]
        flow_id = match["id"]

    if workdir:
        workspace = dict(workflow.get("workspace") or {})
        workspace["workdir"] = str(Path(workdir).resolve())
        workflow["workspace"] = workspace
    return workflow, label, flow_id


def run_cli(argv: list[str] | None = None, *, adapter_registry: AdapterRegistry | None = None) -> int:
    parser = SafeArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=_default_db_path(), help="SQLite database path")
    parser.add_argument("--list-templates", action="store_true", help="List available local workflow templates")
    parser.add_argument("--list-models", action="store_true", help="List available local model cards")
    parser.add_argument("--list-threads", action="store_true", help="List shared Workbench threads and their IDs")
    parser.add_argument("--template", help="Saved template ID or name to execute")
    parser.add_argument("--bundle", type=Path, help="Path to an exported v2 workflow JSON bundle")
    parser.add_argument(
        "--map", dest="mappings", action="append", default=[],
        help="Remap a bundle/template model card ID to a local card (format: OLD_ID=LOCAL_ID, repeatable)",
    )
    parser.add_argument("--workdir", help="Optional project working directory override for this run")
    parser.add_argument("--prompt", help="Prompt text to send into the workflow (use '-' to read stdin)")
    parser.add_argument("--prompt-file", type=Path, help="Read prompt text from a UTF-8 file")
    parser.add_argument("--conversation-id", help="Run inside an existing conversation ID instead of a temporary run")
    parser.add_argument("--save-title", help="Persist the run as a new conversation with this title")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Print complete JSON turn result & trace")
    parser.add_argument("--registry", type=Path, help="Shared model registry JSON file")
    parser.add_argument("--v3-start", metavar="FLOW_ID", help="Start a persistent workflow session")
    parser.add_argument("--v3-resume", metavar="SESSION_ID", help="Resume a paused workflow session")
    parser.add_argument("--v3-retry", metavar="SESSION_ID", help="Retry a failed workflow session from its failed node")
    parser.add_argument("--v3-continue", metavar="SESSION_ID", help="Send a new turn to a finished workflow session")
    parser.add_argument("--v3-cleanup", action="store_true", help="Close workflow sessions with exited or stale workers")
    parser.add_argument("--v3-cancel", metavar="SESSION_ID", help="Cancel a paused session or one without a live worker")
    parser.add_argument("--reuse-from", metavar="SESSION_ID:REVISION",
                        help="Link a completed task when switching V3 flows. Keep its project and directory.")
    parser.add_argument("--project-id", help="Existing project for --v3-start")
    parser.add_argument("--compact-result", action="store_true",
                        help="Keep completed output but omit repeated history, workflow and trace for persistent sessions")
    parser.add_argument("--thread", metavar="THREAD_ID", help="Attach a new run to an existing shared Workbench thread")
    parser.add_argument("--harness", help="Source label for a new turn, such as Codex or Antigravity")
    parser.add_argument("--decision", choices=("approve", "reject", "revise"), default="approve")
    parser.add_argument("--checkpoint-id", help="Checkpoint ID for the decision")
    parser.add_argument("--model-override", action="append", default=[],
                        metavar="NODE_OR_ROLE=CARD[:EFFORT]", help="Override a session model binding (repeatable)")
    parser.add_argument("--mcp-config", action="store_true", help="Print portable global MCP server registration JSON")
    args = parser.parse_args(argv)
    session_actions = (args.v3_start, args.v3_resume, args.v3_retry, args.v3_continue)
    info_actions = (args.mcp_config, args.list_threads, args.list_templates, args.list_models,
                    args.v3_cleanup, args.v3_cancel)
    has_execution_args = any((
        any(session_actions), args.thread is not None, bool(args.template), bool(args.bundle),
        bool(args.conversation_id), bool(args.save_title), args.prompt is not None,
        args.prompt_file is not None, args.harness is not None, bool(args.model_override),
        bool(args.checkpoint_id), args.decision != "approve", bool(args.mappings),
        args.workdir is not None, args.reuse_from is not None, args.project_id is not None, args.compact_result,
    ))

    if sum(bool(flag) for flag in info_actions) > 1 or (any(info_actions) and has_execution_args):
        print(
            "Error: Listing, configuration, and session cleanup flags "
            "cannot be combined with each other or with execution options",
            file=sys.stderr,
        )
        return 2

    if args.mcp_config:
        print(json.dumps(mcp_config_snippet(), ensure_ascii=False, indent=2))
        return 0

    registry = SharedRegistryBridge(args.registry)
    store = None
    runtime = None

    def redact(value, captured_cards=()):
        local_cards = store.list_model_cards() if store is not None else ()
        return registry.redact_secrets(value, extra_cards=(*local_cards, *captured_cards))

    def print_json(value):
        print(json.dumps(redact(value), ensure_ascii=False, indent=2, allow_nan=False))

    try:
        store = WorkbenchStore(args.db, registry=registry)
        if args.v3_cleanup or args.v3_cancel:
            runtime = SessionRuntime(store, registry, recover_on_startup=False)
            if args.v3_cancel:
                print_json(runtime.cancel_session(args.v3_cancel))
            else:
                print_json({"interrupted_sessions": runtime.cleanup_stale_sessions()})
            return 0
        if not args.v3_start and (args.reuse_from is not None or args.project_id is not None):
            raise ValueError("--reuse-from and --project-id require --v3-start")
        if any(session_actions) or args.thread is not None:
            if sum(bool(action) for action in session_actions) > 1:
                raise ValueError("Specify only one of --v3-start, --v3-resume, --v3-retry, or --v3-continue")
            if args.conversation_id or args.save_title:
                raise ValueError("Persistent sessions use --thread for shared history")
            if any(session_actions) and (args.template or args.bundle or args.mappings):
                raise ValueError("V3 sessions take a flow ID and --model-override")
            if args.thread is not None and (args.v3_resume or args.v3_retry or args.v3_continue):
                raise ValueError("--thread attaches a new session. An existing session keeps its thread.")
            if args.harness is not None and (args.v3_resume or args.v3_retry):
                raise ValueError("--harness labels a new turn")
            if args.workdir is not None and (args.v3_resume or args.v3_retry or args.v3_continue):
                raise ValueError("An existing session uses its bound workdir")
            runtime = SessionRuntime(store, registry, adapter_registry=adapter_registry)
            overrides = _parse_model_overrides(args.model_override)
            harness = args.harness if args.harness is not None else "CLI"
            if args.v3_start:
                prior = None
                if args.reuse_from is not None:
                    sid, sep, revision = args.reuse_from.rpartition(":")
                    if not sep or not sid or not revision.isdecimal() or args.thread is not None:
                        raise ValueError("Use --reuse-from SESSION_ID:REVISION without --thread.")
                    prior = {"session_id": sid, "revision": int(revision)}
                result = runtime.start_session(
                    args.v3_start, _read_prompt(args), model_overrides=overrides, workdir=args.workdir,
                    thread_id=args.thread, harness=harness if args.thread is not None or prior else args.harness,
                    reuse_from=prior, project_id=args.project_id,
                )
            elif args.v3_continue:
                result = runtime.continue_session(
                    args.v3_continue, user_input=_read_prompt(args), model_overrides=overrides, harness=harness,
                )
            elif args.v3_retry:
                user_input = "" if args.prompt is None and args.prompt_file is None else _read_prompt(args)
                result = runtime.retry_session(
                    args.v3_retry, model_overrides=overrides, user_input=user_input,
                )
            elif args.v3_resume:
                user_input = "" if args.prompt is None and args.prompt_file is None else _read_prompt(args)
                result = runtime.resume_session(
                    args.v3_resume, decision=args.decision, checkpoint_id=args.checkpoint_id,
                    user_input=user_input, model_overrides=overrides,
                )
            else:
                user_input = _read_prompt(args)
                workflow, flow_name, flow_id = _resolve_workflow(
                    store, template_ref=args.template, bundle_path=args.bundle,
                    card_mapping=_parse_mappings(args.mappings), workdir=None,
                )
                result = runtime.start_session(
                    {"id": flow_id, "name": flow_name, "workflow": workflow}, user_input, model_overrides=overrides,
                    workdir=args.workdir, thread_id=args.thread, harness=harness,
                )
            print_json(compact_result(result) if args.compact_result else result)
            return 1 if result["status"] in {"failed", "cancelled", "interrupted"} else 0
        if args.compact_result or args.harness is not None:
            raise ValueError("--compact-result and --harness require a persistent session")
        if args.model_override or args.checkpoint_id or args.decision != "approve":
            raise ValueError("Model overrides and checkpoint decisions require a V3 session")
        if args.list_threads:
            print_json(store.list_threads())
            return 0
        if args.list_templates:
            items = [
                {"id": t["id"], "name": t["name"], "description": t.get("description", "")}
                for t in store.list_templates(include_v3=False)
            ]
            print_json(items)
            return 0
        if args.list_models:
            items = [
                {
                    "id": c["id"],
                    "name": c["name"],
                    "provider": c["provider"],
                    "model_id": c["model_id"],
                }
                for c in store.list_model_cards()
            ]
            print_json(items)
            return 0

        prompt = _read_prompt(args)
        mapping = _parse_mappings(args.mappings)
        executor = WorkflowExecutor(store, adapter_registry or AdapterRegistry(store=store), sanitize=redact)

        temporary_conv_id = None
        if args.conversation_id:
            conv_id = args.conversation_id
            if args.template or args.bundle:
                workflow, _, _ = _resolve_workflow(
                    store, template_ref=args.template, bundle_path=args.bundle,
                    card_mapping=mapping, workdir=args.workdir,
                )
                store.update_conversation_workflow(conv_id, workflow)
        else:
            workflow, label, _ = _resolve_workflow(
                store, template_ref=args.template, bundle_path=args.bundle,
                card_mapping=mapping, workdir=args.workdir,
            )
            title = args.save_title or f"[CLI] {label}"
            conv = store.create_conversation(title=title, workflow=workflow)
            conv_id = conv["id"]
            if not args.save_title:
                temporary_conv_id = conv_id

        try:
            turn = executor.run_turn(conv_id, prompt)
        finally:
            if temporary_conv_id is not None:
                try:
                    store.delete_conversation(temporary_conv_id)
                except KeyError:
                    pass

        if args.as_json:
            print_json(turn)
        else:
            turn = redact(turn)
            if turn.get("final_response"):
                print(turn["final_response"])
            if turn.get("error_message"):
                print(f"[status={turn.get('status')}] {turn['error_message']}", file=sys.stderr)
        return 0 if turn.get("status") in {"completed", "partial"} else 1
    except SessionExecutionError as exc:
        print_json(exc.as_payload())
        return 1
    except Exception as exc:
        print(redact(f"run_flow error: {exc}"), file=sys.stderr)
        return 2
    finally:
        if store is not None:
            try:
                if runtime is not None:
                    runtime.interrupt_owned_sessions()
            finally:
                store.close()


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    try:
        with graceful_worker_signals(), task_control.client_watch(task_control.parent_watch()):
            return run_cli()
    except WorkerInterrupted as exc:
        return 128 + exc.signum
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
