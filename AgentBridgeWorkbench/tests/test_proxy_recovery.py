"""Protected CLI recovery with a disposable database, a fake clock and no network."""

from contextlib import closing
import json
from pathlib import Path
from queue import Empty
from threading import Thread
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from test_adapter_recovery import AGY_CARD, CODEX_CARD, OPTIONS, _Process, codex_result, jsonl
from workbench.adapters import AdapterRegistry
from workbench.network_recovery import load_settings, route_scope, save_settings
from workbench.server import create_server
from workbench.proxy_route import RouteUnavailable
from workbench.storage import WorkbenchStore


UNREACHABLE = (1, "", "connection timed out")
STOPPED = (RuntimeError, ValueError, ConnectionError, TimeoutError, subprocess.TimeoutExpired)


class ProxyRecoveryTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.store = self.enterContext(closing(WorkbenchStore(root / "workbench.sqlite3")))
        self.route = SimpleNamespace(proxy_url="http://127.0.0.1:7890", automatic=False, node="original")
        self.snapshot = self.enterContext(patch("workbench.proxy_route.snapshot", return_value=self.route))
        self.probe = self.enterContext(patch("workbench.network_recovery.probe", return_value=True))
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError("Unexpected network call")))
        self.configure(5)
        self.now = 100.0
        self.enterContext(patch("time.monotonic", side_effect=lambda: self.now))
        self.enterContext(patch("time.sleep", side_effect=self.advance))

    def configure(self, seconds):
        save_settings(self.store, {"enabled": True, "wait_s": seconds})

    def advance(self, seconds):
        self.assertGreaterEqual(seconds, 0)
        self.now += seconds

    def invoke(self, card, runner, **overrides):
        registry = AdapterRegistry(process_runner=runner, store=self.store)
        return registry.invoke(card, "fixture prompt", **{**OPTIONS, **overrides})

    def test_cli_without_explicit_health_url_recovers_on_original_route(self):
        for card, output in ((AGY_CARD, json.dumps({"response": "ok"})), (CODEX_CARD, codex_result())):
            with self.subTest(provider=card["provider"]):
                self.assertNotIn("base_url", card)
                started = self.now
                self.probe.reset_mock()
                runner = Mock(side_effect=[UNREACHABLE, (0, output, "")])
                result = self.invoke(card, runner)
                self.assertEqual(result["output_text"], "ok")
                self.assertEqual(runner.call_count, 2)
                self.assertEqual(result["recovery"], {"attempts": 2, "status": "recovered"})
                self.assertTrue(self.probe.called)
                self.assertLessEqual(self.now - started, 5)

    def test_repeated_network_failure_has_only_one_replay(self):
        for card in (AGY_CARD, CODEX_CARD):
            with self.subTest(provider=card["provider"]):
                runner = Mock(return_value=UNREACHABLE)
                with self.assertRaises(STOPPED):
                    self.invoke(card, runner)
                self.assertEqual(runner.call_count, 2)

    def test_original_route_is_required_before_first_launch(self):
        self.snapshot.side_effect = RouteUnavailable("代理已关闭")
        runner = Mock()
        with self.assertRaises(STOPPED):
            self.invoke(AGY_CARD, runner)
        runner.assert_not_called()
        self.probe.assert_not_called()

    def test_disabled_or_different_proxy_after_failure_never_replays(self):
        for changed in (RouteUnavailable("无法核对原节点"),
                        SimpleNamespace(proxy_url=self.route.proxy_url, automatic=False, node="other"),
                        SimpleNamespace(proxy_url="http://127.0.0.1:9999", automatic=False, node="original")):
            with self.subTest(changed=changed):
                self.snapshot.side_effect = None
                self.snapshot.return_value = self.route

                def disconnect(*args, **kwargs):
                    if isinstance(changed, Exception):
                        self.snapshot.side_effect = changed
                    else:
                        self.snapshot.return_value = changed
                    return UNREACHABLE

                runner = Mock(side_effect=disconnect)
                with self.assertRaises(STOPPED):
                    self.invoke(CODEX_CARD, runner)
                self.assertEqual(runner.call_count, 1)

    def test_expired_window_and_zero_setting_stop_without_replay(self):
        self.probe.return_value = False
        for seconds in (5, 0):
            with self.subTest(wait_s=seconds):
                self.configure(seconds)
                runner = Mock(return_value=UNREACHABLE)
                started = self.now
                with self.assertRaises(STOPPED):
                    self.invoke(AGY_CARD, runner)
                self.assertEqual(runner.call_count, 1)
                self.assertLessEqual(self.now - started, seconds)

    def test_probe_reply_after_grace_is_too_late_even_if_healthy(self):
        def slow_success(*args, **kwargs):
            self.advance(6)
            return True

        self.probe.side_effect = slow_success
        runner = Mock(return_value=UNREACHABLE)
        with self.assertRaises(STOPPED):
            self.invoke(CODEX_CARD, runner)
        self.assertEqual(runner.call_count, 1)
        self.assertTrue(self.probe.called)

    def test_rate_limit_never_probes_an_unpinned_card_url(self):
        card = {**AGY_CARD, "base_url": "https://fixture.invalid"}
        runner = Mock(side_effect=[(1, "", "HTTP 429 Too Many Requests"), (0, json.dumps({"response": "ok"}), "")])
        with patch("workbench.adapters._http_exchange") as exchange:
            self.assertEqual(self.invoke(card, runner)["output_text"], "ok")
            exchange.assert_not_called()
        self.probe.assert_not_called()
        self.assertEqual(runner.call_count, 2)

    def test_node_and_turn_deadlines_bound_the_wait(self):
        self.probe.return_value = False
        for field in ("timeout_s", "deadline"):
            options = {field: 2 if field == "timeout_s" else self.now + 3}
            with self.subTest(options=options):
                runner = Mock(return_value=UNREACHABLE)
                stop = min(options.get("deadline", float("inf")), self.now + options.get("timeout_s", 90))
                with self.assertRaises(STOPPED):
                    self.invoke(AGY_CARD, runner, **options)
                self.assertEqual(runner.call_count, 1)
                self.assertLessEqual(self.now, stop)

    def test_terminal_errors_and_operations_with_side_effects_do_not_replay(self):
        tool_event = jsonl({"type": "item.started", "item": {"type": "mcp_tool_call"}},
                           {"type": "turn.failed", "error": {"message": "stream disconnected"}})
        for card, response, config in (
            (AGY_CARD, (1, "", "quota exhausted"), {}),
            (CODEX_CARD, (1, "", "HTTP 401 authentication failed\nReconnecting... 1/5\n"), {}),
            (AGY_CARD, UNREACHABLE, {"sandbox_mode": "workspace-write"}),
            (CODEX_CARD, UNREACHABLE, {"sandbox_mode": "workspace-write"}),
            (CODEX_CARD, (1, tool_event, ""), {}),
            (CODEX_CARD, (1, tool_event.replace("mcp_tool_call", "command_execution"), ""), {}),
            (AGY_CARD, UNREACHABLE, {"max_attempts": 1}),
        ):
            with self.subTest(provider=card["provider"], config=config, response=response):
                runner = Mock(return_value=response)
                with self.assertRaises(STOPPED):
                    self.invoke(card, runner, **config)
                self.assertEqual(runner.call_count, 1)

    def test_two_minutes_is_an_exclusive_upper_bound(self):
        self.configure(120)
        for delay in (119, 120):
            with self.subTest(delay=delay):
                start = self.now
                self.probe.side_effect = lambda *args: self.now - start >= delay
                runner = Mock(side_effect=[UNREACHABLE, (0, json.dumps({"response": "ok"}), "")])
                if delay == 119:
                    self.assertEqual(self.invoke(AGY_CARD, runner, timeout_s=300)["output_text"], "ok")
                    self.assertEqual(runner.call_count, 2)
                else:
                    with self.assertRaisesRegex(RuntimeError, "120"):
                        self.invoke(AGY_CARD, runner, timeout_s=300)
                    self.assertEqual(runner.call_count, 1)
                self.assertEqual(self.now - start, delay)

    def test_recovery_must_still_be_valid_at_launch_after_slow_callbacks(self):
        self.configure(120)
        self.probe.side_effect = lambda *args: self.now >= 219
        attempts = Mock()
        def reserve():
            attempts()
            if attempts.call_count == 2:
                self.advance(2)
        runner = Mock(side_effect=[UNREACHABLE, (0, codex_result(), "")])
        with self.assertRaisesRegex(RuntimeError, "120"):
            self.invoke(CODEX_CARD, runner, timeout_s=300, before_attempt=reserve)
        self.assertEqual(runner.call_count, 1)

    def test_one_route_across_steps_until_explicit_resume(self):
        runner = Mock(return_value=(0, codex_result(), ""))
        with route_scope():
            self.invoke(CODEX_CARD, runner)
            self.snapshot.return_value = SimpleNamespace(proxy_url=self.route.proxy_url, automatic=False, node="other")
            with self.assertRaises(RuntimeError):
                self.invoke(CODEX_CARD, runner)
            self.assertEqual(runner.call_count, 1)
        with route_scope():
            self.invoke(CODEX_CARD, runner)
        self.assertEqual(runner.call_count, 2)

    def test_stop_running_agy_if_local_proxy_is_disabled(self):
        proc = Mock()
        def interrupted(timeout):
            self.advance(timeout)
            self.snapshot.side_effect = RouteUnavailable("off")
            raise subprocess.TimeoutExpired("agy", timeout)

        proc.communicate.side_effect = interrupted
        registry = AdapterRegistry(store=self.store)
        with (
            patch("workbench.adapters._start_process", return_value=proc) as launch,
            patch("workbench.adapters._kill_process_tree") as stop,
            patch("workbench.adapters._close_process_job"),
        ):
            with self.assertRaisesRegex(RuntimeError, "off"):
                registry.invoke(AGY_CARD, "prompt", **OPTIONS)
            launch.assert_called_once()
            env = launch.call_args.kwargs["env"]
            for key in ("ALL_PROXY", "HTTP_PROXY", "HTTPS_PROXY"):
                self.assertEqual(env[key], self.route.proxy_url)
            self.assertEqual(env["NO_PROXY"], "127.0.0.1,localhost,::1")
            stop.assert_called_once()
            self.probe.assert_not_called()

    def test_codex_internal_reconnects_share_the_grace_clock(self):
        self.configure(120)
        for delay in (119, 120):
            with self.subTest(delay=delay):
                proc = _Process("", stall=True)
                registry = AdapterRegistry(store=self.store)
                timeline = iter([
                    ("stderr", "Reconnecting... 1/5 (stream disconnected)\n"), 75,
                    ("stdout", jsonl({"type": "turn.started"})),
                    ("stdout", jsonl({"type": "item.completed", "item": {"type": "command_execution"}})),
                    ("stderr", "Reconnecting... 2/5 (stream disconnected)\n"), delay - 75,
                    *(("stdout", line) for line in codex_result().splitlines(keepends=True)),
                    ("stdout", None), ("stderr", None),
                ])
                def get_line(timeout):
                    event = next(timeline)
                    if isinstance(event, int):
                        self.advance(event)
                        raise Empty
                    if event == ("stderr", None):
                        proc.returncode = 0
                    return event

                with (
                    patch.object(registry, "_start_cli_process", return_value=proc) as launch,
                    patch("workbench.adapters.threading.Thread"),
                    patch("workbench.adapters.Queue") as queue,
                    patch("workbench.adapters._kill_process_tree", return_value=True) as stop,
                ):
                    queue.return_value.get.side_effect = get_line
                    opts = {**OPTIONS, "timeout_s": 300}
                    if delay == 119:
                        result = registry.invoke(CODEX_CARD, "prompt", **opts)
                        self.assertEqual(result["output_text"], "ok")
                        stop.assert_not_called()
                    else:
                        with self.assertRaisesRegex(RuntimeError, "120"):
                            registry.invoke(CODEX_CARD, "prompt", **opts)
                        stop.assert_called_once()
                    launch.assert_called_once()
                    self.probe.assert_not_called()


class RecoveryApiTests(unittest.TestCase):
    def test_settings_are_local_validated_and_persistent(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        database = root / "workbench.sqlite3"
        self.enterContext(patch("workbench.proxy_route.snapshot", return_value=SimpleNamespace(automatic=False)))
        with create_server(database, port=0, registry_path=root / "registry.json") as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                origin = "http://127.0.0.1:" + str(server.server_port)
                op = build_opener(ProxyHandler({}))
                def request(data=None, site=origin):
                    req = Request(origin + "/api/network-recovery",
                                  method="GET" if data is None else "PUT",
                                  data=None if data is None else json.dumps(data).encode(),
                                  headers={"Content-Type": "application/json", "Origin": site})
                    with op.open(req, timeout=5) as r:
                        return json.load(r)
                initial = request()
                self.assertEqual((initial["enabled"], initial["wait_s"]), (False, 120))
                self.assertTrue(initial["route"]["available"])
                for body, site, expected in (({"enabled": True, "wait_s": -1}, origin, 400),
                                             (None, "http://invalid.example", 403)):
                    with self.assertRaises(HTTPError) as error:
                        request(body, site)
                    with error.exception:
                        self.assertEqual(error.exception.code, expected)
                self.assertEqual(request(), initial)
                self.assertEqual(request({"enabled": True, "wait_s": 120}), {**initial, "enabled": True})
                self.assertTrue(request()["enabled"])
            finally:
                server.shutdown()
                thread.join()
        with closing(WorkbenchStore(database)) as store:
            self.assertEqual(load_settings(store), {"enabled": True, "wait_s": 120})


if __name__ == "__main__":
    unittest.main()
