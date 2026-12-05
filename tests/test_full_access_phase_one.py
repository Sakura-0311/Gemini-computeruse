"""Private listener fixtures for Phase 1 activation and lifecycle boundaries."""

from contextlib import closing, contextmanager
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch

from desktop_smoke import Client, FixtureObserver, use_fixture_observer
from gemini_computer_use import __main__ as launcher, windows as win
from gemini_computer_use import approval
from gemini_computer_use.core import Controls
from gemini_computer_use.full_access import FullAccess, load_settings
from gemini_computer_use.server import create_app
from gemini_computer_use.state import LocalState
from p0_rollback_smoke import stage


class DisplayFixture(FixtureObserver):
    def __init__(self):
        super().__init__()
        self.monitors = [
            {"device": "DISPLAY1", "rect": [0, 0, 1920, 1080], "work_rect": [0, 0, 1920, 1040],
             "primary": True, "dpi_x": 96, "dpi_y": 96},
            {"device": "DISPLAY2", "rect": [-1600, 0, 0, 900], "work_rect": [-1600, 0, 0, 860],
             "primary": False, "dpi_x": 144, "dpi_y": 144},
        ]
        self.additional_windows = []
        self.protected_focus = False

    def list_windows(self):
        return [*super().list_windows(), *(item.copy() for item in self.additional_windows)]

    def reject_protected_focus(self, hwnd):
        if self.protected_focus:
            raise win.WindowsObservationError("sensitive_window", "Protected focus fixture.")

    def screen_state(self, *, include_dpi=False):
        assert include_dpi
        return {"interactive": True, "displays": self.monitors, "virtual_rect": [-1600, 0, 1920, 1080]}


@contextmanager
def instance(*, full: bool, trace=False, settings_path=None):
    activation = FullAccess.issue(console_hwnd=400, settings_path=settings_path) if full else None
    observer = DisplayFixture()
    running = []

    class PrivateState(LocalState):
        def __init__(self, folder):
            settings = (load_settings(settings_path, folder / "ordinary") if full else
                        {"tool_profile": "gemini_v1_full"})
            settings.setdefault("trace_mcp_transport", trace)
            super().__init__(folder, startup_config=settings)

        def initialize(self):
            if activation is None:
                super().initialize()

    def controls(state):
        runtime = Controls(state, full_access=activation)
        running.append(runtime)
        return runtime

    def app(state, runtime, *, port):
        use_fixture_observer(runtime, observer)
        runtime.hotkey_registered = activation is not None
        return create_app(state, runtime, port=port)

    with TemporaryDirectory() as folder, socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        assert port != 8001
        with stage(Path(folder), listener, (PrivateState, controls, app)) as (state, _):
            credential = activation.local_credential() if activation else state.token()
            yield SimpleNamespace(port=port, credential=credential, controls=running[0], state=state, observer=observer)
    with socket.socket() as probe:
        probe.settimeout(1)
        assert probe.connect_ex(("127.0.0.1", port)) != 0


def status(port, credential, *, origin=None, session=None):
    headers = {"Authorization": "Bearer " + credential}
    if origin:
        headers["Origin"] = origin
    if session:
        headers["Mcp-Session-Id"] = session
    with closing(HTTPConnection("127.0.0.1", port, timeout=4)) as connection:
        connection.request("POST", "/mcp", headers=headers)
        return connection.getresponse().status


class StartupTests(TestCase):
    def test_missing_local_confirmation_never_creates_state_or_listens(self):
        with (patch.object(launcher, "unelevated_operator", return_value=True),
              patch.object(launcher.sys.stdin, "isatty", return_value=True),
              patch.object(launcher.sys.stdout, "isatty", return_value=True),
              patch.object(launcher, "WindowsObserver", return_value=startup_observer()),
              patch.object(launcher, "confirm", return_value=False),
              patch.object(launcher, "make_state_directory") as state,
              patch.object(launcher, "listen") as listener):
            with self.assertRaisesRegex(ValueError, "not confirmed locally"):
                launcher.serve_full_access(19451, None)
            state.assert_not_called()
            listener.assert_not_called()

    def test_hotkey_failure_closes_workers_before_binding(self):
        with (TemporaryDirectory() as folder,
              patch.object(launcher, "unelevated_operator", return_value=True),
              patch.object(launcher.sys.stdin, "isatty", return_value=True),
              patch.object(launcher.sys.stdout, "isatty", return_value=True),
              patch.object(launcher, "WindowsObserver", return_value=startup_observer()),
              patch.object(launcher, "confirm", return_value=True),
              patch.object(launcher, "make_state_directory", return_value=Path(folder)),
              patch.object(launcher, "Controls") as controls,
              patch.object(launcher, "StopHotkey") as hotkey,
              patch.object(launcher, "listen") as listener):
            hotkey.return_value.start.return_value = False
            with self.assertRaisesRegex(ValueError, "could not be registered"):
                launcher.serve_full_access(19452, None)
            listener.assert_not_called()
            hotkey.return_value.close.assert_called_once()
            controls.return_value.shutdown.assert_called_once()

    def test_confirmed_launch_discloses_instance_credential_only_to_local_dialog(self):
        with (TemporaryDirectory() as folder,
              patch.object(launcher, "unelevated_operator", return_value=True),
              patch.object(launcher.sys.stdin, "isatty", return_value=True),
              patch.object(launcher.sys.stdout, "isatty", return_value=True),
              patch.object(launcher, "WindowsObserver", return_value=startup_observer()),
              patch.object(launcher, "confirm", return_value=True),
              patch.object(launcher, "make_state_directory", return_value=Path(folder)),
              patch.object(launcher, "Controls") as controls,
              patch.object(launcher, "StopHotkey") as hotkey,
              patch.object(launcher, "create_app"),
              patch.object(launcher, "show_full_access_credential", return_value=True) as dialog,
              patch.object(launcher, "listen", new_callable=MagicMock) as listener,
              patch.object(launcher.uvicorn, "Server") as server,
              patch("builtins.print") as output):
            hotkey.return_value.start.return_value = True
            controls.return_value.stopped.is_set.return_value = False
            self.assertEqual(launcher.serve_full_access(19453, None), 0)
            self.assertEqual(hotkey.call_args.kwargs, {
                "modifiers": 0x4000, "virtual_key": 0x1B,
                "label": approval.FULL_ACCESS_STOP_HOTKEY_LABEL,
            })
            activation = controls.call_args.kwargs["full_access"]
            self.assertEqual(activation.console_hwnd, 400)
            self.assertIs(dialog.call_args.args[0], activation)
            self.assertNotIn(activation.local_credential(), str(output.call_args_list))
            hotkey.call_args.args[0]()
            controls.return_value.stop.assert_called_once()
            listener.assert_called_once_with(("127.0.0.1", 19453))
            server.return_value.run.assert_called_once()
            hotkey.return_value.close.assert_called_once()
            controls.return_value.shutdown.assert_called_once()

    def test_production_port_elevated_token_and_ambiguous_configuration_fail_closed(self):
        with patch.object(launcher, "listen") as listener:
            with self.assertRaisesRegex(ValueError, "separate private"):
                launcher.serve_full_access(8001, None)
            with (patch.object(launcher.sys.stdin, "isatty", return_value=True),
                  patch.object(launcher.sys.stdout, "isatty", return_value=True),
                  patch.object(launcher, "unelevated_operator", return_value=False)):
                with self.assertRaisesRegex(ValueError, "unelevated"):
                    launcher.serve_full_access(19452, None)
            listener.assert_not_called()
        with TemporaryDirectory() as folder:
            root = Path(folder)
            candidate = root / "settings.toml"
            candidate.write_text('policy_mode = "policy_full_access"', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "unknown or invalid"):
                load_settings(candidate, root / "ordinary")
            candidate.write_text('browser_upstream_proxy = "http://127.0.0.1:7890"\nshell_job_memory_mib = 1024\n',
                                 encoding="utf-8")
            result = load_settings(candidate, root / "ordinary")
            self.assertEqual(result["browser_upstream_proxy"], "http://127.0.0.1:7890")
            self.assertEqual(result["data_roots"], [])

    def test_unidentifiable_control_console_fails_closed_before_confirmation(self):
        with (patch.object(launcher, "unelevated_operator", return_value=True),
              patch.object(launcher.sys.stdin, "isatty", return_value=True),
              patch.object(launcher.sys.stdout, "isatty", return_value=True),
              patch.object(launcher, "WindowsObserver", return_value=startup_observer(console_hwnd=None)),
              patch.object(launcher, "confirm") as confirm,
              patch.object(launcher, "listen") as listener):
            with self.assertRaisesRegex(ValueError, "visible Windows Console Host"):
                launcher.serve_full_access(19452, None)
            confirm.assert_not_called()
            listener.assert_not_called()


def startup_observer(*, console_hwnd=400):
    observer = Mock(spec=win.WindowsObserver)
    observer.is_interactive.return_value = True
    observer.local_control_console.return_value = console_hwnd
    return observer


class WindowsAdmissionTests(TestCase):
    def test_visible_classic_console_is_used_and_pseudoconsole_is_rejected(self):
        with (patch.object(win, "_console_window", return_value=400),
              patch.object(win, "_ancestor", return_value=400),
              patch.object(win, "_visible", return_value=True) as visible):
            self.assertEqual(win.WindowsObserver.local_control_console(), 400)
            visible.return_value = False
            self.assertIsNone(win.WindowsObserver.local_control_console())

    def test_full_access_checks_os_token_and_process_lifetime_without_editor_allowlist(self):
        runtime = win.WindowsObserver()
        runtime.full_access = True
        window = {**FixtureObserver().editor, "process": "cmd.exe", "class_name": "ConsoleWindowClass"}
        image = r"C:\Windows\System32\cmd.exe"
        with (patch.object(runtime, "window_info", return_value=window) as lookup,
              patch.object(win, "_read_process", return_value=(image, window["process_started"])) as process,
              patch.object(win, "ordinary_user_process", return_value=True) as ordinary,
              patch.object(win, "observed_executable_identity") as legacy):
            self.assertEqual(runtime.application_identity(window), (image, str(window["process_started"])))
            legacy.assert_not_called()
            ordinary.return_value = False
            process.reset_mock()
            self.assertIsNone(runtime.application_identity(window))
            process.assert_not_called()
            ordinary.return_value = True
            process.return_value = image, window["process_started"] + 1
            self.assertIsNone(runtime.application_identity(window))
            lookup.return_value = None  # Unavailable when the input desktop is secure or locked.
            self.assertIsNone(runtime.application_identity(window))


class IndependentInstanceTests(TestCase):
    def test_ordinary_browser_explorer_editor_and_terminal_get_task_window_leases(self):
        with instance(full=True) as runtime:
            apps = [
                ("chrome.exe", "Chrome_WidgetWin_1"), ("explorer.exe", "CabinetWClass"),
                ("Code.exe", "Chrome_WidgetWin_1"), ("WindowsTerminal.exe", "CASCADIA_HOSTING_WINDOW_CLASS"),
                ("conhost.exe", "ConsoleWindowClass"),
            ]
            runtime.observer.additional_windows = [
                {**runtime.observer.editor, "hwnd": index, "pid": index, "process": exe, "class_name": kind}
                for index, (exe, kind) in enumerate(apps, 301)
            ]
            client = Client(runtime.port, runtime.credential)
            try:
                task = client.tool("begin_desktop_session")["desktop_session"]
                listed = {window["process"]: window["window"]
                          for window in client.tool("list_windows", desktop_session=task)["windows"]}
                with patch.object(runtime.controls.desktop, "_approve_application",
                                  side_effect=AssertionError("an application approval was shown")):
                    for exe, _ in apps:
                        with self.subTest(exe=exe):
                            grant = client.tool("select_window", window=listed[exe], desktop_session=task, focus=False)
                            self.assertEqual(grant["process"], exe)
                    self.assertEqual(client.tool("get_status")["effective_capabilities"]["desktop"]["scope"],
                                     "ordinary_user_windows")
            finally:
                client.request("DELETE")

    def test_control_console_local_dialogs_and_credential_windows_are_excluded(self):
        with instance(full=True) as runtime:
            baseline = runtime.observer.editor
            runtime.observer.additional_windows = [
                {**baseline, "hwnd": 400, "process": "conhost.exe", "class_name": "ConsoleWindowClass"},
                {**baseline, "hwnd": 401, "pid": os.getpid(), "title": "service window"},
                {**baseline, "hwnd": 402, "pid": os.getpid(), "title": "local confirmation", "class_name": "#32770"},
                {**baseline, "hwnd": 403, "process": "CredentialUIBroker.exe", "title": "Windows Security"},
                {**baseline, "hwnd": 404, "process": "browser.exe", "owner_hwnd": baseline["hwnd"],
                 "title": "owned credential prompt", "class_name": "#32770"},
                {**baseline, "hwnd": 405, "process": "app.exe", "class_name": "Credential Dialog Xaml Host"},
                {**baseline, "hwnd": 406, "process": "app.exe", "title": "Enter network credentials"},
                {**baseline, "hwnd": 407, "process": "Gemini MCP.exe", "title": "Gemini MCP · 连接控制台"},
                {**baseline, "hwnd": 408, "process": "launcher.exe", "title": "Gemini-computeruse — 本机授权"},
            ]
            client = Client(runtime.port, runtime.credential)
            try:
                task = client.tool("begin_desktop_session")["desktop_session"]
                listed = client.tool("list_windows", desktop_session=task)["windows"]
                self.assertEqual({window["title"] for window in listed},
                                 {baseline["title"], runtime.observer.other["title"]})
                for target in runtime.observer.additional_windows:
                    with self.subTest(hwnd=target["hwnd"]):
                        runtime.observer.active = target
                        client.tool("select_foreground", desktop_session=task, denied=True)
            finally:
                client.request("DELETE")

    def test_protected_focus_blocks_lease_and_existing_foreground_control(self):
        with instance(full=True) as runtime:
            client = Client(runtime.port, runtime.credential)
            try:
                task = client.tool("begin_desktop_session")["desktop_session"]
                lease = client.tool("select_foreground", desktop_session=task)["lease"]
                runtime.observer.protected_focus = True
                for name, args in (("select_foreground", {"desktop_session": task}),
                                   ("get_screen_state", {"lease": lease})):
                    self.assertIn("sensitive_window", json.dumps(client.tool(name, denied=True, **args)))
            finally:
                client.request("DELETE")

    def test_runtime_disk_changes_do_not_replace_activated_settings_policy_or_credential(self):
        with TemporaryDirectory() as folder:
            settings = Path(folder) / "full.toml"
            settings.write_text('browser_headless = true\n', encoding="utf-8")
            with instance(full=True, settings_path=settings) as runtime:
                client = Client(runtime.port, runtime.credential)
                try:
                    initial = client.tool("get_status")
                    replacement = FullAccess.issue().local_credential()
                    settings.write_text('trace_mcp_transport = true\nbrowser_headless = false\n', encoding="utf-8")
                    state = runtime.state
                    self.assertFalse(state.token_path.exists())
                    self.assertFalse(any(state.folder.glob("credential-*.dpapi")))
                    (state.folder / "config.toml").write_text('trace_mcp_transport = true\n', encoding="utf-8")
                    (state.folder / "policy.json").write_text('{"mode": "policy_auto"}', encoding="utf-8")
                    (state.folder / "desktop-authorization.json").write_text('{"mode": "once"}', encoding="utf-8")
                    (state.folder / "desktop-applications.json").write_text('invalid JSON', encoding="utf-8")
                    (state.folder / "adapter_registry.json").write_text('invalid JSON', encoding="utf-8")
                    state.token_path.write_text(replacement, encoding="ascii")
                    self.assertEqual(status(runtime.port, replacement), 401)
                    actual = client.tool("get_status")
                    self.assertEqual(actual["policy_mode"], initial["policy_mode"])
                    self.assertEqual(actual["effective_capabilities"], initial["effective_capabilities"])
                    self.assertTrue(state.config["browser_headless"])
                    with self.assertRaises(TypeError):
                        state.config["browser_headless"] = False
                    task = client.tool("begin_desktop_session")
                    self.assertEqual(task["expires_in"], 900)
                    lease = client.tool("select_foreground", desktop_session=task["desktop_session"])
                    self.assertEqual(lease["authorization"], "duration")
                    error = client.tool("find_element", lease=lease["lease"], adapter_key="fixture", denied=True)
                    self.assertIn("adapter_selector_missing", json.dumps(error))
                    self.assertFalse(state.transport_trace_path.exists())
                finally:
                    client.request("DELETE")

    def test_auto_cannot_discover_or_call_mode_activation(self):
        with instance(full=False) as auto:
            client = Client(auto.port, auto.credential)
            try:
                tools = {entry["name"] for entry in client.result("tools/list", {})["tools"]}
                self.assertEqual(len(tools), 55)
                self.assertNotIn("begin_desktop_session", tools)
                client.tool("begin_desktop_session", denied=True, policy_mode="policy_full_access")
                self.assertNotEqual(client.tool("get_status")["policy_mode"], "policy_full_access")
            finally:
                client.request("DELETE")

    def test_production_style_and_foreign_credentials_cannot_cross_instances(self):
        with instance(full=True) as first, instance(full=True) as second:
            for invalid in ("A" * 43, "B" * 43, first.credential):
                self.assertEqual(status(second.port, invalid), 401)
            self.assertFalse(second.state.token_path.exists())
            self.assertFalse(first.state.transport_trace_path.exists())
            self.assertEqual(status(first.port, first.credential, origin="https://not-allowed.invalid"), 403)
            for modern in (False, True):
                client = Client(first.port, first.credential, modern=modern, user_agent="Google")
                reported = client.tool("get_status")
                self.assertEqual(reported["policy_mode"], "policy_full_access")
                self.assertEqual(reported["emergency_key"], "Esc")
                self.assertTrue(reported["effective_capabilities"]["shell"]["enabled"])
                self.assertEqual(reported["effective_capabilities"]["filesystem"]["reason"], "data_roots_not_configured")
                if not modern:
                    names = {item["name"] for item in client.result("tools/list", {})["tools"]}
                    self.assertIn("begin_desktop_session", names)
                    self.assertTrue({"shell_run", "filesystem"}.issubset(names))
                    self.assertTrue({"run_powershell", "workspace_read"}.isdisjoint(names))
                    original_sid = client.headers["Mcp-Session-Id"]
                    self.assertEqual(status(second.port, second.credential, session=original_sid), 404)
                    client.request("DELETE")

    def test_window_lease_needs_task_and_is_revoked_on_task_end_or_expiry(self):
        with instance(full=True, trace=True) as runtime:
            client = Client(runtime.port, runtime.credential, user_agent="Google")
            try:
                with patch.object(runtime.controls.desktop, "_approve_application",
                                  side_effect=AssertionError("a window approval was shown")):
                    window = client.tool("list_windows")["windows"][0]["window"]
                    client.tool("select_window", window=window, denied=True)
                    grant = client.tool("begin_desktop_session")
                    self.assertEqual(grant["expires_in"], 900)
                    task = grant["desktop_session"]
                    lease = client.tool("select_window", window=window, desktop_session=task)["lease"]
                    self.assertEqual(client.tool("end_desktop_session", desktop_session=task)["revoked_windows"], 1)
                    client.tool("get_screen_state", denied=True, lease=lease)
                    task = client.tool("begin_desktop_session")["desktop_session"]
                    lease = client.tool("select_window", window=window, desktop_session=task)["lease"]
                    with runtime.controls.desktop.authorizations.lock:
                        runtime.controls.desktop.authorizations.task_grants[task].expires_at = monotonic() - 1
                    client.tool("get_screen_state", denied=True, lease=lease)
                    client.tool("select_window", window=window, desktop_session=task, denied=True)
                raw = runtime.state.transport_trace_path.read_text(encoding="utf-8")
                for secret in (runtime.credential, task, lease, client.headers["Mcp-Session-Id"]):
                    self.assertNotIn(secret, raw)
                self.assertTrue(any(json.loads(line).get("tool_name") == "begin_desktop_session"
                                    for line in raw.splitlines()))
            finally:
                client.request("DELETE")

    def test_full_access_sdk_logs_do_not_echo_untrusted_names(self):
        with instance(full=True) as runtime:
            client = Client(runtime.port, runtime.credential)
            try:
                with self.assertLogs("mcp.server.mcpserver.server", level="INFO") as logged:
                    client.tool(runtime.credential, denied=True)
                self.assertIn("details withheld", "\n".join(logged.output))
                self.assertNotIn(runtime.credential, "\n".join(logged.output))
                self.assertFalse(runtime.state.transport_trace_path.exists())
            finally:
                client.request("DELETE")

    def test_focus_identity_monitor_dpi_and_window_protection(self):
        with instance(full=True) as runtime:
            client = Client(runtime.port, runtime.credential)
            try:
                task = client.tool("begin_desktop_session")["desktop_session"]
                windows = client.tool("list_windows", desktop_session=task)["windows"]
                lease = client.tool("select_window", window=windows[0]["window"], desktop_session=task)["lease"]
                state = client.tool("get_screen_state", lease=lease)
                self.assertEqual([item["dpi_x"] for item in state["displays"]], [96, 144])
                self.assertEqual(state["virtual_rect"], [-1600, 0, 1920, 1080])
                runtime.observer.active = runtime.observer.other
                error = client.tool("get_screen_state", denied=True, lease=lease)
                self.assertIn("foreground_changed", json.dumps(error))
                runtime.observer.active = runtime.observer.editor
                runtime.observer.monitors[1]["dpi_x"] = 120
                error = client.tool("get_screen_state", denied=True, lease=lease)
                self.assertIn("display_topology_changed", json.dumps(error))
                self.assertNotIn(lease, runtime.controls.desktop.authorizations.grants)
                lease = client.tool("select_window", window=windows[0]["window"], desktop_session=task)["lease"]
                runtime.observer.editor["process_started"] += 1
                client.tool("get_screen_state", denied=True, lease=lease)
                runtime.observer.other["owner_hwnd"] = runtime.observer.editor["hwnd"]
                self.assertEqual(len(client.tool("list_windows", desktop_session=task)["windows"]), 1)
                self.assertTrue(client.tool("emergency_stop")["stopped"])
                self.assertEqual(runtime.controls.desktop.authorizations.task_grants, {})
                client.tool("begin_desktop_session", denied=True)
            finally:
                client.request("DELETE")
