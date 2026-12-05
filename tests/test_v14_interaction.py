"""Private MCP checks for the compact profile's native interaction flow."""

import json
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from desktop_smoke import Client, FixtureObserver
from p0_rollback_smoke import stage
from gemini_computer_use.application_policy import load_registered_apps, remember_application
from gemini_computer_use.background_worker import BackgroundError
from gemini_computer_use.batch_control import BatchControl
from gemini_computer_use.local_tools import WorkspaceFiles


class InteractionTests(unittest.TestCase):
    def test_native_click_wait_terminal_ocr_and_lease_expiry(self):
        with TemporaryDirectory() as folder, socket.socket() as listener:
            root = Path(folder)
            fixture = FixtureObserver()
            fixture.edit.update(name="Draft tab", automation_id="", control_type="TabItem", enabled=True)
            app = fixture.application_identity(fixture.editor)
            preferences = root / "desktop-applications.json"
            revision, _ = load_registered_apps(preferences)
            remember_application(preferences, app, previous_revision=revision)
            (root / "policy.json").write_text(json.dumps({
                "version": 1, "local_approval_mode": "policy_auto", "auto_approve_processes": ["Notepad.exe"],
            }), encoding="utf-8")
            listener.bind(("127.0.0.1", 0))
            listener.listen()

            def provider(operation, request, check):
                check()
                self.assertEqual(request["runtime_id"], fixture.edit["runtime_id"])
                if operation == "foreground_describe":
                    return {**fixture.edit, "native": True}
                self.assertEqual(operation, "foreground_click")
                fixture.editor["title"] = "Draft tab - Notepad"
                return {"delivered": True, "method": "Select"}

            def ocr(observer, hwnd, *, region, cancelled):
                self.assertEqual(region, [0, 0, 64, 32])
                return {"words": [{"text": "MCP-OCR-140"}], "coordinate_space": "screen_physical_pixels"}

            with (
                patch.object(FixtureObserver, "ocr_window", ocr, create=True),
                patch.object(BatchControl, "start"),
                patch("desktop_smoke.FixtureObserver", return_value=fixture),
                patch("gemini_computer_use.desktop.request_background", side_effect=provider) as worker,
                patch("gemini_computer_use.desktop.send_input") as send_input,
                patch("gemini_computer_use.desktop.confirm_application") as popup,
                stage(root, listener) as (state, port),
            ):
                client = Client(port, state.token())
                selected = client.tool("select_window", window=client.tool("list_windows")["windows"][0]["window"])
                lease = selected["lease"]
                selector = {"name": "Draft tab", "control_type": "TabItem"}
                result = client.tool("batch_actions", lease=lease, steps=[
                    {"action": "click_element", "selector": selector},
                    {"action": "wait_for", "title_contains": "Draft tab", "settle_ms": 0},
                    {"action": "verify_action", "selector": selector},
                    {"action": "read_window_ocr", "ocr_region": [0, 0, 64, 32]},
                ], post_observation={"mode": "none"})
                self.assertIsNone(result["failed_index"])
                self.assertEqual(result["completed_steps"][-1]["ocr"]["words"][0]["text"], "MCP-OCR-140")
                self.assertEqual(worker.call_count, 2)
                popup.assert_not_called()

                result = client.tool("batch_actions", lease=lease, steps=[
                    {"action": "verify_action", "selector": selector},
                    {"action": "verify_action", "selector": {"name": "__MCP_140_MISSING__"}},
                    {"action": "press_keys", "key": "ctrl+home"},
                ])
                self.assertEqual(result["failed_index"], 1)
                send_input.assert_not_called()

                def failed_delivery(operation, request, check):
                    if operation == "foreground_click":
                        raise BackgroundError("action_outcome_unknown", "The provider timed out.")
                    return provider(operation, request, check)

                worker.side_effect = failed_delivery
                unknown = client.tool("click_element", lease=lease, selector=selector, denied=True)
                self.assertIn('"outcome":"unknown"', unknown["content"][0]["text"])
                send_input.assert_not_called()
                client.tool("end_desktop_session", desktop_session=selected["desktop_session"])
                expired = client.tool("observe_window", lease=lease, denied=True)
                self.assertIn("[LEASE_EXPIRED]", expired["content"][0]["text"])
                self.assertNotIn(lease, expired["content"][0]["text"])

    def test_workspace_writes_only_to_the_explicit_mount(self):
        from gemini_computer_use.desktop import ActionRejected
        from gemini_computer_use.local_policy import LocalPolicy

        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            mount = root / "write"
            mount.mkdir()
            desktop = Mock()
            desktop.local_policy.return_value = LocalPolicy("policy_auto", allowed_write_dirs=frozenset({mount}))
            files = WorkspaceFiles(root / "state" / "workspace", desktop, mounts={"test": str(mount)})
            with patch("gemini_computer_use.local_tools._resolved_roots", return_value=(root, [mount], [], [])):
                files.write("test", "check.txt", "中文", "create", "task")
                files.write("test", "check.txt", " + ASCII", "append", "task")
                self.assertEqual((mount / "check.txt").read_text(encoding="utf-8"), "中文 + ASCII")
                files.write("test", "check.txt", "new", "overwrite", "task")
                self.assertEqual((mount / "check.txt").read_text(encoding="utf-8"), "new")
                with self.assertRaises(ActionRejected) as denied:
                    files.write("outside", "check.txt", "blocked", "create", "task")
                self.assertEqual(denied.exception.code, "FILE_PATH_DENIED")
                with self.assertRaises(ActionRejected):
                    files.write("test", "../check.txt", "blocked", "create", "task")
