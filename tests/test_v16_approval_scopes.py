from contextlib import contextmanager
import json
import tomllib
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

import uvicorn

from desktop.approval_settings import save as save_console_approval_settings
from desktop_smoke import Client, use_fixture_observer
from gemini_computer_use import approval
from gemini_computer_use.approval_settings import ApprovalSettings, SCOPES
from gemini_computer_use.core import Controls
from gemini_computer_use.desktop import Desktop
from gemini_computer_use.full_access import load_settings
from gemini_computer_use.server import create_app
from gemini_computer_use.state import LocalState


def recovery_error(result):
    text = result["content"][0]["text"]
    return json.loads(next(line.removeprefix("Recovery: ") for line in text.splitlines()
                           if line.startswith("Recovery: ")))


@contextmanager
def scope_server(config: str, *, desktop_authorization: dict | None = None):
    with TemporaryDirectory() as temporary, socket.socket() as listener:
        folder = Path(temporary)
        settings_file = folder / "config.toml"
        settings_file.write_text(config, encoding="utf-8")
        state = LocalState(folder)
        state.initialize()
        if desktop_authorization is not None:
            (folder / "desktop-authorization.json").write_text(
                json.dumps(desktop_authorization), encoding="utf-8"
            )
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        assert port != 8001
        controls = Controls(state)
        observer = use_fixture_observer(controls)
        app = create_app(state, controls, port=port)
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 8
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline
                time.sleep(0.02)
            yield Client(port, state.token()), state, observer, settings_file
        finally:
            server.should_exit = True
            thread.join(8)
            controls.shutdown()
            assert not thread.is_alive()


SCOPE_CONFIG = (
    'tool_profile = "gemini_v1_full"\n'
    'enable_clipboard_tools = true\n'
    'approval_mode = "scope_only"\n'
    '[approval_scopes]\n'
    'window_grants = true\n'
    'clipboard_read = false\n'
)


class ApprovalSettingsTests(unittest.TestCase):
    def test_rejects_unknown_modes_scopes_and_nonboolean_selections(self):
        for config in ({"approval_mode": "silent"}, {"approval_scopes": []},
                       {"approval_scopes": {"unknown": True}}, {"approval_scopes": {"shell": 1}}):
            with self.subTest(config=config), self.assertRaises(ValueError):
                ApprovalSettings.from_config(config)

    def test_full_access_settings_accept_and_validate_the_same_scope_table(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "full-access.toml"
            config.write_text('approval_mode = "scope_only"\n[approval_scopes]\nshell = true\n', encoding="utf-8")
            parsed = ApprovalSettings.from_config(load_settings(config, root / "ordinary-state"))
            self.assertTrue(parsed.scope_only)
            self.assertEqual(parsed.scopes, {"shell"})

    def test_console_settings_save_to_backend_config_shape_and_preserve_other_values(self):
        with TemporaryDirectory() as temporary:
            config_path = Path(temporary) / ".state" / "config.toml"
            config_path.parent.mkdir(parents=True)
            config_path.write_text('tool_profile = "gemini_v1_full"\ntrace_mcp_transport = false\n', encoding="utf-8")
            scopes = {name: name == "window_grants" for name in SCOPES}
            save_console_approval_settings(config_path, {"approval_mode": "scope_only", "approval_scopes": scopes})
            saved = tomllib.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["approval_mode"], "scope_only")
            self.assertTrue(saved["approval_scopes"]["window_grants"])
            self.assertFalse(saved["approval_scopes"]["browser"])
            self.assertEqual(saved["tool_profile"], "gemini_v1_full")
            self.assertFalse(saved["trace_mcp_transport"])


class ApprovalScopeMcpTests(unittest.TestCase):
    def assert_scope_denial(self, result):
        self.assertEqual(recovery_error(result), {
            "code": "scope_not_granted", "outcome": "not_executed",
            "next": "local_restart", "retryable": False,
        })

    def test_scope_only_uses_startup_snapshot_and_never_calls_approval_dialog(self):
        with (scope_server(SCOPE_CONFIG) as (client, state, _, settings_file),
              patch.object(approval, "_show_confirmation") as dialog,
              patch("gemini_computer_use.clipboard._read") as clipboard_read):
            self.assertEqual(client.tool("get_status")["approval_mode"], "scope_only")
            grant = client.tool("select_foreground")
            lease = grant["lease"]
            self.assertTrue(lease)
            settings_file.write_text('approval_mode = "interactive"\n'
                                     '[approval_scopes]\nclipboard_read = true\n', encoding="utf-8")
            state.config["approval_mode"] = "interactive"
            state.config["approval_scopes"].update(window_grants=False, clipboard_read=True)
            self.assertTrue(client.tool("list_windows", desktop_session=grant["desktop_session"])["windows"])
            self.assert_scope_denial(client.tool("read_clipboard", denied=True, lease=lease))
            self.assert_scope_denial(client.tool("browser_isolated_start", denied=True,
                                                 desktop_session=grant["desktop_session"]))
            clipboard_read.assert_not_called()
            dialog.assert_not_called()

    def test_scope_only_select_window_explorer_full_mode_bypasses_l3_native_approval(self):
        desktop_authorization = {
            "mode": "duration", "minutes": 30, "revision": "scope-l3-test",
            "permission_mode": "full", "bundled_actions": [],
        }
        observed_risks = []
        original_approval = Desktop._approve_application
        def record_risk(desktop, action, target, details, risk="L2", *, scope="window_grants"):
            observed_risks.append(risk)
            return original_approval(desktop, action, target, details, risk, scope=scope)
        with (scope_server(SCOPE_CONFIG, desktop_authorization=desktop_authorization) as (client, _, observer, _),
              patch.object(Desktop, "_approve_application", new=record_risk),
              patch("gemini_computer_use.desktop.confirm_application", wraps=approval.confirm_application) as application_prompt,
              patch.object(approval, "_show_confirmation") as dialog):
            observer.editor.update(process="explorer.exe", class_name="CabinetWClass", title="File Explorer")
            windows = client.tool("list_windows")["windows"]
            explorer = next(window for window in windows if window["process"] == "explorer.exe")
            selected = client.tool("select_window", window=explorer["window"])
            self.assertEqual(observed_risks, ["L3"])
            self.assertEqual(selected["process"], "explorer.exe")
            self.assertTrue(selected["lease"])
            application_prompt.assert_not_called()
            dialog.assert_not_called()

    def test_scope_only_window_grant_does_not_authorize_destructive_click(self):
        with (scope_server(SCOPE_CONFIG) as (client, _, observer, _),
              patch.object(approval, "_show_confirmation") as dialog,
              patch("gemini_computer_use.desktop.send_input") as send):
            lease = client.tool("select_foreground")["lease"]
            observer.point_path = [{"name": "Delete file", "control_type": "Button", "runtime_id": [101]}]
            image_result = client.tool("observe_screen", lease=lease)
            observation = json.loads(image_result["content"][0]["text"])["observation"]
            self.assert_scope_denial(client.tool("click", denied=True, lease=lease, observation=observation, x=8, y=8))
            send.assert_not_called()
            dialog.assert_not_called()

    def test_delete_scope_does_not_authorize_sending(self):
        config = SCOPE_CONFIG + "destructive_delete = true\n"
        with (scope_server(config) as (client, _, observer, _),
              patch.object(approval, "_show_confirmation") as dialog,
              patch("gemini_computer_use.desktop.send_input") as send):
            lease = client.tool("select_foreground")["lease"]
            observer.point_path = [{"name": "Send message", "control_type": "Button", "runtime_id": [101]}]
            image_result = client.tool("observe_screen", lease=lease)
            observation = json.loads(image_result["content"][0]["text"])["observation"]
            result = client.tool("click", denied=True, lease=lease, observation=observation, x=8, y=8)
            self.assert_scope_denial(result)
            self.assertIn("sensitive_actions", result["content"][0]["text"])
            send.assert_not_called()
            dialog.assert_not_called()

    def test_interactive_default_still_calls_native_approval_boundary(self):
        config = 'tool_profile = "gemini_v1_full"\n'
        with scope_server(config) as (client, _, _, _), patch.object(approval, "_show_confirmation", return_value=100) as dialog:
            self.assertEqual(client.tool("get_status")["approval_mode"], "interactive")
            self.assertTrue(client.tool("select_foreground")["lease"])
            dialog.assert_called_once()


if __name__ == "__main__":
    unittest.main()
