"""Exercise shared model policy and both CLI adapters without live model calls."""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from collections import deque
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from agentbridge import framework
from agentbridge.bridge import WORKDIR
from agentbridge.process import ProcessResult
from agentbridge.project_spec import ProjectSpec
from agentbridge.registry import ModelRegistry, default_registry_path, redact_card, seed_default_registry
from run_agentbridge import main
from tests import test_framework_mock as fixtures


SECRET = "test-key-keep-out-of-audit-3f4b"
LOGICAL_ROLES = {"neon": "coordinator", "sol": "executor", "astra": "scientist"}
SESSION_KEYS = {
    "neon": "neon_conversation_id",
    "sol": "sol_thread_id",
    "astra": "astra_thread_id",
}


def card(card_id, provider="codex_cli", **fields):
    return {"id": card_id, "name": card_id.title(), "provider": provider,
            "model_id": f"model-{card_id}", **fields}


def cli_call(*args):
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        status = main(args)
    return status, stdout.getvalue(), stderr.getvalue()


class RegistryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=WORKDIR, prefix="registry_test_")
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "nested" / "registry.json"

    def test_default_path_and_cli_fallbacks(self):
        with patch.dict(os.environ, {"AGENTBRIDGE_REGISTRY": str(self.path)}):
            self.assertEqual(default_registry_path(), self.path)
            with patch("agentbridge.registry.shutil.which", return_value=None):
                seed_default_registry()
                cards = {entry["id"]: entry for entry in ModelRegistry.load().list_cards()}
                self.assertEqual(cards["neon"]["executable"], "agy")
                self.assertEqual(cards["sol"]["executable"], "codex")
                self.assertEqual(cards["astra"]["timeout_s"], 300)
        with patch.dict(os.environ, {"AGENTBRIDGE_REGISTRY": ""}):
            self.assertEqual(default_registry_path(), Path.home() / ".agentbridge" / "registry.json")

    def test_card_updates_and_redacted_exports(self):
        registry = seed_default_registry(self.path)
        raw = card("remote", "openai_compat", base_url="https://localhost:8443/v1",
                   api_key=SECRET, api_key_env="TEST_REGISTRY_API_KEY", default_effort="high")
        expected = {key: value for key, value in raw.items() if key != "api_key"}
        self.assertEqual(redact_card(raw), {**expected, "has_api_key": True})
        registry.upsert_card(raw)
        registry.upsert_card({"id": "remote", "name": "Edited"})
        registry.upsert_card({"id": "remote", "api_key": None})
        registry.bind_role("planner", "remote", effort="low", project_id="zotero_intro_lib")
        registry.save()
        registry = ModelRegistry.load(self.path)
        stored = registry.get_card("remote", redacted=False)
        self.assertEqual(stored["api_key"], SECRET)
        self.assertEqual(stored["name"], "Edited")
        zotero = registry.export_for_zotero_config()
        self.assertEqual(set(zotero), {"planner", "extractor", "screen"})
        planner = zotero["planner"]
        self.assertEqual(planner, {
            "backend": "openai_compat", "executable": None, "model": "model-remote",
            "effort": "low", "timeout_s": 300, "provider": "openai_compat",
            "card_id": "remote", "base_url": "https://localhost:8443/v1",
            "api_key_env": "TEST_REGISTRY_API_KEY", "has_api_key": True,
        })
        for exported in (registry.list_cards(), zotero, registry.export_for_workbench_cards()):
            serial = json.dumps(exported)
            self.assertNotIn(SECRET, serial)
            self.assertNotIn('"api_key":', serial)
        with self.assertRaises(ValueError):
            registry.delete_card("remote")
        registry.upsert_card(card("unbound"))
        registry.delete_card("unbound")
        self.assertNotIn("unbound", {entry["id"] for entry in registry.list_cards()})

    def test_card_role_and_profile_validation(self):
        registry = seed_default_registry(self.path)
        invalid_cards = (
            card("bad", "missing"),
            card("http", "openai_compat"),
            card("http", "ollama", base_url="localhost:11434"),
            card("http", "ollama", base_url="http://[invalid"),
            card("timeout", timeout_s=True),
            card("timeout", timeout_s=0),
            card("timeout", timeout_s=1.5),
            card("timeout", timeout_s="3"),
            card("effort", default_effort="High"),
        )
        for data in invalid_cards:
            with self.subTest(data=data), self.assertRaises(ValueError):
                registry.upsert_card(data)
        with self.assertRaises(ValueError):
            registry.bind_role("InvalidRole", "sol")
        with self.assertRaises((KeyError, ValueError)):
            registry.resolve_role("executor", card_override="missing")
        with self.assertRaises((KeyError, ValueError)):
            registry.resolve_role("executor", profile="missing")

    def test_profile_activation_and_card_effort_precedence_persist(self):
        registry = seed_default_registry(self.path)
        registry.upsert_card(card("alternate", default_effort="medium"))
        registry.bind_role("writer_role", "alternate")
        self.assertEqual(registry.resolve_role("writer_role")["effort"], "medium")
        registry.bind_role("executor", "sol", effort="low")
        registry.save_profile("review", {"executor": {"card_id": "astra", "effort": "medium"},
                                         "planner": {"card_id": "alternate", "effort": "low"}})
        self.assertEqual(registry.resolve_role("executor")["effort"], "low")
        registry.activate_profile("review")
        self.assertEqual(registry.resolve_role("executor")["effort"], "medium")
        registry.bind_role("executor", "neon", effort="high", project_id="one")
        registry.bind_role("executor", "sol", project_id="two")
        registry.bind_role("executor", "astra", project_id="three")
        registry.bind_role("planner", "neon", project_id="one")
        registry.save()
        registry = ModelRegistry.load(self.path)
        self.assertEqual(registry.active_profile, "review")
        cases = (
            ({}, ("astra", "medium")),
            ({"profile": "review"}, ("astra", "medium")),
            ({"profile": "legacy"}, ("sol", "high")),
            ({"profile": "review", "project_id": "one"}, ("neon", "high")),
            ({"profile": "review", "project_id": "two"}, ("sol", "high")),
            ({"profile": "review", "project_id": "three"}, ("astra", "medium")),
            ({"project_id": "one", "card_override": "alternate"}, ("alternate", "medium")),
            ({"project_id": "one", "effort_override": "low"}, ("neon", "low")),
            ({"project_id": "one", "profile": "review", "card_override": "astra",
              "effort_override": "ultra"}, ("astra", "ultra")),
        )
        for options, expected in cases:
            with self.subTest(options=options):
                resolved = registry.resolve_role("executor", **options)
                self.assertEqual((resolved["card_id"], resolved["effort"]), expected)
                self.assertEqual(resolved["card"]["id"], expected[0])
                self.assertEqual(resolved["role"], "executor")
                self.assertTrue(resolved["source"])

        planner = registry.export_for_zotero_config()["planner"]
        self.assertEqual((planner["card_id"], planner["effort"]), ("alternate", "low"))
        project_planner = registry.export_for_zotero_config(project_id="one")["planner"]
        self.assertEqual((project_planner["card_id"], project_planner["effort"]), ("neon", None))
        workbench = {item["id"]: item for item in registry.export_for_workbench_cards()}
        self.assertEqual(workbench["alternate"]["default_effort"], "medium")

        registry.bind_role("executor", "sol", effort="low")
        registry.save()
        seeded = seed_default_registry(self.path)
        self.assertEqual(seeded.resolve_role("executor")["effort"], "low")
        self.assertEqual(seeded.resolve_role("executor", profile="review")["effort"], "medium")
        self.assertEqual(seeded.active_profile, "review")

    def test_atomic_save_failure_leaves_previous_registry(self):
        registry = seed_default_registry(self.path)
        before = self.path.read_bytes()
        previous_entries = set(self.path.parent.iterdir())
        registry.upsert_card(card("new"))
        with patch("agentbridge.registry.os.replace", side_effect=OSError("rejected replacement")):
            with self.assertRaises(OSError):
                registry.save()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(set(self.path.parent.iterdir()), previous_entries)
        registry.save()
        self.assertIn("new", {entry["id"] for entry in ModelRegistry.load(self.path).list_cards()})

    def test_models_cli(self):
        def models(*arguments):
            status, out, err = cli_call("models", *arguments)
            self.assertEqual(status, 0, err)
            self.assertNotIn(SECRET, out + err)
            self.assertNotIn('"api_key":', out)
            return json.loads(out)

        with patch.dict(os.environ):
            os.environ.pop("AGENTBRIDGE_IN_SUBPROCESS", None)
            env = {"AGENTBRIDGE_REGISTRY": str(self.path)}
            with patch.dict(os.environ, env):
                self.assertIn("neon", {card["id"] for card in models("init")["cards"]})
                registry = ModelRegistry.load(self.path)
                registry.upsert_card({"id": "neon", "api_key": SECRET})
                registry.save_profile("alternative", {"coordinator": {"card_id": "sol"}})
                registry.save()
                listed = {card["id"]: card for card in models("list")["cards"]}
                self.assertTrue(listed["neon"]["has_api_key"])
                added = models("add-card", "--id", "local", "--name", "Local", "--provider", "ollama",
                               "--model-id", "model-local", "--base-url", "http://127.0.0.1:11434",
                               "--api-key-env", "LOCAL_KEY", "--effort", "medium", "--timeout-s", "60")
                self.assertEqual((added["id"], added["timeout_s"]), ("local", 60))
                bound = models("bind", "--role", "planner", "--card", "local", "--effort", "high",
                               "--project", "zotero_intro_lib")
                self.assertEqual(bound["project_overrides"]["zotero_intro_lib"]["planner"],
                                 {"card_id": "local", "effort": "high"})
                globally_bound = models("bind", "--role", "screen", "--card", "sol", "--effort", "medium")
                self.assertEqual(globally_bound["bindings"]["screen"], {"card_id": "sol", "effort": "medium"})
                profile = models("profile", "alternative", "--registry", str(self.path))
                self.assertEqual(profile["active_profile"], "alternative")
                self.assertIn("local", {card["id"] for card in models("list", "--registry", str(self.path))["cards"]})
                status, out, err = cli_call("models", "bind", "--role", "planner",
                                            "--card", "unknown")
                self.assertEqual(status, 1)
                self.assertFalse(out)
                self.assertIn("unknown", err)
                status, out, err = cli_call("models", "list", "--api-key", SECRET)
                self.assertEqual(status, 1)
                self.assertNotIn(SECRET, out + err)
        registry = ModelRegistry.load(self.path)
        self.assertEqual(registry.active_profile, "alternative")
        self.assertEqual(registry.resolve_role("coordinator")["card_id"], "sol")
        selected = registry.resolve_role("planner", project_id="zotero_intro_lib")
        self.assertEqual((selected["card_id"], selected["effort"], selected["timeout_s"]),
                         ("local", "high", 60))
        self.assertEqual(selected["card_redacted"]["api_key_env"], "LOCAL_KEY")


class PolicyRunner:
    """Check the subprocess boundary and emit protocol-shaped offline responses."""

    def __init__(self, test, roles, replies):
        self.test = test
        self.routes = {entry["model_id"]: (role, entry) for role, entry in roles.items()}
        self.replies = deque(replies)
        self.calls = []

    def __call__(self, argv, *, cwd, timeout_s, stdin, env):
        case = self.test
        case.assertEqual(env["AGENTBRIDGE_IN_SUBPROCESS"], "1")
        if argv[0] == sys.executable:
            return fixtures.local_only(argv, cwd=cwd, timeout_s=timeout_s, stdin=stdin, env=env)

        agy = argv[1] == "--model"
        flag = "--model" if agy else "-m"
        model_id = argv[argv.index(flag) + 1]
        role, spec = self.routes[model_id]
        case.assertEqual(spec["provider"], "agy_cli" if agy else "codex_cli")
        case.assertEqual(argv[0], spec["executable"])
        case.assertEqual(timeout_s, spec["timeout_s"])
        case.assertEqual(cwd, case.project)
        case.assertTrue(self.replies, f"unexpected additional call to {role}")
        expected_role, payload = self.replies.popleft()
        case.assertEqual(role, expected_role)
        seen_before = role in self.calls
        self.calls.append(role)
        session = f"{role}-session"
        if agy:
            case.assertIsNone(stdin)
            mode = "accept-edits" if role == "sol" else "plan"
            tail = ["--conversation", session] if seen_before else []
            case.assertEqual(argv[1:-1], [
                "--model", model_id, "--output-format", "json", "--mode", mode,
                "--disable-slash-commands", "--print-timeout", f"{spec['timeout_s']}s",
                "--effort", spec["effort"], *tail, "--print",
            ])
            prompt = argv[-1]
        else:
            case.assertEqual(argv[1], "exec")
            case.assertEqual(argv[-1], "-")
            case.assertEqual(argv.count("-s"), 1)
            case.assertEqual(argv[argv.index("-s") + 1],
                             "workspace-write" if role == "sol" else "read-only")
            case.assertEqual(argv[argv.index("-C") + 1], str(cwd))
            case.assertEqual(argv[argv.index("-c") + 1], f"model_reasoning_effort={spec['effort']}")
            case.assertIn("--skip-git-repo-check", argv)
            case.assertIn("--json", argv)
            case.assertEqual("resume" in argv, seen_before)
            case.assertEqual(session in argv, seen_before)
            prompt = stdin.decode("utf-8")
        case.assertTrue(prompt)
        case.assertNotIn(SECRET, prompt)

        if callable(payload):
            payload = payload(cwd)
        if isinstance(payload, ProcessResult):
            return payload
        if agy:
            return ProcessResult(exit_code=0, stdout=json.dumps(
                {"status": "success", "conversation_id": session, "response": payload}))
        message = payload if isinstance(payload, str) else json.dumps(payload)
        records = [
            {"type": "thread.started", "thread_id": session},
            {"type": "item.completed", "item": {"type": "agent_message", "text": message}},
            {"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 3}},
        ]
        return ProcessResult(exit_code=0, stdout="\n".join(map(json.dumps, records)))


class ProjectPolicyTests(fixtures.Fixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("AGENTBRIDGE_IN_SUBPROCESS", None)
        self.registry_path = self.root / "settings" / "registry.json"

    def registry_config(self, *, science=False, reverse=False, **agent_options):
        providers = ("codex_cli", "agy_cli", "agy_cli")
        if reverse:
            providers = ("agy_cli", "codex_cli", "codex_cli")
        registry = seed_default_registry(self.registry_path)
        bindings = {}
        for timeout, ((role, logical), provider) in enumerate(zip(LOGICAL_ROLES.items(), providers), 21):
            card_id = f"test-{role}"
            registry.upsert_card(card(card_id, provider, executable=f"mock-{provider}",
                                      default_effort="low", timeout_s=timeout, api_key=SECRET))
            bindings[logical] = {"card_id": card_id, "effort": "medium"}
        registry.save_profile("test-profile", bindings)
        registry.save()
        return self.config(science=science, agents={
            "require_astra": science, "policy_profile": "registry", "profile": "test-profile",
            "registry_path": "settings/registry.json", **agent_options,
        })

    @staticmethod
    def hash(spec):
        return spec.contract_hash(spec.verification_manifest)

    def test_legacy_contract_hash_matches_original_serialization(self):
        data = self.config()
        spec = self.spec(data)
        original = spec.to_dict()
        original["agents"] = {
            "coordinator": "gemini-4-neon-high", "executor": "gpt-6.2-sol",
            "scientist": "gpt-6.2-astra", "require_astra": False,
            "sol_effort": "high", "astra_effort": "high",
        }
        original["limits"] = {"timeout_s": 240}
        verifier_hash = sha256((self.verification / "measure.py").read_bytes()).hexdigest()
        payload = json.dumps({"spec": original, "verification_manifest": {"measure.py": verifier_hash}},
                             ensure_ascii=False, allow_nan=False, sort_keys=True).encode("utf-8")
        expected = sha256(payload).hexdigest()
        self.assertEqual(self.hash(spec), expected)
        data["agents"]["policy_profile"] = "legacy"
        self.assertEqual(self.hash(self.spec(data)), expected)
        data["agents"]["executor"] = "any-other-model"
        with self.assertRaisesRegex(ValueError, "executor"):
            self.spec(data)

    def test_registry_hash_ignores_credential_rotation_and_tracks_policy(self):
        data = self.registry_config()
        before = self.spec(data)
        self.assertEqual(before.effective_agents["sol"]["effort"], "medium")
        self.assertNotIn(SECRET, json.dumps(before.effective_agents))
        registry = ModelRegistry.load(self.registry_path)
        registry.upsert_card({"id": "test-sol", "api_key": "rotated-credential"})
        registry.save()
        after_rotation = ProjectSpec.from_file(self.config_path)
        self.assertEqual(self.hash(after_rotation), self.hash(before))
        for key, value in (("model_id", "replacement-model"), ("provider", "codex_cli"),
                           ("timeout_s", 34)):
            with self.subTest(key=key):
                registry.upsert_card({"id": "test-sol", key: value})
                registry.save()
                changed = ProjectSpec.from_file(self.config_path)
                self.assertNotEqual(self.hash(changed), self.hash(after_rotation))
                after_rotation = changed
        registry.bind_role("executor", "test-sol", effort="low", project_id="generic")
        registry.save()
        changed = ProjectSpec.from_file(self.config_path)
        self.assertNotEqual(self.hash(changed), self.hash(after_rotation))
        data["agents"]["sol_effort"] = "high"
        explicit = self.spec(data)
        self.assertEqual(explicit.effective_agents["sol"]["effort"], "high")
        self.assertNotEqual(self.hash(explicit), self.hash(changed))

    def test_unknown_cards_profiles_and_non_cli_providers_are_rejected(self):
        data = self.registry_config()
        registry = ModelRegistry.load(self.registry_path)
        registry.upsert_card(card("http", "openai_compat", base_url="https://localhost/v1"))
        registry.save()
        for options, expected in (
            ({"executor_card": "http"}, "provider|agy_cli"),
            ({"scientist_card": "missing"}, "card"),
            ({"profile": "missing"}, "profile"),
            ({"coordinator_effort": "Ultra"}, "effort"),
            ({"astra_effort": "élevé"}, "effort"),
        ):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, expected):
                self.spec({**data, "agents": {**data["agents"], **options}})

    def test_role_permissions_and_provider_session_reuse(self):
        def fix_and_report(cwd):
            return {"agent_message": self.fix(cwd)}

        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                self.set_answer(0)
                spec = self.spec(self.registry_config(science=True, reverse=reverse))
                replies = [
                    ("neon", fixtures.plan()), ("astra", fixtures.astra()),
                    ("sol", "Implementation is still incomplete."), ("neon", fixtures.neon("RETRY")),
                    ("sol", self.fix if reverse else fix_and_report),
                    ("neon", fixtures.neon()), ("astra", fixtures.verdict()),
                ]
                runner = PolicyRunner(self, spec.effective_agents, replies)
                state = framework.start(spec, runner=runner)
                self.assertEqual(state["current_state"], "COMPLETED_PASS", state["stop_reason"])
                self.assertEqual(runner.calls, [role for role, _ in replies])
                self.assertEqual((state["total_model_calls"], state["sol_attempts"],
                                  state["astra_calls"]), (7, 2, 2))
                run = Path(state["run_dir"])
                for role, key in SESSION_KEYS.items():
                    self.assertEqual(state[key], f"{role}-session")
                for index, (role, _) in enumerate(replies, start=1):
                    audit_path = run / f"model_{index:03d}_{role}.json"
                    audit_text = audit_path.read_text(encoding="utf-8")
                    audit = json.loads(audit_text)
                    self.assertNotIn(SECRET, audit_text)
                    self.assertNotIn('"api_key":', audit_text)
                    for field in ("card_id", "provider", "model_id", "effort"):
                        self.assertEqual(audit[field], spec.effective_agents[role][field])
                saved = (run / "state.json").read_text(encoding="utf-8")
                self.assertNotIn(SECRET, saved)
                self.assertNotIn('"api_key":', saved)
                self.assertEqual(json.loads(saved)["effective_agents"], spec.effective_agents)

    def test_registry_credential_echoes_are_redacted_from_audit_and_state(self):
        spec = self.spec(self.registry_config(reverse=True))
        response = {
            "status": "success", "conversation_id": "neon-session",
            "response": fixtures.plan(label=f"Implement the plan. Credential echo: {SECRET}"),
        }
        runner = PolicyRunner(self, spec.effective_agents, [
            ("neon", ProcessResult(exit_code=0, stdout=json.dumps(response), stderr=SECRET)),
        ])
        state = framework.start(spec, runner=runner, pause_after="neon_plan")
        self.assertEqual(state["current_state"], "PAUSED", state["stop_reason"])
        run = Path(state["run_dir"])
        for filename in ("model_001_neon.json", "state.json"):
            self.assertNotIn(SECRET, (run / filename).read_text(encoding="utf-8"))

    def test_resume_revalidates_locked_policy_and_preserves_sessions(self):
        spec = self.spec(self.registry_config())
        runner = PolicyRunner(self, spec.effective_agents,
                              [("neon", fixtures.plan()), ("sol", self.fix), ("neon", fixtures.neon())])
        paused = framework.start(spec, runner=runner, pause_after="neon_plan")
        self.assertEqual(paused["current_state"], "PAUSED", paused["stop_reason"])
        registry = ModelRegistry.load(self.registry_path)
        registry.upsert_card({"id": "test-neon", "api_key": "rotation-2"})
        registry.save()
        completed = framework.resume(paused["run_dir"], runner=runner)
        self.assertEqual(completed["current_state"], "COMPLETED_PASS", completed["stop_reason"])
        self.assertEqual(completed["locked_contract_hash"], paused["locked_contract_hash"])
        self.assertFalse(runner.replies)
        spec = ProjectSpec.from_file(self.config_path)
        runner = PolicyRunner(self, spec.effective_agents, [("neon", fixtures.plan())])
        paused = framework.start(spec, runner=runner, pause_after="neon_plan")
        self.assertEqual(paused["current_state"], "PAUSED", paused["stop_reason"])
        registry.bind_role("coordinator", "test-neon", effort="high", project_id="generic")
        registry.save()
        stopped = framework.resume(paused["run_dir"], runner=runner)
        self.assertEqual(stopped["current_state"], "STOPPED_PERMISSION_OR_TAMPER")
        self.assertFalse(stopped["tamper_ok"])
        self.assertEqual(runner.calls, ["neon"])
        revised_spec = ProjectSpec.from_file(self.config_path)
        revised_runner = PolicyRunner(self, revised_spec.effective_agents, [("neon", fixtures.plan())])
        revision = framework.revise(paused["run_dir"], self.config_path, runner=revised_runner,
                                    reason="Approve the new coordinator effort.", pause_after="neon_plan")
        self.assertEqual(revision["current_state"], "PAUSED", revision["stop_reason"])
        self.assertEqual(revision["parent_run_id"], paused["run_id"])
        self.assertEqual(revision["contract_diff"]["effective_agents"]["after"]["neon"]["effort"], "high")
        self.assertNotEqual(revision["locked_contract_hash"], paused["locked_contract_hash"])

    def test_audit_tampering_stops_registry_resume(self):
        spec = self.spec(self.registry_config())
        runner = PolicyRunner(self, spec.effective_agents, [("neon", fixtures.plan())])
        paused = framework.start(spec, runner=runner, pause_after="neon_plan")
        self.assertEqual(paused["current_state"], "PAUSED", paused["stop_reason"])
        audit = Path(paused["run_dir"]) / "model_001_neon.json"
        audit.write_text("{}", encoding="utf-8")
        stopped = framework.resume(paused["run_dir"], runner=runner)
        self.assertEqual(stopped["current_state"], "STOPPED_PERMISSION_OR_TAMPER")
        self.assertFalse(stopped["tamper_ok"])

    def test_verification_vetoes_model_pass_with_swapped_providers(self):
        spec = self.spec(self.registry_config(science=True))
        runner = PolicyRunner(self, spec.effective_agents, [
            ("neon", fixtures.plan()), ("astra", fixtures.astra()),
            ("sol", "I claim everything passed."), ("neon", fixtures.neon()),
        ])
        state = framework.start(spec, runner=runner)
        self.assertEqual(state["current_state"], "STOPPED_NEED_HUMAN", state["stop_reason"])
        self.assertEqual(state["rounds"]["1"]["review"]["decision"], "PASS")
        self.assertFalse(state["verification"]["all_passed"])
        self.assertIn("independent verification failed: value", state["override_reason"])
        self.assertEqual(runner.calls, ["neon", "astra", "sol", "neon"])

    def test_verifier_diagnostics_redact_unused_card_key_and_preserve_veto(self):
        credential = "synthetic-verifier-credential-10da"
        data = self.registry_config()
        registry = ModelRegistry.load(self.registry_path)
        registry.upsert_card(card("unused-service", "openai_compat", base_url="https://localhost/v1",
                                  api_key=credential))
        registry.save()
        (self.verification / "diagnostic.py").write_text(
            "import sys\n"
            f"print('stdout diagnostic: ' + {credential!r})\n"
            f"print('stderr diagnostic: ' + {credential!r}, file=sys.stderr)\n"
            "raise SystemExit(7)\n",
            encoding="utf-8",
        )
        data["verifiers"] = [{
            "id": "diagnostic", "type": "command",
            "argv": ["{python}", "-I", "-B", "{verification_dir}/diagnostic.py"],
        }]
        spec = self.spec(data)
        runner = PolicyRunner(self, spec.effective_agents, [
            ("neon", fixtures.plan()), ("sol", "I claim everything passed."), ("neon", fixtures.neon()),
        ])
        state = framework.start(spec, runner=runner)
        self.assertEqual(state["current_state"], "STOPPED_NEED_HUMAN", state["stop_reason"])
        self.assertEqual(state["rounds"]["1"]["review"]["decision"], "PASS")
        self.assertEqual(state["override_reason"], "independent verification failed: diagnostic")
        self.assertTrue(state["tamper_ok"])

        run = Path(state["run_dir"])
        for name in (state["baseline"]["audit_file"], state["verification"]["audit_file"]):
            with self.subTest(audit=name):
                audit_text = (run / name).read_text(encoding="utf-8")
                self.assertNotIn(credential, audit_text)
                diagnostic = json.loads(audit_text)["results"][0]
                self.assertIn("stdout diagnostic: [redacted]", diagnostic["stdout"])
                self.assertIn("stderr diagnostic: [redacted]", diagnostic["stderr"])
                self.assertEqual(diagnostic["reason"], "expected exit 0, got 7")
                self.assertFalse(diagnostic["passed"])

        saved = (run / "state.json").read_text(encoding="utf-8")
        self.assertNotIn(credential, saved)
        diagnostic = json.loads(saved)["verification"]["results"][0]
        self.assertIn("stderr diagnostic: [redacted]", diagnostic["failure_excerpt"])
        for flags in ((), ("--full",)):
            with self.subTest(status_flags=flags):
                exit_code, stdout, stderr = cli_call("status", "--run-dir", str(run), *flags)
                self.assertEqual(exit_code, 0, stderr)
                self.assertNotIn(credential, stdout + stderr)
                self.assertEqual(json.loads(stdout)["override_reason"], state["override_reason"])

    def test_credential_in_verifier_artifact_filename_stops_before_indexing(self):
        credential = "synthetic-artifact-credential-b89c"
        data = self.registry_config()
        registry = ModelRegistry.load(self.registry_path)
        registry.upsert_card(card("unused-service", "openai_compat", base_url="https://localhost/v1",
                                  api_key=credential))
        registry.save()
        (self.verification / "write_artifact.py").write_text(
            "from pathlib import Path\n"
            "import sys\n"
            "artifacts = Path(sys.argv[1])\n"
            "nested = artifacts / 'nested'\n"
            "nested.mkdir()\n"
            "name = 'baseline.txt' if artifacts.name == 'baseline_verify' "
            f"else 'diagnostics-{credential}.txt'\n"
            "(nested / name).write_text('verifier evidence', encoding='utf-8')\n",
            encoding="utf-8",
        )
        data["verifiers"] = [{
            "id": "record", "type": "command",
            "argv": ["{python}", "-I", "-B", "{verification_dir}/write_artifact.py", "{artifacts_dir}"],
        }]
        spec = self.spec(data)
        runner = PolicyRunner(self, spec.effective_agents, [
            ("neon", fixtures.plan()), ("sol", "No edits needed."), ("neon", fixtures.neon()),
        ])
        state = framework.start(spec, runner=runner)
        self.assertEqual(state["current_state"], "STOPPED_PERMISSION_OR_TAMPER", state["stop_reason"])
        self.assertFalse(state["tamper_ok"])
        self.assertEqual(state["override_reason"], state["stop_reason"])
        self.assertIn("artifact", state["override_reason"].lower())
        self.assertNotIn(credential, state["override_reason"])
        self.assertEqual(runner.calls, ["neon", "sol"])
        self.assertIn("artifacts/baseline_verify/nested/baseline.txt", state["audit_index"])
        self.assertNotIn("round_1_verify", state["verification_evidence"])

        run = Path(state["run_dir"])
        self.assertFalse((run / "round_1_verify.json").exists())
        for path in [*run.glob("*.json"), run / "events.jsonl"]:
            with self.subTest(file=path.name):
                self.assertNotIn(credential, path.read_text(encoding="utf-8"))
        for flags in ((), ("--full",)):
            with self.subTest(status_flags=flags):
                exit_code, stdout, stderr = cli_call("status", "--run-dir", str(run), *flags)
                self.assertEqual(exit_code, 0, stderr)
                self.assertNotIn(credential, stdout + stderr)
                self.assertEqual(json.loads(stdout)["current_state"], "STOPPED_PERMISSION_OR_TAMPER")

    def test_retry_rejects_credential_in_partial_verifier_artifact(self):
        spec = self.spec(self.registry_config())

        def interrupted(argv, *, cwd, **options):
            self.assertEqual(argv[0], sys.executable)
            self.assertEqual(cwd.name, "baseline_verify")
            raise KeyboardInterrupt

        state = framework.start(spec, runner=interrupted)
        self.assertEqual(state["pending_step"]["step"], "baseline_verify")
        run = Path(state["run_dir"])
        partial = run / "artifacts" / "baseline_verify" / f"partial-{SECRET}.txt"
        partial.write_text("partial verifier evidence", encoding="utf-8")

        stopped = framework.resume(run, runner=fixtures.local_only, resolve_pending="retry",
                                   pause_after="baseline_verify")
        self.assertEqual(stopped["current_state"], "STOPPED_PERMISSION_OR_TAMPER")
        self.assertFalse(stopped["tamper_ok"])
        self.assertIn("artifact", stopped["override_reason"].lower())
        self.assertNotIn(SECRET, stopped["override_reason"])
        self.assertNotIn(SECRET, (run / "state.json").read_text(encoding="utf-8"))
        self.assertNotIn(SECRET, (run / "events.jsonl").read_text(encoding="utf-8"))

    def test_full_status_rejects_preexisting_credential_in_artifact_index(self):
        spec = self.spec(self.registry_config())
        runner = PolicyRunner(self, spec.effective_agents, [("neon", fixtures.plan())])
        state = framework.start(spec, runner=runner, pause_after="neon_plan")
        self.assertEqual(state["current_state"], "PAUSED")
        relative_path = f"artifacts/baseline_verify/diagnostics-{SECRET}.txt"
        state["audit_index"][relative_path] = state["audit_index"]["baseline_verify.json"]
        path = Path(state["run_dir"]) / "state.json"
        saved = json.dumps(state)
        path.write_text(saved, encoding="utf-8")

        exit_code, stdout, stderr = cli_call("status", "--run-dir", state["run_dir"], "--full")
        self.assertEqual(exit_code, 1)
        self.assertIn("artifact", stderr.lower())
        self.assertNotIn(SECRET, stdout + stderr)
        self.assertEqual(path.read_text(encoding="utf-8"), saved)


if __name__ == "__main__":
    unittest.main()
