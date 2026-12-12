"""No network, controller or user settings are touched by these fixtures."""

from dataclasses import FrozenInstanceError
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from workbench import proxy_route as proxy


PIPE = r"\\.\pipe\verge-mihomo-sidecar-release-" + "a" * 64
CONFIG = {"mode": "rule", "mixed-port": 8713}


def graph(first="Node A", second="Node B"):
    return {"proxies": {
        "GLOBAL": {"type": "Selector", "all": ["Nodes", "Node B"], "now": "Node B"},
        "Nodes": {"type": "Selector", "all": ["Node A", "Node B", "Auto", "DIRECT"], "now": first},
        "Auto": {"type": "URLTest", "all": ["Node A", "Node B"], "now": second},
        "Node A": {"type": "Trojan", "id": "SECRET_A", "alive": True},
        "Node B": {"type": "Socks5", "id": "SECRET_B", "alive": True},
        "DIRECT": {"type": "Direct", "id": "SECRET_DIRECT", "alive": True},
    }}


class RouteTests(unittest.TestCase):
    def test_system_proxy_must_be_on_and_single_loopback(self):
        for address in ("127.0.0.1:8713", "http://localhost:8713"):
            self.assertEqual(proxy._local_proxy(1, address, None), 8713)
        for bad in [(0, "localhost:8713", None), (1, "localhost:8713", "pac"),
                    (1, "localhost:0", None), (1, "example.invalid:8713", None),
                    (1, "user:SECRET@localhost:8713", None), (1, "localhost:65536", None),
                    (1, "http=localhost:8713;https=localhost:8788", None)]:
            with self.assertRaises(proxy.RouteUnavailable) as failure:
                proxy._local_proxy(*bad)
            self.assertNotIn("SECRET", str(failure.exception))

    def test_controller_only_accepts_local_verge_pipe_and_two_exact_paths(self):
        with TemporaryDirectory() as temp, patch.dict(os.environ, APPDATA=temp):
            folder = Path(temp) / "io.github.clash-verge-rev.clash-verge-rev"
            folder.mkdir()
            path = folder / "clash-verge.yaml"
            for value in (PIPE.replace(r"\\.", r"\\other"), PIPE + "/other", PIPE[:-1], r"\\.\pipe\other"):
                path.write_text(f"external-controller-pipe: {value}\n", encoding="utf-8")
                self.assertRaises(proxy.RouteUnavailable, proxy._controller_pipe)
                self.assertRaises(proxy.RouteUnavailable, proxy._read_controller, value, "/configs", 0)
            path.write_text(f"external-controller-pipe: {PIPE}\n", encoding="utf-8")
            self.assertEqual(proxy._controller_pipe(), PIPE)
            self.assertRaises(proxy.RouteUnavailable, proxy._read_controller, PIPE, "/proxies/other", 0)
            self.assertRaises(TimeoutError, proxy._read_controller, PIPE, "/configs", 0)

    def test_snapshot_has_stable_node_identity_but_fresh_health(self):
        a = proxy._selected_route(8713, CONFIG, graph())
        self.assertFalse(a.automatic)
        self.assertTrue(a.alive)
        self.assertEqual(a.proxy_url, "http://127.0.0.1:8713")
        self.assertNotIn("SECRET", repr(a))
        with self.assertRaises(FrozenInstanceError):
            a.alive = False
        data = graph()
        data["proxies"]["Node A"]["alive"] = False
        b = proxy._selected_route(8713, CONFIG, data)
        self.assertEqual(a, b)
        self.assertFalse(b.alive)
        data["proxies"]["Node A"]["id"] = "changed"
        self.assertNotEqual(a, proxy._selected_route(8713, CONFIG, data))
        self.assertNotEqual(a, proxy._selected_route(8713, CONFIG, graph("Node B")))
        self.assertNotEqual(a, proxy._selected_route(8713, dict(CONFIG, mode="global"), graph()))

    def test_automatic_group_is_resolved_to_leaf(self):
        data = graph("Auto")
        for mode in ("URLTest", "Fallback"):
            data["proxies"]["Auto"]["type"] = mode
            data["proxies"]["Auto"]["now"] = "Node A"
            a = proxy._selected_route(8713, CONFIG, data)
            self.assertTrue(a.automatic)
            data["proxies"]["Auto"]["now"] = "Node B"
            self.assertNotEqual(a, proxy._selected_route(8713, CONFIG, data))

    def test_direct_unknown_and_conflicting_states_fail_closed(self):
        self.assertRaises(proxy.RouteUnavailable, proxy._selected_route, 8714, CONFIG, graph())
        self.assertRaises(proxy.RouteUnavailable, proxy._selected_route, 8713, dict(CONFIG, mode="direct"), graph())
        self.assertRaises(proxy.RouteUnavailable, proxy._selected_route, 8713, CONFIG, graph("DIRECT"))
        for kind in ("Direct", "Reject", "LoadBalance", "Unknown"):
            data = graph()
            data["proxies"]["Node A"]["type"] = kind
            self.assertRaises(proxy.RouteUnavailable, proxy._selected_route, 8713, CONFIG, data)
        data = graph("Auto", "Nodes")
        data["proxies"]["Auto"]["all"].append("Nodes")
        self.assertRaises(proxy.RouteUnavailable, proxy._selected_route, 8713, CONFIG, data)
        data = graph()
        data["proxies"]["Other"] = {"type": "Selector"}
        self.assertRaises(proxy.RouteUnavailable, proxy._selected_route, 8713, CONFIG, data)

    def test_read_scope_and_masked_errors(self):
        with patch.object(proxy, "os", SimpleNamespace(name="nt")), \
                patch.object(proxy, "_system_port", return_value=8713) as port, \
                patch.object(proxy, "_controller_pipe", return_value=PIPE), \
                patch.object(proxy, "_read_controller", side_effect=[CONFIG, graph()]) as get:
            self.assertTrue(proxy.snapshot().alive)
            self.assertEqual([c.args[1] for c in get.call_args_list], ["/configs", "/proxies"])
            self.assertEqual(get.call_args_list[0].args[2], get.call_args_list[1].args[2])
            get.side_effect = [CONFIG, graph()]
            port.side_effect = [8713, 8714]
            self.assertRaises(proxy.RouteUnavailable, proxy.snapshot)
            port.side_effect = None
            for err in (PermissionError("SECRET"), TimeoutError("SECRET"), KeyError("SECRET")):
                get.side_effect = err
                with self.assertRaises(proxy.RouteUnavailable) as failure:
                    proxy.snapshot(timeout_s=5)
                self.assertNotIn("SECRET", str(failure.exception))
            get.side_effect = [{}, {}]
            self.assertRaises(proxy.RouteUnavailable, proxy.snapshot)
