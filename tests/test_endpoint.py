import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from gemini_computer_use import __main__ as launcher
from gemini_computer_use.endpoint import ENDPOINT, load_endpoint


class EndpointTests(unittest.TestCase):
    def test_one_ipv4_listener_and_v2_forward_share_the_canonical_endpoint(self):
        self.assertEqual(ENDPOINT.loopback, ("127.0.0.1", 8001))
        self.assertEqual(ENDPOINT.forward, "127.0.0.1:18001:127.0.0.1:8001")
        self.assertEqual(ENDPOINT.local_url, "http://127.0.0.1:8001/mcp")

    def test_endpoint_configuration_rejects_non_loopback_or_ambiguous_ports(self):
        valid = {
            "bind_host": "127.0.0.1", "bind_port": 8001,
            "tunnel_host": "127.0.0.1", "tunnel_port": 18001, "path": "/mcp",
        }
        with TemporaryDirectory() as temporary:
            config = Path(temporary) / "mcp-endpoint.json"
            for key, value in (("bind_host", "0.0.0.0"), ("bind_host", "localhost"),
                               ("tunnel_host", "::1"), ("tunnel_port", 8001), ("path", "/other")):
                candidate = dict(valid)
                candidate[key] = value
                config.write_text(json.dumps(candidate), encoding="utf-8")
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    load_endpoint(config)

    def test_full_access_environment_is_explicit_and_invalid_values_fail_safe(self):
        with patch.object(launcher.os, "environ", {"GEMINI_MCP_ACCESS_MODE": "full"}):
            self.assertEqual(launcher.default_access_mode(), "full")
        with patch.object(launcher.os, "environ", {"GEMINI_MCP_ACCESS_MODE": "FULL"}):
            self.assertEqual(launcher.default_access_mode(), "full")
        for value in ("", "unsafe"):
            with patch.object(launcher.os, "environ", {"GEMINI_MCP_ACCESS_MODE": value}):
                self.assertEqual(launcher.default_access_mode(), "safe")
        with patch.object(launcher.os, "environ", {}):
            self.assertEqual(launcher.default_access_mode(), "safe")

    def test_cli_mode_override_dispatches_full_access_without_a_port_argument(self):
        with (patch.object(launcher, "enable_per_monitor_dpi"),
              patch.object(launcher, "serve_full_access", return_value=0) as start_full,
              patch.object(launcher.sys, "argv", ["gemini_computer_use", "serve", "--access-mode", "full"]),
              patch.object(launcher.os, "environ", {"GEMINI_MCP_ACCESS_MODE": "safe"})):
            self.assertEqual(launcher.main(), 0)
            start_full.assert_called_once_with(None)
