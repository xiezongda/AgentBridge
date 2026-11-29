"""Exercise recovery with simulated clocks, HTTP responses, and CLI processes."""

import io
import json
import subprocess
import sys
import threading
import unittest
from email.message import Message
from pathlib import Path
from queue import Empty
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from workbench.adapters import AdapterRegistry


HTTP_CARD = {
    "provider": "openai_compat",
    "model_id": "fixture",
    "base_url": "https://fixture.invalid/v1",
    "api_key": "fixture-credential",
}
CODEX_CARD = {"provider": "codex_cli", "model_id": "fixture", "executable": "codex"}
AGY_CARD = {"provider": "agy_cli", "model_id": "fixture", "executable": "agy"}
OPTIONS = {"effort": "high", "timeout_s": 90, "sandbox_mode": "read-only"}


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
        clock = 100
        proc = _Process("", stall=True)
        events = iter([
            ("stderr", "Reconnecting... 1/5\n"),
            ("stderr", jsonl({"type": "error", "error": {"code": 403, "message": "Access denied"}})),
            None,  # After the reconnect grace period.
            None,  # After the node deadline.
            ("stdout", None),
        ])

        def get_line(timeout):
            nonlocal clock
            value = next(events)
            if value is None:
                clock += 50
                raise Empty
            return value

        with (
            patch("workbench.adapters.subprocess.Popen", return_value=proc) as popen,
            patch("workbench.adapters._kill_process_tree", return_value=True) as stop,
            patch("workbench.adapters.threading.Thread"),
            patch("workbench.adapters.time.monotonic", side_effect=lambda: clock),
            patch("workbench.adapters.Queue") as queue,
        ):
            queue.return_value.get.side_effect = get_line
            with self.assertRaises(subprocess.TimeoutExpired) as failure:
                AdapterRegistry().invoke(CODEX_CARD, "prompt", **OPTIONS)
        self.assertEqual(failure.exception.reason, "deadline")
        self.assertEqual(popen.call_count, 1)
        self.assertEqual(stop.call_count, 1)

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
                self.assertEqual(popen.call_count, 2 if restart else 1)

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

    def test_codex_allows_silent_reasoning_and_long_healthy_tools(self):
        for start, quiet_for in (
            ({"type": "turn.started"}, 290),
            ({"type": "item.started", "item": {"type": "command_execution", "id": "tool"}}, 590),
        ):
            with self.subTest(start=start):
                clock = 100
                proc = _Process("", stall=True)
                popen = Mock(return_value=proc)
                events = iter([
                    ("stdout", jsonl(start)),
                    None,
                    *[("stdout", line) for line in codex_result().splitlines(keepends=True)],
                    ("stdout", None),
                    ("stderr", None),
                ])

                def get_line(timeout):
                    nonlocal clock
                    value = next(events)
                    if value is None:
                        clock += quiet_for
                        raise Empty
                    if value == ("stderr", None):
                        proc.returncode = 0
                    return value

                with patch("workbench.adapters.subprocess.Popen", popen):
                    with patch("workbench.adapters.threading.Thread"):
                        with patch("workbench.adapters.time.monotonic", side_effect=lambda: clock):
                            with patch("workbench.adapters.Queue") as queue:
                                queue.return_value.get.side_effect = get_line
                                result = AdapterRegistry().invoke(
                                    CODEX_CARD, "prompt", **{**OPTIONS, "timeout_s": 900},
                                )
                self.assertEqual(result["output_text"], "ok")
                self.assertEqual(popen.call_count, 1)

    def test_codex_growing_usage_after_reconnect_counts_as_progress(self):
        clock = 100
        proc = _Process("", stall=True)
        popen = Mock(return_value=proc)
        events = iter([
            ("stderr", "Reconnecting... 1/5 (stream disconnected)\n"),
            ("advance", 20),
            ("stdout", jsonl({"type": "turn.updated", "usage": {"output_tokens": 10}})),
            ("advance", 20),
            ("stdout", jsonl({"type": "turn.updated", "usage": {"output_tokens": 20}})),
            ("advance", 6),
            ("stdout", jsonl({"type": "turn.updated", "usage": {"output_tokens": 30}})),
            *[("stdout", line) for line in codex_result().splitlines(keepends=True)],
            ("stdout", None),
            ("stderr", None),
        ])

        def get_line(timeout):
            nonlocal clock
            value = next(events)
            if value[0] == "advance":
                clock += value[1]
                raise Empty
            if value == ("stderr", None):
                proc.returncode = 0
            return value

        with (
            patch("workbench.adapters.subprocess.Popen", popen),
            patch("workbench.adapters.threading.Thread"),
            patch("workbench.adapters.time.monotonic", side_effect=lambda: clock),
            patch("workbench.adapters.Queue") as queue,
        ):
            queue.return_value.get.side_effect = get_line
            result = AdapterRegistry().invoke(CODEX_CARD, "prompt", **{**OPTIONS, "timeout_s": 300})
        self.assertEqual(result["output_text"], "ok")
        self.assertEqual(popen.call_count, 1)

    def test_codex_natural_error_exit_terminates_surviving_child_before_restart(self):
        if sys.platform != "win32":
            self.skipTest("Windows job cleanup check")
        import os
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
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                probe_out, _ = probe_proc.communicate(timeout=5)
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


if __name__ == "__main__":
    unittest.main()
