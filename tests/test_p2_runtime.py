import asyncio
import base64
from collections import Counter
from importlib.util import module_from_spec, spec_from_file_location
import json
from hashlib import sha256
import os
from pathlib import Path
import shutil
import socket
import sys
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from desktop_smoke import Client, FixtureObserver
from p0_rollback_smoke import baseline_runtime, stage
from gemini_computer_use import VERSION
from gemini_computer_use.application_policy import executable_identity, registered_image
from gemini_computer_use.core import Controls, ExecutionError, ExecutionReceipt
from gemini_computer_use.desktop import ActionRejected
from gemini_computer_use.desktop_auth import AuthorizationPolicy, CapabilityScope
from gemini_computer_use.server import MCPServer
from gemini_computer_use.state import LocalState
from gemini_computer_use.tool_profiles import PolicyError, ToolProfile


class TransportIdleTests(unittest.TestCase):
    def test_both_pools_use_a_300_second_default_independent_of_google_authorization(self):
        original = MCPServer.streamable_http_app
        with (TemporaryDirectory() as temporary, socket.socket() as listener,
              patch.object(MCPServer, "streamable_http_app", autospec=True, side_effect=original) as factory):
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            with stage(Path(temporary), listener):
                self.assertEqual(
                    {call.kwargs["max_sessions"]: call.kwargs["session_idle_timeout"]
                     for call in factory.call_args_list}, {8: 300, 32: 300},
                )
        self.assertEqual(AuthorizationPolicy().lifetime_seconds(CapabilityScope.GOOGLE), 15 * 60)

    def test_full_ordinary_pool_recovers_after_idle_sessions_expire(self):
        with (TemporaryDirectory() as temporary, socket.socket() as listener,
              patch("gemini_computer_use.server.MCP_TRANSPORT_IDLE_SECONDS", 2)):
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            with stage(Path(temporary), listener) as (state, port):
                token = state.token()
                sessions = [Client(port, token) for _ in range(8)]
                with self.assertRaises(AssertionError):
                    Client(port, token)
                deadline = monotonic() + 8
                while True:
                    try:
                        recovered = Client(port, token)
                    except AssertionError:
                        if monotonic() >= deadline:
                            self.fail("The idle session pool did not release capacity.")
                        sleep(0.05)
                    else:
                        break
                self.assertIn(recovered.request("DELETE")[0], (200, 204))
                self.assertIn(404, [client.request("DELETE")[0] for client in sessions])


class ProfileTests(unittest.TestCase):
    def test_real_tab_profile_is_explicit_and_keeps_the_frozen_catalog(self):
        names = []
        for profile in ("gemini_v1_full", "gemini_v1_real_tab"):
            with self.subTest(profile=profile), TemporaryDirectory() as temporary, socket.socket() as listener:
                root = Path(temporary)
                (root / "config.toml").write_text(
                    f'tool_profile = "{profile}"\nreal_tab_allowed_origins = ["https://example.com"]\n',
                    encoding="ascii",
                )
                listener.bind(("127.0.0.1", 0))
                listener.listen()
                with stage(root, listener) as (state, port):
                    client = Client(port, state.token())
                    names.append({item["name"] for item in client.result("tools/list", {})["tools"]})
                    self.assertEqual(client.tool("get_status")["tool_profile"], profile)
                    if profile == "gemini_v1_real_tab":
                        client.tool("browser_real_tab_snapshot", denied=True, lease="missing-tab-lease-token")
                    client.request("DELETE")
                self.assertFalse((root / "tab-native" / "instance.json").exists())
        self.assertEqual(len(names[0]), 60)
        self.assertEqual(names[1] - names[0], {
            "browser_real_tab_bind", "browser_real_tab_snapshot", "browser_real_tab_click", "browser_real_tab_release",
        })
        self.assertTrue(names[0] < names[1])

    def test_catalog_and_profiles_over_mcp(self):
        received = {}
        for name in ("gemini_v1_compact", "gemini_v1_full", "desktop_minimal", "background_automation", "web_isolated"):
            with self.subTest(name=name), TemporaryDirectory() as temporary, socket.socket() as listener:
                root = Path(temporary)
                if name != "gemini_v1_compact":
                    (root / "config.toml").write_text(f'tool_profile = "{name}"\n', encoding="ascii")
                listener.bind(("127.0.0.1", 0))
                listener.listen()
                with stage(root, listener) as (state, port):
                    profile = ToolProfile.load(state)
                    client = Client(port, state.token())
                    tools = client.result("tools/list", {})["tools"]
                    actual = {tool["name"]: tool["description"] for tool in tools}
                    received[name] = set(actual)
                    expected = {
                        tool: entry["description"] for tool, entry in profile.catalog.items()
                        if profile.enabled(tool)
                    }
                    self.assertEqual(actual, expected)
                    self.assertEqual(len(actual), len(tools))
                    self.assertEqual(client.tool("get_status")["tool_profile"], name)
                    if name != "gemini_v1_full":
                        client.tool("read_clipboard", denied=True, lease="unauthorized-window-lease")
                    else:
                        self.assertEqual(len(actual), 60)
                        self.assertEqual(set(Counter(item["group"] for item in profile.catalog.values())),
                                         {"desktop_core", "background_uia", "browser_isolated", "system_power"})
                        client.tool("read_clipboard", denied=True, lease="unauthorized-window-lease")
                    if name == "gemini_v1_compact":
                        self.assertEqual(set(actual), {"get_status", "list_windows", "select_window", "observe_window",
                                                      "read_window_ocr", "click_element", "click", "batch_actions",
                                                      "end_desktop_session", "agent_register", "hub_lock", "hub_mail",
                                                      "hub_task", "hub_dispatch"})
                        client.tool("observe_window", denied=True, lease="expired-window-lease")
        self.assertLess(received["desktop_minimal"], received["background_automation"])
        self.assertLess(received["background_automation"], received["gemini_v1_full"])
        self.assertLess(received["web_isolated"], received["gemini_v1_full"])

    def test_unknown_profile_fails_closed(self):
        with TemporaryDirectory() as temporary:
            state = LocalState(Path(temporary))
            state.config["tool_profile"] = "typo"
            with self.assertRaises(PolicyError):
                ToolProfile.load(state)

    def test_optional_compact_tools_are_bounded(self):
        with TemporaryDirectory() as temporary:
            state = LocalState(Path(temporary))
            state.config.update({
                "enable_compact_browser": True, "browser_allowed_hosts": ["example.com"],
                "enable_compact_workspace": True, "workspace_mounts": {"work": str(Path(temporary) / "work")},
                "enable_clipboard_tools": True, "enable_private_paste_tool": True,
            })
            profile = ToolProfile.load(state)
            enabled = {name for name in profile.catalog if profile.enabled(name)}
            self.assertEqual(len(enabled), 17)
            self.assertTrue({"browser_run", "workspace_read", "workspace_write"} <= enabled)
            self.assertNotIn("paste_text", enabled)

    def test_alternate_template_can_only_override_descriptions(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = LocalState(root)
            original = ToolProfile.load(state)
            state.config["tool_description_template"] = "private_test"
            templates = root / "tool-descriptions"
            templates.mkdir()
            template = {name: f"Test description for {name}" for name in original.catalog}
            path = templates / "private_test.json"
            path.write_text(json.dumps(template), encoding="utf-8")
            active = ToolProfile.load(state)
            self.assertEqual(active.template, "private_test")
            for name, definition in active.catalog.items():
                self.assertEqual(definition["description"], template[name])
                self.assertEqual(definition["group"], original.catalog[name]["group"])
            template.pop("batch_actions")
            path.write_text(json.dumps(template), encoding="utf-8")
            self.assertEqual(ToolProfile.load(state).catalog["batch_actions"], original.catalog["batch_actions"])
            template.pop("get_status")
            path.write_text(json.dumps(template), encoding="utf-8")
            with self.assertRaises(PolicyError):
                ToolProfile.load(state)


class ApplicationIdentityTests(unittest.TestCase):
    def test_change_time_invalidates_the_cached_executable_hash(self):
        original = Path(sys._base_executable).with_name("pythonw.exe")
        with TemporaryDirectory() as temporary:
            target = (Path(temporary) / "p2-fixture-app.exe").resolve()
            shutil.copyfile(original, target)
            with target.open("ab") as source:
                source.write(b"a")
            picked, digest = executable_identity(str(target))
            saved = {os.path.normcase(picked): digest}
            self.assertTrue(registered_image(picked, saved))
            before = target.stat()
            with target.open("r+b") as source:
                source.seek(-1, os.SEEK_END)
                source.write(b"b")
            os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
            self.assertEqual(target.stat().st_size, before.st_size)
            self.assertEqual(target.stat().st_mtime_ns, before.st_mtime_ns)
            self.assertFalse(registered_image(picked, saved))


class RollbackTests(unittest.TestCase):
    def test_p2_and_pinned_p1_share_a_private_listener_and_state(self):
        with TemporaryDirectory() as temporary, socket.socket() as listener:
            root = Path(temporary)
            config = 'enable_clipboard_tools = true\ntool_profile = "gemini_v1_full"\n'
            (root / "config.toml").write_text(config, encoding="ascii")
            p1 = baseline_runtime(root / "p1", revision="v0.8.0-p1")
            listener.bind(("127.0.0.1", 0))
            listener.listen()

            def inventory(state, port, version):
                client = Client(port, state.token())
                self.assertEqual(client.tool("get_status")["version"], version)
                names = {tool["name"] for tool in client.result("tools/list", {})["tools"]}
                self.assertEqual(len(names), 52 if version == "0.8.0" else 60)
                return names

            with stage(root, listener, runtime=p1) as (state, port):
                names = inventory(state, port, "0.8.0")
                credential = state.token_path.read_bytes()
                registry = state.folder / "adapter_registry.json"
                original_registry = b'{"version":1,"profiles":[]}'
                registry.write_bytes(original_registry)
            with stage(root, listener) as (state, port):
                self.assertEqual(inventory(state, port, VERSION),
                                 names | {"batch_actions", "browser_isolated_batch_actions",
                                                       "browser_isolated_request_handoff",
                                                       "agent_register", "hub_lock", "hub_mail",
                                                       "hub_task", "hub_dispatch"})
                self.assertEqual(state.token_path.read_bytes(), credential)
                self.assertEqual(registry.read_bytes(), original_registry)
            with stage(root, listener, runtime=p1) as (state, port):
                self.assertEqual(inventory(state, port, "0.8.0"), names)
                self.assertEqual(state.token_path.read_bytes(), credential)
                self.assertEqual(registry.read_bytes(), original_registry)
                self.assertEqual((root / "config.toml").read_text(encoding="ascii"), config)


class ShutdownTests(unittest.IsolatedAsyncioTestCase):
    async def test_shutdown_consumes_pending_emergency_cleanup_once(self):
        with TemporaryDirectory() as temporary:
            controls = Controls(LocalState(Path(temporary)))
            loop = controls.loop = asyncio.get_running_loop()
            browser = controls.browser = Mock()
            controls.browser_grant = "lease"
            controls.browser_session = "task"
            controls.browser_transport = "owner"
            reported = []
            previous = loop.get_exception_handler()
            loop.set_exception_handler(lambda _loop, error: reported.append(error))
            try:
                controls.stop()
                controls.shutdown()
                controls.shutdown()
                await asyncio.sleep(0)
                browser.close.assert_called_once_with()
                self.assertIsNone(controls.browser_grant)
                self.assertIsNone(controls.browser_session)
                self.assertIsNone(controls.browser_transport)
                self.assertEqual(reported, [])
            finally:
                loop.set_exception_handler(previous)
                controls.shutdown()

    async def test_cancelled_execution_reports_the_same_result_to_audit_and_transport(self):
        with TemporaryDirectory() as temporary:
            state = LocalState(Path(temporary))
            controls = Controls(state)
            receipt = ExecutionReceipt()

            def operation():
                controls.cancelled.request.event.set()
                raise ActionRejected("The fixture operation was denied.")

            try:
                with self.assertRaises(ExecutionError):
                    await controls.run("p2_cancelled_fixture", "L2", operation, connector_tool=receipt)
                self.assertEqual(receipt.outcome, "unknown")
                self.assertEqual(state.recent_audit(1)[0]["result"], receipt.outcome)
            finally:
                controls.shutdown()


class WindowMutexTests(unittest.IsolatedAsyncioTestCase):
    async def test_distinct_handles_overlap_and_shared_handle_is_exclusive(self):
        with TemporaryDirectory() as temporary:
            controls = Controls(LocalState(Path(temporary)))
            fixture = FixtureObserver()
            grants = controls.desktop.authorizations
            policy = grants.policy()
            first = grants.issue(fixture.editor, "client-one", "session-one", policy, background=True)
            same = grants.issue(fixture.editor, "client-two", "session-two", policy, background=True)
            other = grants.issue(fixture.other, "client-two", "session-two", policy, background=True)
            first_entered, other_entered, release_first, release_other = (Event() for _ in range(4))

            def observe(lease, entered, release):
                expected_client = first.transport if lease == first.token else other.transport
                self.assertEqual(controls.desktop.transport, expected_client)
                entered.set()
                if not release.wait(5):
                    raise TimeoutError("Test window was not released.")
                return controls.cancelled.is_set()

            def invoke(grant, entered, release):
                return controls.run("inspect_background_window", "L0", observe, grant.token, entered, release,
                                    transport=grant.transport, background=True)

            first_request = asyncio.create_task(invoke(first, first_entered, release_first))
            other_request = None
            try:
                self.assertTrue(await asyncio.to_thread(first_entered.wait, 2))
                with self.assertRaisesRegex(ExecutionError, "operation_busy"):
                    await invoke(same, Event(), Event())
                other_request = asyncio.create_task(invoke(other, other_entered, release_other))
                self.assertTrue(await asyncio.to_thread(other_entered.wait, 2))
                first_request.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await first_request
                with self.assertRaisesRegex(ExecutionError, "operation_busy"):
                    await invoke(same, Event(), Event())
                release_other.set()
                self.assertFalse(await other_request)
                release_first.set()
                for _ in range(200):
                    if controls.activity() == "idle":
                        break
                    await asyncio.sleep(0.01)
                self.assertEqual(controls.activity(), "idle")
                self.assertFalse(await invoke(same, Event(), release_first))
            finally:
                release_first.set()
                release_other.set()
                await asyncio.gather(*(request for request in (first_request, other_request) if request),
                                     return_exceptions=True)
                controls.shutdown()


class SshWatchdogTests(unittest.TestCase):
    @staticmethod
    def launcher():
        file = Path(__file__).resolve().parents[1] / "start-public.py"
        spec = spec_from_file_location("p2_test_launcher", file)
        module = module_from_spec(spec)
        with patch.dict(sys.modules, {spec.name: module}):
            spec.loader.exec_module(module)
        return module

    def test_gateway_account_is_loaded_from_local_config_and_validated(self):
        launcher = self.launcher()
        key_blob = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes(range(32))
        encoded_key = base64.b64encode(key_blob).decode("ascii")
        fingerprint = "SHA256:" + base64.b64encode(sha256(key_blob).digest()).decode("ascii").rstrip("=")
        with TemporaryDirectory() as temporary:
            state = Path(temporary)
            (state / "id_ed25519").write_bytes(b"fixture")
            (state / "known_hosts").write_text(
                f"example.com ssh-ed25519 {encoded_key}\n", encoding="ascii",
            )
            settings = {
                "host": "example.com", "port": 22, "origin": "https://example.com",
                "account": "fixture-user", "fingerprint": fingerprint,
            }
            config = state / "gateway.json"
            config.write_text(json.dumps(settings), encoding="utf-8")
            gateway = launcher.load_gateway(state)
            self.assertEqual(gateway.account, "fixture-user")
            settings["account"] = "invalid;account"
            config.write_text(json.dumps(settings), encoding="utf-8")
            with self.assertRaisesRegex(launcher.LauncherError, "valid SSH account"):
                launcher.load_gateway(state)

    def test_full_access_public_probe_requires_unauthenticated_bearer_challenge(self):
        launcher = self.launcher()
        response = Mock(code=401, headers={"WWW-Authenticate": "Bearer"})
        opener = Mock()
        opener.open.return_value = response
        with patch.multiple(launcher, build_opener=lambda *_args: opener, getproxies=lambda: {}):
            self.assertTrue(launcher.gateway_is_ready("https://example.com/private/mcp", "full"))
            request = opener.open.call_args.args[0]
            self.assertEqual(request.get_method(), "GET")
            self.assertFalse(request.has_header("Authorization"))
            response.code = 502
            self.assertFalse(launcher.gateway_is_ready("https://example.com/private/mcp", "full"))

    def test_full_access_gui_tunnel_arguments_are_compatible(self):
        launcher = self.launcher()
        args = launcher.build_parser().parse_args([
            "--gui", "--tunnel-only", "--access-mode", "full",
        ])
        self.assertTrue(args.gui)
        self.assertTrue(args.tunnel_only)
        self.assertEqual(args.access_mode, "full")

    def test_only_sustained_public_failure_with_ready_backend_requests_refresh(self):
        for results, healthy, cooldown, expected in (
            ([False, False, False, False], True, 0, True),
            ([False, False, False, False, True], False, 0, False),
            ([False, False, False, False, True], True, 90, False),
            ([False, False, True, False, False, False, True], True, 0, False),
        ):
            with self.subTest(healthy=healthy, cooldown=cooldown, results=results):
                launcher = self.launcher()
                stop, reconnect = Event(), Event()
                clock = [0]
                done = Mock()
                done.is_set.return_value = False
                done.wait.side_effect = lambda duration: clock.__setitem__(0, clock[0] + duration)
                readings = iter(results)

                def probe(_):
                    value = next(readings, None)
                    if value is None:
                        stop.set()
                    return value

                with patch.multiple(launcher, gateway_is_ready=probe, backend_is_ready=lambda: healthy,
                                    time=SimpleNamespace(monotonic=lambda: clock[0]), report=Mock()):
                    launcher.confirm_gateway("protected-endpoint", Mock(poll=lambda: None), stop, done,
                                             reconnect, cooldown, gui=False)
                self.assertIs(reconnect.is_set(), expected)

    def test_refresh_replaces_only_ssh_child(self):
        launcher = self.launcher()
        stop = Event()
        backend, first, second = (Mock(poll=lambda: None) for _ in range(3))
        closed = []
        spawner = Mock(return_value=second)

        def confirm(endpoint, ssh, shutdown, done, refresh, allowed_at, *, gui):
            if ssh is first:
                refresh.set()
            else:
                shutdown.set()

        class InlineThread:
            def __init__(self, *, target, args, kwargs=None, daemon):
                self.call = lambda: target(*args, **(kwargs or {}))

            def start(self):
                self.call()

            def join(self, timeout):
                pass

        with patch.multiple(
            launcher, backend_is_ready=lambda: True, stop_process=closed.append, start_ssh=spawner,
            observe_ssh_lines=lambda _ssh, confirmed, _gui: confirmed.set(), confirm_gateway=confirm,
            threading=SimpleNamespace(Event=Event, Thread=InlineThread), report=Mock(),
        ):
            gateway = object()
            launcher.supervise_tunnel(gateway, backend, stop, "protected-endpoint", initial_ssh=first)
        self.assertEqual(closed, [first, second])
        spawner.assert_called_once_with(gateway)
