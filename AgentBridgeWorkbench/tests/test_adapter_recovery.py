"""Exercise recovery with simulated clocks, HTTP responses, and CLI processes."""

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from email.message import Message
from pathlib import Path
from queue import Empty
from unittest.mock import ANY, Mock, call, patch
from urllib.error import HTTPError, URLError

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from workbench.adapters import AGY_TEXT_ONLY_NOTE, AdapterRegistry, _start_process, agy_prompt_fits
from workbench.worker import process_identity


HTTP_CARD = {
    "provider": "openai_compat",
    "model_id": "fixture",
    "base_url": "https://fixture.invalid/v1",
    "api_key": "fixture-credential",
}
CODEX_CARD = {"provider": "codex_cli", "model_id": "fixture", "executable": "codex"}
AGY_CARD = {"provider": "agy_cli", "model_id": "fixture", "executable": "agy"}
OPTIONS = {"effort": "high", "timeout_s": 90, "sandbox_mode": "read-only"}
RECONNECT_GRACE_S = 90
THINKING_IDLE_S = 900
TOOL_IDLE_S = 960
CODEX_TEST_TIMEOUT_S = 3600


def response(body):
    return io.BytesIO(json.dumps(body).encode())


def http_error(code, body=None, retry_after=None):
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    return HTTPError("https://fixture.invalid", code, "fixture error", headers, response(body))


def jsonl(*events):
    return "\n".join(json.dumps(event) for event in events) + "\n"


def codex_result():
    return jsonl(
        {"type": "item.completed", "item": {"type": "agent_message", "phase": "final", "text": "ok"}},
        {"type": "turn.completed", "usage": {"input_tokens": 8, "output_tokens": 2}},
    )


class _Pipe(io.StringIO):
    def __init__(self, text, open_until=None):
        super().__init__(text)
        self.open_until = open_until

    def __next__(self):
        line = self.readline()
        if line:
            return line
        if self.open_until is not None:
            self.open_until.wait(timeout=1)
        raise StopIteration


class _Process:
    def __init__(self, stdout, stderr="", *, stall=False):
        self.returncode = None if stall else 0
        self.end = threading.Event() if stall else None
        self.stdin = io.StringIO()
        self.stdin.reconfigure = Mock()
        self.stdout = _Pipe(stdout, self.end)
        self.stderr = _Pipe(stderr, self.end)

    def poll(self):
        return self.returncode

    def stop(self):
        self.returncode = 1
        self.end.set()


class AdapterRecoveryTests(unittest.TestCase):
    def test_timeout_environment_overrides_are_finite_positive_and_read_at_import(self):
        names_and_defaults = {
            "HTTP_READ_IDLE_S": 900,
            "CODEX_RECONNECT_GRACE_S": 300,
            "CODEX_THINKING_IDLE_S": 3600,
            "CODEX_TOOL_IDLE_S": 3600,
        }
        child_code = """
import json
import os
import sys
sys.path.insert(0, '.')
from workbench import adapters

names = sys.argv[1:]
before = [getattr(adapters, '_' + name) for name in names]
for name in names:
    os.environ['AGENTBRIDGE_' + name] = '1.75'
after = [getattr(adapters, '_' + name) for name in names]
print(json.dumps([before, after]))
"""
        for value in (None, " ", "inf", "-inf", "1e999", "nan", "0", "-3", "invalid", "2.5"):
            with self.subTest(value=value):
                env = os.environ.copy()
                for name in names_and_defaults:
                    key = "AGENTBRIDGE_" + name
                    if value is None:
                        env.pop(key, None)
                    else:
                        env[key] = value
                child = subprocess.run(
                    [sys.executable, "-I", "-B", "-c", child_code, *names_and_defaults],
                    cwd=ROOT, env=env, check=True, capture_output=True, text=True, timeout=10,
                )
                expected = [2.5] * len(names_and_defaults) if value == "2.5" else list(names_and_defaults.values())
                self.assertEqual(json.loads(child.stdout), [expected, expected])

    def run_codex_timeline(self, timeline, *, reason=None, on_usage=None):
        clock = 100
        proc = _Process("", stall=True)
        events = list(timeline)
        if reason is None:
            events.extend(("stdout", line) for line in codex_result().splitlines(keepends=True))
        events.extend([("stdout", None), ("stderr", None)])
        events = iter(events)

        def get_line(timeout):
            nonlocal clock
            event = next(events)
            if isinstance(event, int):
                clock += event
                raise Empty
            if event == ("stderr", None):
                proc.returncode = 0
            return event

        limits = {
            "_CODEX_RECONNECT_GRACE_S": RECONNECT_GRACE_S,
            "_CODEX_THINKING_IDLE_S": THINKING_IDLE_S,
            "_CODEX_TOOL_IDLE_S": TOOL_IDLE_S,
            "_PROCESS_CLEANUP_S": 1,
        }
        registry, recovery = AdapterRegistry(), Mock()
        options = {
            **OPTIONS, "timeout_s": CODEX_TEST_TIMEOUT_S, "max_attempts": 1,
            "on_recovery": recovery, "on_usage": on_usage,
        }
        with (
            patch.multiple("workbench.adapters", **limits),
            patch.object(registry, "_start_cli_process", return_value=proc) as launch,
            patch("workbench.adapters._kill_process_tree", return_value=True) as stop,
            patch("workbench.adapters.threading.Thread"),
            patch("workbench.adapters.time.monotonic", side_effect=lambda: clock),
            patch("workbench.adapters.Queue") as queue,
        ):
            queue.return_value.get.side_effect = get_line
            if reason is None:
                result = registry.invoke(CODEX_CARD, "prompt", **options)
                self.assertEqual(result["output_text"], "ok")
                stop.assert_not_called()
            else:
                with self.assertRaises(subprocess.TimeoutExpired) as failure:
                    registry.invoke(CODEX_CARD, "prompt", **options)
                result = failure.exception
                self.assertEqual(result.reason, reason)
                stop.assert_called_once()
            launch.assert_called_once()
        return result, [entry.args[0] for entry in recovery.call_args_list]

    def test_agy_long_escaped_prompt_uses_one_utf8_stdin_message(self):
        prompt = ('研究 💡 "quoted" C:\\drafts\\\r\n\t' * 1_000) + "final paragraph"
        self.assertGreater(len(prompt), 20_000)
        card = {
            **AGY_CARD, "agy_agent": "reviewer", "agy_project": "project",
            "extra_dirs": [r"C:\references"],
        }
        self.assertTrue(agy_prompt_fits(card, prompt, effort="xhigh", timeout_s=90, max_chars=120_000))
        self.assertFalse(agy_prompt_fits(
            card, prompt, effort="xhigh", timeout_s=90, max_chars=120_000, argv_only=True,
        ))
        self.assertFalse(agy_prompt_fits(card, prompt, effort="xhigh", timeout_s=90, max_chars=20_000))
        child_code = r"""
import hashlib, json, sys
data = sys.stdin.buffer.read()
assert data.count(b"\n") == 1 and data.endswith(b"\n")
event = json.loads(data.decode("utf-8"))
assert event["event"] == "user"
content = event["message"]["content"]
print(json.dumps({"event": "init", "conversation_id": "stream-session"}))
print(json.dumps({"event": "step_update", "step_update": {"step_type": "user_input"}}))
print(json.dumps({"event": "result", "result": {
    "status": "SUCCESS", "response": hashlib.sha256(content.encode("utf-8")).hexdigest(),
    "conversation_id": "stream-session", "usage": {"input_tokens": 4, "output_tokens": 1},
}}))
"""

        def start(argv, **kwargs):
            self.assertLess(len(subprocess.list2cmdline(argv).encode("utf-16-le")) // 2, 15_000)
            self.assertIn("--print=", argv)
            self.assertNotIn("--print", argv)
            self.assertIn("--sandbox", argv)
            self.assertNotIn("final paragraph", subprocess.list2cmdline(argv))
            for flag, value in {
                "--input-format": "stream-json", "--output-format": "stream-json",
                "--mode": "plan", "--effort": "xhigh", "--agent": "reviewer",
                "--project": "project", "--resume": "prior-session", "--add-dir": r"C:\references",
            }.items():
                self.assertEqual(argv[argv.index(flag) + 1], value)
            return _start_process([sys.executable, "-I", "-B", "-c", child_code], **kwargs)

        with patch("workbench.adapters._start_process", side_effect=start):
            result = AdapterRegistry().invoke(
                card, prompt, **{**OPTIONS, "effort": "xhigh"}, truncate_prompt=False,
                resume_conversation_id="prior-session",
            )
        self.assertEqual(result["output_text"], hashlib.sha256((prompt + AGY_TEXT_ONLY_NOTE).encode()).hexdigest())
        self.assertEqual(result["session_id"], "stream-session")
        self.assertEqual(result["usage"], {"input_tokens": 4, "output_tokens": 1})

    def test_agy_short_prompt_retains_json_print_arguments(self):
        runner = Mock(return_value=(0, json.dumps({"response": "ok"}), ""))
        result = AdapterRegistry(process_runner=runner).invoke(AGY_CARD, "short prompt", **OPTIONS)
        self.assertEqual(result["output_text"], "ok")
        argv = runner.call_args.kwargs["command"]
        self.assertEqual(argv[-2:], ["--print", "short prompt" + AGY_TEXT_ONLY_NOTE])
        self.assertEqual(argv[argv.index("--output-format") + 1], "json")
        self.assertIsNone(runner.call_args.kwargs["input"])

    def test_agy_stream_failure_preserves_usage_and_saved_conversation_on_retry(self):
        prompt = "x" * 25_000
        runner = Mock(side_effect=[
            (1, jsonl(
                {"event": "init", "conversation_id": "stream-session"},
                {"event": "result", "result": {
                    "status": "ERROR", "conversation_id": "stream-session", "usage": {"input_tokens": 4},
                    "error": {"code": 503, "message": "503 Service Unavailable"},
                }},
            ), ""),
            (0, jsonl({"event": "result", "result": {
                "status": "SUCCESS", "response": "ok", "conversation_id": "stream-session",
                "usage": {"input_tokens": 4, "output_tokens": 3},
            }}), ""),
        ])
        with patch("workbench.adapters.time.sleep"):
            result = AdapterRegistry(process_runner=runner).invoke(AGY_CARD, prompt, **OPTIONS)
        self.assertEqual(result["usage"]["input_tokens"], 8)
        self.assertEqual(result["usage"]["output_tokens"], 3)
        first_kwargs, second_kwargs = [call.kwargs for call in runner.call_args_list]
        self.assertEqual(first_kwargs["input"], second_kwargs["input"])
        self.assertEqual(json.loads(second_kwargs["input"])["message"]["content"], prompt + AGY_TEXT_ONLY_NOTE)
        self.assertEqual(second_kwargs["command"][second_kwargs["command"].index("--resume") + 1], "stream-session")

    def test_agy_stream_unavailable_or_missing_result_fails_without_truncation(self):
        for outcome, expected in (
            ((2, "", "flag provided but not defined: -input-format"), "does not support stdin stream-json"),
            ((0, jsonl({"event": "init"}), ""), "did not return a single valid terminal result"),
        ):
            with self.subTest(outcome=outcome):
                runner = Mock(return_value=outcome)
                with self.assertRaisesRegex(ValueError, expected):
                    AdapterRegistry(process_runner=runner).invoke(AGY_CARD, "x" * 25_000, **OPTIONS)
                self.assertEqual(runner.call_count, 1)
                self.assertNotIn("[context truncated]", runner.call_args.kwargs["input"])

    @unittest.skipUnless(sys.platform == "win32", "Windows synchronous stdin write regression")
    def test_agy_stream_stops_at_deadline_even_when_child_does_not_read_stdin(self):
        def start(_argv, **kwargs):
            return _start_process([sys.executable, "-I", "-B", "-c", "import time; time.sleep(10)"], **kwargs)

        with patch("workbench.adapters._start_process", side_effect=start):
            with self.assertRaises(subprocess.TimeoutExpired):
                AdapterRegistry().invoke(AGY_CARD, "x" * 120_000, **{**OPTIONS, "timeout_s": 2})

    def test_cli_interrupt_terminates_process_before_releasing_its_job(self):
        for card in (AGY_CARD, CODEX_CARD):
            with self.subTest(provider=card["provider"]):
                proc = Mock()
                proc.communicate.side_effect = KeyboardInterrupt()
                cleanup = Mock()
                with (
                    patch("workbench.adapters._start_process", return_value=proc),
                    patch("workbench.adapters.AdapterRegistry._monitor_codex", side_effect=KeyboardInterrupt()),
                    patch("workbench.adapters._kill_process_tree", return_value=True) as terminate,
                    patch("workbench.adapters._close_process_job") as release,
                ):
                    cleanup.attach_mock(terminate, "terminate")
                    cleanup.attach_mock(release, "release")
                    with self.assertRaises(KeyboardInterrupt):
                        AdapterRegistry().invoke(card, "prompt", **OPTIONS)
                self.assertEqual(cleanup.mock_calls, [call.terminate(proc, ANY), call.release(proc)])

    def test_cli_shutdown_terminates_background_process_tree_and_blocks_new_launch(self):
        adapter = AdapterRegistry()
        with tempfile.TemporaryDirectory() as directory:
            child_pid_file = Path(directory) / "child.pid"
            parent_code = """
from pathlib import Path
import subprocess, sys, time
child = subprocess.Popen(
    [sys.executable, "-I", "-B", "-c", "import time; time.sleep(30)"],
    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
pid_file = Path(sys.argv[1])
pending_pid_file = pid_file.with_suffix(".pending")
pending_pid_file.write_text(str(child.pid))
pending_pid_file.replace(pid_file)
time.sleep(30)
"""

            def start(_argv, **kwargs):
                return _start_process(
                    [sys.executable, "-I", "-B", "-c", parent_code, str(child_pid_file)], **kwargs,
                )

            def run():
                try:
                    adapter.invoke(AGY_CARD, "prompt", **OPTIONS)
                except RuntimeError as exc:
                    failure.append(exc)

            failure = []
            worker = threading.Thread(target=run, daemon=True)
            with patch("workbench.adapters._start_process", side_effect=start) as launch:
                worker.start()
                try:
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline and not child_pid_file.exists():
                        time.sleep(0.02)
                    child_pid = int(child_pid_file.read_text())
                    self.assertIs(process_identity(child_pid)[0], True)
                finally:
                    adapter.interrupt_active_processes()
                    worker.join(timeout=3)
                self.assertFalse(worker.is_alive())
                self.assertIs(process_identity(child_pid)[0], False)
                self.assertEqual(len(failure), 1)
                with self.assertRaisesRegex(RuntimeError, "Model CLI adapter is shutting down"):
                    adapter.invoke(AGY_CARD, "new prompt", **OPTIONS)
                self.assertEqual(launch.call_count, 1)

    def test_http_honors_retry_after_and_probes_without_model_attempts(self):
        opener = Mock()
        opener.open.side_effect = (
            http_error(429, {"usage": {"prompt_tokens": 3}}, retry_after=7),
            http_error(503),
            response({}),
            URLError(ConnectionResetError("network reset")),
            response({}),
            response({
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"input_tokens": 8, "output_tokens": 2},
            }),
        )
        on_usage, before_attempt, on_recovery = (Mock() for _ in range(3))
        with patch("workbench.adapters._HttpExchange.opener", return_value=opener):
            with patch("workbench.adapters.time.sleep") as sleep:
                result = AdapterRegistry().invoke(
                    HTTP_CARD, "private prompt", **OPTIONS, before_attempt=before_attempt,
                    on_usage=on_usage, on_recovery=on_recovery,
                )
        calls = [call.args[0] for call in opener.open.call_args_list]
        self.assertEqual([call.get_method() for call in calls], ["POST", "GET", "GET", "POST", "GET", "POST"])
        self.assertEqual([call.full_url for call in calls if call.get_method() == "GET"], [
            "https://fixture.invalid/v1/models",
        ] * 3)
        self.assertTrue(all(call.data is None for call in calls if call.get_method() == "GET"))
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [7, 2, 2])
        self.assertEqual(before_attempt.call_count, 3)
        self.assertEqual(result["usage"]["total_tokens"], 13)
        self.assertEqual(result["usage"]["input_tokens"], 11)
        self.assertEqual(on_usage.call_args.args[0], result["usage"])
        self.assertNotIn("private prompt", str(on_recovery.call_args_list))
        self.assertNotIn("fixture-credential", str(on_recovery.call_args_list))

    def test_http_quota_deterministic_json_and_auth_never_retry(self):
        for failure in (
            http_error(429, {"error": {"code": "insufficient_quota"}}),
            http_error(401, {"error": {"message": "network connection reset"}}),
            io.BytesIO(b"{"),
        ):
            with self.subTest(failure=failure):
                opener = Mock()
                opener.open.side_effect = [failure]
                with patch("workbench.adapters._HttpExchange.opener", return_value=opener):
                    with self.assertRaises(RuntimeError):
                        AdapterRegistry().invoke(HTTP_CARD, "prompt", **OPTIONS)
                self.assertEqual(opener.open.call_count, 1)

    def test_ollama_respects_deadline_and_uses_the_tags_probe(self):
        card = {**HTTP_CARD, "provider": "ollama", "base_url": "http://fixture.invalid"}
        opener = Mock()
        opener.open.side_effect = (
            TimeoutError("read idle"),
            response({}),
            response({"message": {"content": "ok"}, "prompt_eval_count": 3, "eval_count": 5}),
        )
        with patch("workbench.adapters._HttpExchange.opener", return_value=opener):
            with patch("workbench.adapters.time.monotonic", return_value=100):
                with patch("workbench.adapters.time.sleep"):
                    result = AdapterRegistry().invoke(card, "prompt", **OPTIONS, deadline=106)
        self.assertEqual(result["usage"], {"prompt_eval_count": 3, "eval_count": 5})
        calls = opener.open.call_args_list
        self.assertEqual([call.kwargs["timeout"] for call in calls], [6, 3, 6])
        self.assertEqual(calls[1].args[0].full_url, "http://fixture.invalid/api/tags")

    def test_retry_after_cannot_extend_absolute_deadline_or_attempt_cap(self):
        for max_attempts in (1, None):
            with self.subTest(max_attempts=max_attempts):
                opener = Mock()
                opener.open.side_effect = http_error(429, {"usage": {"prompt_tokens": 3}}, retry_after=60)
                with patch("workbench.adapters._HttpExchange.opener", return_value=opener):
                    with patch("workbench.adapters.time.monotonic", return_value=100):
                        with patch("workbench.adapters.time.sleep") as sleep:
                            with self.assertRaises(RuntimeError) as failed:
                                AdapterRegistry().invoke(
                                    HTTP_CARD, "prompt", **OPTIONS, deadline=106, max_attempts=max_attempts,
                                )
                self.assertEqual(opener.open.call_count, 1)
                self.assertEqual(opener.open.call_args.kwargs["timeout"], 6)
                self.assertEqual(failed.exception.usage, {"prompt_tokens": 3})
                sleep.assert_not_called()

    def test_cli_uses_only_its_explicit_probe_endpoint(self):
        card = {**AGY_CARD, "base_url": "https://fixture.invalid/health", "api_key": "fixture-credential"}
        runner = Mock(side_effect=[(1, "", "ENOTFOUND"), (0, json.dumps({"response": "ok"}), "")])
        opener = Mock()
        opener.open.side_effect = (http_error(503), http_error(401))
        with patch("workbench.adapters._HttpExchange.opener", return_value=opener):
            with patch("workbench.adapters.time.sleep") as sleep:
                AdapterRegistry(process_runner=runner).invoke(
                    card, "prompt", **OPTIONS, resume_conversation_id="known-plan",
                )
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [2, 4])
        self.assertEqual(runner.call_count, 2)
        for call in runner.call_args_list:
            argv = call.kwargs["command"]
            self.assertEqual(argv[argv.index("--resume") + 1], "known-plan")
        for call in opener.open.call_args_list:
            request = call.args[0]
            self.assertEqual(request.get_method(), "HEAD")
            self.assertEqual(request.full_url, card["base_url"])
            self.assertIsNone(request.get_header("Authorization"))
            self.assertIsNone(request.data)

    def test_agy_deterministic_status_with_network_keywords_does_not_retry(self):
        failed = {"status": "error", "error": {"code": 400, "message": "network connection reset is invalid"}}
        runner = Mock(return_value=(0, json.dumps(failed), ""))
        with self.assertRaisesRegex(ValueError, "network connection reset"):
            AdapterRegistry(process_runner=runner).invoke(AGY_CARD, "prompt", **OPTIONS)
        self.assertEqual(runner.call_count, 1)

    def test_agy_write_mode_never_replays_or_resumes(self):
        runner = Mock(return_value=(1, "", "HTTP 503 Service Unavailable"))
        with self.assertRaisesRegex(ValueError, "503"):
            AdapterRegistry(process_runner=runner).invoke(
                {**AGY_CARD, "agy_mode": "accept-edits"}, "prompt", **OPTIONS,
                resume_conversation_id="known-plan",
            )
        self.assertEqual(runner.call_count, 1)
        self.assertNotIn("--resume", runner.call_args.kwargs["command"])

    def test_codex_reconnect_recovers_in_original_ephemeral_process(self):
        events = jsonl(
            {"type": "thread.started", "thread_id": "fixture"},
            {"type": "error", "message": "Reconnecting... 1/5 (stream disconnected before completion)"},
            {"type": "turn.updated", "usage": {"input_tokens": 8}},
        ) + codex_result()
        popen = Mock(return_value=_Process(events))
        recovery, usage = Mock(), Mock()
        with patch("workbench.adapters.subprocess.Popen", popen):
            result = AdapterRegistry().invoke(CODEX_CARD, "prompt", **OPTIONS, on_recovery=recovery, on_usage=usage)
        self.assertEqual(popen.call_count, 1)
        self.assertIn("--ephemeral", popen.call_args.args[0])
        self.assertNotIn("resume", popen.call_args.args[0])
        self.assertEqual(result["usage"], {"input_tokens": 8, "output_tokens": 2})
        self.assertEqual(usage.call_count, 2)
        self.assertEqual([call.args[0]["event"] for call in recovery.call_args_list], [
            "attempt_started", "reconnect_wait", "recovered",
        ])

    def test_codex_terminal_stderr_takes_precedence_over_reconnect(self):
        failed = jsonl(
            {"type": "turn.updated", "usage": {"input_tokens": 3}},
            {"type": "turn.failed", "error": {"message": "stream disconnected"}},
        )
        stderr = "HTTP 401 authentication failed\nReconnecting... 1/5\n"
        for returncode in (0, 1):
            with self.subTest(returncode=returncode):
                runner = Mock(return_value=(returncode, failed, stderr))
                with self.assertRaisesRegex((ValueError, RuntimeError), "HTTP 401") as failure:
                    AdapterRegistry(process_runner=runner).invoke(CODEX_CARD, "prompt", **OPTIONS)
                self.assertEqual(runner.call_count, 1)
                self.assertEqual(failure.exception.usage, {"input_tokens": 3})

    def test_codex_terminal_stderr_clears_a_live_reconnect(self):
        failure, recovery = self.run_codex_timeline([
            ("stderr", "Reconnecting... 1/5\n"),
            ("stderr", jsonl({"type": "error", "error": {"code": 403, "message": "Access denied"}})),
            RECONNECT_GRACE_S + 1,
            CODEX_TEST_TIMEOUT_S - RECONNECT_GRACE_S - 2,
        ], reason="deadline")
        self.assertIsNone(failure.idle_s)
        self.assertEqual([event["event"] for event in recovery], [
            "attempt_started", "reconnect_wait", "attempt_failed", "exhausted",
        ])

    def test_codex_reconnect_waits_through_seconds_45_to_89(self):
        reconnect = ("stderr", "Reconnecting... 1/5 (stream disconnected)\n")
        for delay in (60, RECONNECT_GRACE_S - 1):
            with self.subTest(delay=delay):
                self.run_codex_timeline([reconnect, delay])
        failure, _ = self.run_codex_timeline([reconnect, RECONNECT_GRACE_S], reason="reconnect_stalled")
        self.assertEqual(failure.idle_s, RECONNECT_GRACE_S)

    def test_codex_only_restarts_after_confirmed_cleanup_and_never_replays_writes(self):
        codex_probed = {**CODEX_CARD, "base_url": "https://fixture.invalid/health"}
        for confirmed, sandbox, restart in (
            (True, "read-only", True),
            (False, "read-only", False),
            (True, "workspace-write", False),
        ):
            with self.subTest(confirmed=confirmed, sandbox=sandbox):
                initial = _Process(
                    jsonl({"type": "turn.updated", "usage": {"input_tokens": 3}}),
                    "Reconnecting... 1/5 (stream disconnected before completion)\n", stall=True,
                )
                popen = Mock(side_effect=[initial, _Process(codex_result())])
                opener = Mock()
                opener.open.return_value = response({})

                def stop(proc, deadline):
                    proc.stop()
                    return confirmed

                with patch("workbench.adapters.subprocess.Popen", popen):
                    with patch("workbench.adapters._kill_process_tree", side_effect=stop):
                        with patch("workbench.adapters._HttpExchange.opener", return_value=opener):
                            with patch("workbench.adapters._CODEX_RECONNECT_GRACE_S", 0.02):
                                with patch("workbench.adapters.time.sleep"):
                                    args = {**OPTIONS, "sandbox_mode": sandbox}
                                    if restart:
                                        result = AdapterRegistry().invoke(codex_probed, "prompt", **args)
                                        self.assertEqual(result["usage"]["total_tokens"], 13)
                                    else:
                                        with self.assertRaises(subprocess.TimeoutExpired) as failed:
                                            AdapterRegistry().invoke(codex_probed, "prompt", **args)
                                        self.assertEqual(failed.exception.usage, {"input_tokens": 3})
                                        self.assertEqual(failed.exception.reason, "reconnect_stalled")
                                        self.assertIs(failed.exception.safe_restart, confirmed)
                self.assertEqual(popen.call_count, 2 if restart else 1)
                self.assertEqual(opener.open.call_count, 1 if restart else 0)

    def test_codex_writable_override_and_started_mcp_tool_prevent_replay(self):
        failed = jsonl({"type": "turn.failed", "error": {"message": "stream disconnected"}})
        for card, prefix in (
            ({**CODEX_CARD, "extra_cli_config": ['sandbox_mode="workspace-write"']}, ""),
            (CODEX_CARD, jsonl({"type": "item.started", "item": {"type": "mcp_tool_call"}})),
        ):
            with self.subTest(card=card, prefix=prefix):
                runner = Mock(return_value=(0, prefix + failed, ""))
                with self.assertRaisesRegex(ValueError, "stream disconnected"):
                    AdapterRegistry(process_runner=runner).invoke(card, "prompt", **OPTIONS)
                self.assertEqual(runner.call_count, 1)

    def test_codex_thinking_and_tool_idle_thresholds(self):
        for start, reason, idle_s in (
            ({"type": "turn.started"}, "thinking_stalled", THINKING_IDLE_S),
            ({"type": "item.started", "item": {"type": "command_execution", "id": "tool"}},
             "tool_stalled", TOOL_IDLE_S),
        ):
            with self.subTest(reason=reason):
                event = ("stdout", jsonl(start))
                self.run_codex_timeline([event, idle_s - 1])
                failure, _ = self.run_codex_timeline([event, idle_s], reason=reason)
                self.assertEqual(failure.idle_s, idle_s)

    def test_codex_growing_usage_after_reconnect_counts_as_progress(self):
        gap = 35
        usage = Mock()
        _, recovery = self.run_codex_timeline([
            ("stderr", "Reconnecting... 1/5 (stream disconnected)\n"),
            gap,
            ("stdout", jsonl({"type": "turn.updated", "usage": {"output_tokens": 10}})),
            gap,
            ("stdout", jsonl({"type": "turn.updated", "usage": {"output_tokens": 20}})),
            RECONNECT_GRACE_S - 2 * gap + 1,
            ("stdout", jsonl({"type": "turn.updated", "usage": {"output_tokens": 30}})),
        ], on_usage=usage)
        self.assertEqual([entry.args[0]["output_tokens"] for entry in usage.call_args_list[:3]], [10, 20, 30])
        self.assertEqual([event["event"] for event in recovery], [
            "attempt_started", "reconnect_wait", "recovered",
        ])

    def test_codex_growing_usage_resets_thinking_idle_timer(self):
        self.run_codex_timeline([
            ("stdout", jsonl({"type": "turn.started"})),
            THINKING_IDLE_S - 30,
            ("stdout", jsonl({"type": "turn.updated", "usage": {"reasoning_tokens": 10}})),
            31,
        ])

    def test_codex_natural_error_exit_terminates_surviving_child_before_restart(self):
        if sys.platform != "win32":
            self.skipTest("Windows job cleanup check")
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = Path(tmp) / "child.pid"
            child_script = f"import time, pathlib; pathlib.Path(r'{pid_file}').write_text(str(__import__('os').getpid())); time.sleep(30)"
            parent_script = (
                "import subprocess, sys, time; "
                f"subprocess.Popen([sys.executable, '-I', '-B', '-c', {child_script!r}], "
                "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
                f"end = time.monotonic() + 5\n"
                f"while not __import__('pathlib').Path(r'{pid_file}').exists() and time.monotonic() < end: time.sleep(0.05)\n"
                "sys.stderr.write('stream disconnected\\n'); sys.exit(1)"
            )
            card = {
                "provider": "codex_cli",
                "model_id": "fixture",
                "executable": sys.executable,
                "base_url": "https://fixture.invalid/health",
            }
            calls = []
            real_popen = subprocess.Popen

            def fake_popen(argv, **kwargs):
                calls.append(len(calls) + 1)
                if len(calls) == 1:
                    return real_popen([sys.executable, "-I", "-B", "-c", parent_script], **kwargs)
                child_pid = int(pid_file.read_text().strip())
                # Verify the first attempt's surviving child was already terminated before attempt 2 launches.
                probe_proc = real_popen(
                    ["tasklist", "/FI", f"PID eq {child_pid}", "/NH"],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                probe_out_bytes, _ = probe_proc.communicate(timeout=5)
                probe_out = probe_out_bytes.decode("utf-8", errors="replace")
                self.assertNotIn(str(child_pid), probe_out)
                ok_script = f"import sys; sys.stdout.write({codex_result()!r})"
                return real_popen([sys.executable, "-I", "-B", "-c", ok_script], **kwargs)

            opener = Mock()
            opener.open.return_value = response({})
            with (
                patch("workbench.adapters.subprocess.Popen", side_effect=fake_popen),
                patch("workbench.adapters._HttpExchange.opener", return_value=opener),
                patch("workbench.adapters.time.sleep"),
            ):
                result = AdapterRegistry().invoke(card, "prompt", **OPTIONS)
            self.assertEqual(result["output_text"], "ok")
            self.assertEqual(len(calls), 2)

    def test_deterministic_errors_plaintext_quota_structured_503_and_unverified_cli_endpoint(self):
        # 1. Plaintext HTTP 429 "Quota exhausted" must NOT retry.
        opener = Mock()
        opener.open.side_effect = [
            HTTPError("https://fixture.invalid", 429, "Too Many Requests", Message(), io.BytesIO(b"Quota exhausted")),
        ]
        with patch("workbench.adapters._HttpExchange.opener", return_value=opener):
            with self.assertRaisesRegex(RuntimeError, "quota"):
                AdapterRegistry().invoke(HTTP_CARD, "prompt", **OPTIONS)
        self.assertEqual(opener.open.call_count, 1)

        # 2. AGY INVALID_ARGUMENT with network words must NOT retry.
        agy_bad = {"status": "error", "error": {"code": "INVALID_ARGUMENT", "message": "connection reset invalid parameter"}}
        runner = Mock(return_value=(1, json.dumps(agy_bad), ""))
        with self.assertRaises(RuntimeError):
            AdapterRegistry(process_runner=runner).invoke(AGY_CARD, "prompt", **OPTIONS)
        self.assertEqual(runner.call_count, 1)

        # 3. Codex prompt/context budget or invalid argument with network words must NOT retry.
        codex_bad = jsonl(
            {"type": "turn.failed", "error": {"code": "context_length_exceeded", "message": "maximum context length; stream disconnected"}},
        )
        runner = Mock(return_value=(1, codex_bad, ""))
        with self.assertRaises(RuntimeError):
            AdapterRegistry(process_runner=runner).invoke(
                {**CODEX_CARD, "base_url": "https://fixture.invalid/health"}, "prompt", **OPTIONS,
            )
        self.assertEqual(runner.call_count, 1)

        # 4. Codex structured 503 triggers recovery when explicit probe endpoint is verified.
        codex_503 = jsonl({"type": "turn.failed", "error": {"code": 503, "message": "upstream unavailable"}})
        runner = Mock(side_effect=[(1, codex_503, ""), (0, codex_result(), "")])
        opener = Mock()
        opener.open.return_value = response({})
        with patch("workbench.adapters._HttpExchange.opener", return_value=opener), patch("workbench.adapters.time.sleep"):
            res = AdapterRegistry(process_runner=runner).invoke(
                {**CODEX_CARD, "base_url": "https://fixture.invalid/health"}, "prompt", **OPTIONS,
            )
        self.assertEqual(res["output_text"], "ok")
        self.assertEqual(runner.call_count, 2)

        # 5. CLI without explicit verifiable base_url stops blind retry on sustained network outage.
        for card, err_out in (
            (CODEX_CARD, (1, "", "connection reset")),
            (AGY_CARD, (1, "", "ENOTFOUND")),
        ):
            with self.subTest(provider=card["provider"]):
                runner = Mock(return_value=err_out)
                with self.assertRaises((ValueError, RuntimeError)):
                    AdapterRegistry(process_runner=runner).invoke(card, "prompt", **OPTIONS)
                self.assertEqual(runner.call_count, 1)

    def test_agy_reuses_valid_session_id_from_503_failure_on_read_only_retry(self):
        err_payload = json.dumps({
            "status": "error", "session_id": "conv-503-abc",
            "error": {"code": 503, "message": "503 Service Unavailable"},
        })
        ok_payload = json.dumps({"response": "ok", "session_id": "conv-503-abc"})
        runner = Mock(side_effect=[(1, err_payload, ""), (0, ok_payload, "")])
        with patch("workbench.adapters.time.sleep"):
            result = AdapterRegistry(process_runner=runner).invoke(AGY_CARD, "prompt", **OPTIONS)
        self.assertEqual(result["output_text"], "ok")
        self.assertEqual(runner.call_count, 2)
        second_argv = runner.call_args_list[1].kwargs["command"]
        self.assertIn("--resume", second_argv)
        self.assertEqual(second_argv[second_argv.index("--resume") + 1], "conv-503-abc")

    def test_cross_attempt_usage_keeps_normalized_total_when_final_attempt_omits_usage(self):
        for final_outcome in (
            response({"choices": [{"message": {"content": "ok"}}]}),
            http_error(400, {"error": {"message": "bad request"}}),
        ):
            with self.subTest(succeeds=not isinstance(final_outcome, Exception)):
                opener = Mock()
                opener.open.side_effect = (
                    http_error(503, {"usage": {"total_tokens": 10}}),
                    response({}),
                    http_error(503, {"usage": {"input_tokens": 5}}),
                    response({}),
                    final_outcome,
                )
                on_usage = Mock()
                with patch("workbench.adapters._HttpExchange.opener", return_value=opener), patch("workbench.adapters.time.sleep"):
                    if isinstance(final_outcome, Exception):
                        with self.assertRaises(RuntimeError) as failed:
                            AdapterRegistry().invoke(HTTP_CARD, "prompt", **OPTIONS, on_usage=on_usage)
                        self.assertEqual(failed.exception.usage["total_tokens"], 15)
                    else:
                        result = AdapterRegistry().invoke(HTTP_CARD, "prompt", **OPTIONS, on_usage=on_usage)
                        self.assertEqual(result["usage"]["total_tokens"], 15)
                self.assertEqual(on_usage.call_args.args[0]["total_tokens"], 15)

    def test_codex_process_pipes_stalled_reports_cleanup_threshold_in_v2_and_v3(self):
        from workbench.executor import _error_message as v2_error_message
        from workbench.telemetry import sanitize_error_text

        class _ExitedPipeProcess(_Process):
            def poll(self):
                return 0

        proc = _ExitedPipeProcess("", stall=True)
        clock = [0.0]

        def advance_get(self_q, timeout=None):
            if timeout:
                clock[0] += timeout
            raise Empty()

        with (
            patch("workbench.adapters.subprocess.Popen", return_value=proc),
            patch("workbench.adapters._kill_process_tree", side_effect=lambda p, _d: (p.stop(), True)[1]),
            patch("workbench.adapters.time.monotonic", side_effect=lambda: clock[0]),
            patch("workbench.adapters.Queue.get", advance_get),
            patch("workbench.adapters._PROCESS_CLEANUP_S", 1),
        ):
            with self.assertRaises(subprocess.TimeoutExpired) as failed:
                AdapterRegistry().invoke(CODEX_CARD, "prompt", **{**OPTIONS, "timeout_s": 1500})
        exc = failed.exception
        self.assertEqual(exc.reason, "process_pipes_stalled")
        self.assertEqual(exc.idle_s, 1)
        self.assertIn("process_pipes_stalled after 1s idle", str(exc))
        self.assertIn("process_pipes_stalled after 1s idle", v2_error_message(exc))
        self.assertIn("process_pipes_stalled after 1s idle", sanitize_error_text(str(exc)))

    def test_codex_websocket_fallback_notice_does_not_discard_completed_turn(self):
        from workbench.adapters import _CodexTransientError, parse_codex_stdout

        notice = "Falling back from WebSockets to HTTPS transport. workspace routing discovery failed"
        completed_stream = "".join((
            jsonl({"type": "thread.started", "thread_id": "t-ws"}),
            jsonl({"type": "item.completed", "item": {"type": "error", "message": notice}}),
            jsonl({"type": "error", "message": notice}),
            jsonl({"type": "item.completed", "item": {"type": "agent_message", "text": "Review complete."}}),
            jsonl({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}),
        ))
        parsed = parse_codex_stdout(completed_stream)
        self.assertEqual(parsed["output_text"], "Review complete.")
        self.assertEqual(parsed["usage"], {"input_tokens": 10, "output_tokens": 5})

        incomplete_stream = "".join((
            jsonl({"type": "thread.started", "thread_id": "t-ws"}),
            jsonl({"type": "error", "message": notice}),
        ))
        with self.assertRaises(_CodexTransientError):
            parse_codex_stdout(incomplete_stream)

        terminal_stream = "".join((
            jsonl({"type": "error", "error": {"code": 403, "message": "Access denied"}}),
            jsonl({"type": "item.completed", "item": {"type": "agent_message", "text": "Should not pass"}}),
            jsonl({"type": "turn.completed"}),
        ))
        with self.assertRaisesRegex(ValueError, "Access denied"):
            parse_codex_stdout(terminal_stream)


if __name__ == "__main__":
    unittest.main()
