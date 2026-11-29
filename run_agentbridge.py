"""Validate projects, manage AgentBridge runs, or configure shared model cards."""

import argparse
import json
import sys
from pathlib import Path

from agentbridge import framework
from agentbridge.iteration import reject_nested
from agentbridge.project_spec import ProjectSpec
from agentbridge.registry import PROVIDERS, ModelRegistry, seed_default_registry


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def _parser():
    parser = _Parser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("validate", "start"):
        command = commands.add_parser(name)
        command.add_argument("--config", type=Path, required=True)
        if name == "start":
            command.add_argument("--pause-after", choices=framework.PAUSE_STAGES)
            command.add_argument("--output-dir", type=Path)
    for name in ("pause", "resume", "status", "revise"):
        command = commands.add_parser(name)
        command.add_argument("--run-dir", type=Path, required=True)
        if name == "resume":
            command.add_argument("--pause-after", choices=framework.PAUSE_STAGES)
            command.add_argument("--human-note")
            command.add_argument("--human-reason")
            command.add_argument("--decision-file", type=Path)
            command.add_argument("--resolve-pending", choices=("retry", "reverify"))
            command.add_argument("--budget-reason")
            for limit in framework.RESUME_LIMITS:
                command.add_argument("--" + limit.replace("_", "-"), type=int)
        elif name == "revise":
            command.add_argument("--config", type=Path, required=True)
            command.add_argument("--reason", required=True)
            command.add_argument("--human-note")
            command.add_argument("--pause-after", choices=framework.PAUSE_STAGES)
        elif name == "status":
            command.add_argument("--full", action="store_true")
    models = commands.add_parser("models", help="manage the shared model registry")
    model_commands = models.add_subparsers(dest="operation", required=True)
    for name in ("init", "list", "add-card", "bind", "profile"):
        command = model_commands.add_parser(name)
        command.add_argument("--registry", type=Path)
        if name == "add-card":
            command.add_argument("--id", required=True)
            command.add_argument("--name", required=True)
            command.add_argument("--provider", choices=sorted(PROVIDERS), required=True)
            command.add_argument("--model-id", required=True)
            command.add_argument("--executable")
            command.add_argument("--base-url")
            command.add_argument("--api-key-env")
            command.add_argument("--effort", dest="default_effort")
            command.add_argument("--timeout-s", type=int)
        elif name == "bind":
            command.add_argument("--role", required=True)
            command.add_argument("--card", dest="card_id", required=True)
            command.add_argument("--effort")
            command.add_argument("--project", dest="project_id")
        elif name == "profile":
            command.add_argument("name")
    return parser


def _print(value):
    print(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False))


def _models(operation, registry, **options):
    if operation == "init":
        models = seed_default_registry(registry)
        return models.redact_secrets({"registry_path": str(models.path), "cards": models.list_cards()})
    models = ModelRegistry.load(registry)
    if operation == "list":
        return {"cards": models.list_cards()}
    try:
        if operation == "add-card":
            result = models.upsert_card({key: value for key, value in options.items() if value is not None})
        elif operation == "bind":
            binding = {options["role"]: models.bind_role(**options)}
            project = options["project_id"]
            result = ({"bindings": binding} if project is None else
                      {"project_overrides": {project: binding}})
        else:
            result = models.activate_profile(options["name"])
        models.save()
    except (OSError, ValueError) as exc:
        raise ValueError(models.redact_secrets(str(exc))) from exc
    return models.redact_secrets(result)


def main(argv=None, *, runner=None):
    try:
        reject_nested()
        arguments = sys.argv[1:] if argv is None else list(argv)
        try:
            options = vars(_parser().parse_args(arguments))
        except ValueError:
            if arguments[:1] == ["models"]:
                # Argument errors can echo values passed to unsupported credential flags.
                raise ValueError("invalid models arguments. See 'models --help'.") from None
            raise
        command = options.pop("command")
        if command == "models":
            _print(_models(**options))
            return 0
        if command == "validate":
            spec = ProjectSpec.from_file(options["config"])
            summary = {"spec": spec.to_dict(), "contract_hash": spec.contract_hash(spec.verification_manifest),
                       "verification_manifest": spec.verification_manifest}
            _print(spec.redact_model_evidence(summary))
            return 0
        if command == "start":
            spec = ProjectSpec.from_file(options["config"], output_dir=options["output_dir"])
            state = framework.start(spec, pause_after=options["pause_after"], runner=runner)
        elif command == "resume":
            state = framework.resume(runner=runner, **{key: value for key, value in options.items()
                                                       if value is not None})
        elif command == "revise":
            state = framework.revise(runner=runner, **options)
        else:
            _print(getattr(framework, command)(**options))
            return 0
    except (OSError, ValueError, RecursionError) as exc:
        print(f"agentbridge: {exc}", file=sys.stderr)
        return 1
    _print({key: state[key] for key in ("run_dir", "current_state", "current_round", "stop_reason",
                                       "override_reason", "resumable", "locked_contract_hash")})
    if state["current_state"] == "COMPLETED_PASS":
        return 0
    return 2 if state["current_state"] == "PAUSED" else 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    sys.exit(main())
