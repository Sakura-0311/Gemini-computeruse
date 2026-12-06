"""Tests for Phase A multi-agent coordination, anti-collision arbitration, async mail, and --stdio daemon bridging."""

from __future__ import annotations

from contextlib import closing, contextmanager
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

import uvicorn

from desktop_smoke import Client, FixtureObserver, fixture_approvals, use_fixture_observer
from gemini_computer_use.coordination import CoordinationHub, normalize_windows_path, paths_conflict
from gemini_computer_use.core import Controls
from gemini_computer_use.server import create_app
from gemini_computer_use.state import LocalState


REPO_ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def stage_hub(folder: Path, listener: socket.socket, *, hub_local_token: str = "hub-admin-secret-token"):
    (folder / "config.toml").write_text('tool_profile = "gemini_v1_full"\n', encoding="ascii")
    state = LocalState(folder)
    state.initialize()
    controls = Controls(state, coordination_db_path=folder / "coordination.db")
    observer = use_fixture_observer(controls)
    port = listener.getsockname()[1]
    with listener.dup() as candidate_socket:
        app = create_app(state, controls, port=port, hub_local_token=hub_local_token)
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))

        def serve():
            import asyncio

            with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
                runner.run(server.serve(sockets=[candidate_socket]))

        worker = threading.Thread(target=serve, daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 8.0
            while not server.started:
                assert worker.is_alive() and time.monotonic() < deadline
                time.sleep(0.03)
            yield state, controls, observer, port
        finally:
            server.should_exit = True
            worker.join(8)
            controls.shutdown()


def admin_request(port: int, method: str, path: str, token: str | None) -> tuple[int, dict | None]:
    headers = {"Accept": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
        conn.request(method, path, body=b"" if method == "POST" else None, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        data = json.loads(raw.decode("utf-8")) if raw else None
        return resp.status, data


class MultiAgentCoordinationTests(unittest.TestCase):
    def test_windows_path_normalization_and_prefix_conflicts(self):
        canonical, norm = normalize_windows_path("D:\\Proj\\Src\\")
        self.assertEqual(canonical, r"D:\Proj\Src")
        self.assertEqual(norm, r"d:\proj\src")
        self.assertTrue(paths_conflict(norm, normalize_windows_path("d:/proj/src/a.py")[1]))
        self.assertTrue(paths_conflict(normalize_windows_path(r"D:\proj\src\a.py")[1], normalize_windows_path(r"D:\proj")[1]))
        self.assertFalse(paths_conflict(norm, normalize_windows_path(r"D:\proj\src2\a.py")[1]))
        self.assertFalse(paths_conflict(norm, normalize_windows_path(r"D:\proj\docs")[1]))

    def test_dual_agent_locks_path_prefix_and_ttl_reclaim(self):
        with TemporaryDirectory() as tmp, socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            with stage_hub(Path(tmp), listener) as (state, _controls, _obs, port):
                codex = Client(port, state.token())
                claude = Client(port, state.token())
                try:
                    reg_a = codex.tool("agent_register", action="register", agent_id="codex", client_type="codex")
                    reg_b = claude.tool("agent_register", action="register", agent_id="claude", client_type="claude")
                    self.assertEqual(reg_a["agent_id"], "codex")
                    self.assertEqual(reg_b["agent_id"], "claude")

                    listed = claude.tool("agent_register", action="list")
                    self.assertEqual({a["agent_id"] for a in listed["agents"]}, {"codex", "claude"})

                    # Path normalization & parent/child prefix exclusion
                    lock1 = codex.tool("hub_lock", action="acquire", resource=r"path:D:\proj\src", ttl_s=60)
                    self.assertTrue(lock1["acquired"])
                    conflict_child = claude.tool("hub_lock", action="acquire", resource="path:d:/proj/src/a.py", ttl_s=60)
                    self.assertFalse(conflict_child["acquired"])
                    self.assertEqual(conflict_child["error_code"], "LOCK_HELD")
                    self.assertEqual(conflict_child["holder_agent_id"], "codex")
                    conflict_parent = claude.tool("hub_lock", action="acquire", resource=r"path:D:\proj", ttl_s=60)
                    self.assertFalse(conflict_parent["acquired"])
                    self.assertEqual(conflict_parent["error_code"], "LOCK_HELD")

                    sibling = claude.tool("hub_lock", action="acquire", resource=r"path:D:\proj\docs", ttl_s=60)
                    self.assertTrue(sibling["acquired"])

                    win_lock = codex.tool("hub_lock", action="acquire", resource="window:101", ttl_s=60)
                    self.assertTrue(win_lock["acquired"])
                    win_conflict = claude.tool("hub_lock", action="acquire", resource="window:101", ttl_s=60)
                    self.assertEqual(win_conflict["error_code"], "LOCK_HELD")
                    codex.tool("hub_lock", action="release", resource="window:101")

                    br_lock = codex.tool("hub_lock", action="acquire", resource="browser:default", ttl_s=60)
                    self.assertTrue(br_lock["acquired"])
                    br_conflict = claude.tool("hub_lock", action="acquire", resource="browser:DEFAULT", ttl_s=60)
                    self.assertEqual(br_conflict["error_code"], "LOCK_HELD")
                    codex.tool("hub_lock", action="release", resource="browser:default")

                    # Renew & explicit release
                    renewed = codex.tool("hub_lock", action="renew", resource=r"path:D:\proj\src", ttl_s=45)
                    self.assertTrue(renewed["renewed"])
                    rel = codex.tool("hub_lock", action="release", resource=r"path:D:\proj\src")
                    self.assertTrue(rel["released"])

                    # TTL expiration avoids deadlock without release
                    short_lock = codex.tool("hub_lock", action="acquire", resource="foreground_input", ttl_s=1)
                    self.assertTrue(short_lock["acquired"])
                    waited = claude.tool("hub_lock", action="acquire", resource="foreground_input", ttl_s=20, wait_timeout_s=3.0)
                    self.assertTrue(waited["acquired"])
                    self.assertEqual(waited["holder_agent_id"], "claude")
                finally:
                    codex.request("DELETE")
                    claude.request("DELETE")

    def test_foreground_input_lock_blocks_before_os_input_and_shared_read_allows_concurrency(self):
        with TemporaryDirectory() as tmp, socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            with (
                stage_hub(Path(tmp), listener) as (state, _controls, observer, port),
                fixture_approvals(),
            ):
                codex = Client(port, state.token())
                claude = Client(port, state.token())
                try:
                    codex.tool("agent_register", action="register", agent_id="codex", client_type="codex")
                    claude.tool("agent_register", action="register", agent_id="claude", client_type="claude")

                    win_ref = codex.tool("list_windows")["windows"][0]["window"]
                    win_b_ref = claude.tool("list_windows")["windows"][0]["window"]

                    # Exclusive foreground lock held by codex blocks claude before focus_window/type_text touch OS
                    acq = codex.tool("hub_lock", action="acquire", resource="foreground_input", ttl_s=30)
                    self.assertTrue(acq["acquired"])

                    # Claude tries focus_window & type_text -> blocked with LOCK_HELD before calling observer.focus_window
                    grant_a = codex.tool("select_window", window=win_ref, focus=False)
                    self.assertEqual(grant_a["lease_mode"], "exclusive")

                    # Another agent trying exclusive select on the SAME window gets LOCK_HELD
                    err_win = claude.tool("select_window", window=win_b_ref, focus=False, denied=True)
                    self.assertIn("LOCK_HELD", json.dumps(err_win))

                    # Now release codex window grant & test foreground_input lock against another window/action
                    codex.tool("end_desktop_session", desktop_session=grant_a["desktop_session"])
                    grant_b = claude.tool("select_window", window=win_b_ref, focus=False)

                    focus_calls = 0
                    orig_focus = observer.focus_window

                    def tracked_focus(hwnd, **kwargs):
                        nonlocal focus_calls
                        focus_calls += 1
                        return orig_focus(hwnd, **kwargs)

                    with patch.object(observer, "focus_window", side_effect=tracked_focus), patch(
                        "gemini_computer_use.desktop.send_input"
                    ) as mock_send:
                        err_focus = claude.tool("focus_window", lease=grant_b["lease"], denied=True)
                        self.assertIn("LOCK_HELD", json.dumps(err_focus))
                        err_type = claude.tool("type_text", lease=grant_b["lease"], text="hello", denied=True)
                        self.assertIn("LOCK_HELD", json.dumps(err_type))
                        self.assertEqual(focus_calls, 0)
                        mock_send.assert_not_called()

                    codex.tool("hub_lock", action="release", resource="foreground_input")
                    ok_focus = claude.tool("focus_window", lease=grant_b["lease"])
                    self.assertTrue(ok_focus["foreground"])
                    claude.tool("end_desktop_session", desktop_session=grant_b["desktop_session"])

                    # Concurrent shared_read leases on same window succeed for read-only, block writes
                    s1 = codex.tool(
                        "select_window", window=win_ref, background=True, focus=False, lease_mode="shared_read"
                    )
                    s2 = claude.tool(
                        "select_window", window=win_b_ref, background=True, focus=False, lease_mode="shared_read"
                    )
                    self.assertEqual(s1["lease_mode"], "shared_read")
                    self.assertEqual(s2["lease_mode"], "shared_read")
                    err_write = claude.tool("focus_window", lease=s2["lease"], denied=True)
                    self.assertIn("LOCK_HELD", json.dumps(err_write))
                finally:
                    codex.request("DELETE")
                    claude.request("DELETE")

    def test_async_mail_wakeup_status_emergency_stop_and_admin_release(self):
        with TemporaryDirectory() as tmp, socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            with stage_hub(Path(tmp), listener, hub_local_token="secret-hub-token") as (state, _controls, _obs, port):
                codex = Client(port, state.token())
                claude = Client(port, state.token())
                try:
                    codex.tool("agent_register", action="register", agent_id="codex", client_type="codex")
                    claude.tool("agent_register", action="register", agent_id="claude", client_type="claude")

                    # Unauthorized admin calls must fail closed
                    self.assertEqual(admin_request(port, "GET", "/_hub/admin/status", None)[0], 401)
                    self.assertEqual(admin_request(port, "POST", "/_hub/admin/release-all-locks", "wrong")[0], 401)

                    wait_result: dict = {}

                    def wait_thread():
                        wait_result["resp"] = claude.tool("hub_mail", action="wait", timeout_s=8.0)

                    t0 = time.monotonic()
                    thread = threading.Thread(target=wait_thread, daemon=True)
                    thread.start()
                    time.sleep(0.25)
                    sent = codex.tool(
                        "hub_mail",
                        action="send",
                        to_agent="claude",
                        subject="ui-ready",
                        body="Patch applied cleanly",
                        artifacts=[r"src\gemini_computer_use\coordination.py"],
                    )
                    thread.join(timeout=4.0)
                    elapsed = time.monotonic() - t0
                    self.assertFalse(thread.is_alive())
                    self.assertLess(elapsed, 2.5)
                    waited = wait_result["resp"]
                    self.assertFalse(waited["timed_out"])
                    self.assertEqual(waited["count"], 1)
                    msg = waited["messages"][0]
                    self.assertEqual(msg["id"], sent["message_id"])
                    self.assertEqual(msg["from_agent"], "codex")
                    self.assertEqual(msg["artifacts"], [r"src\gemini_computer_use\coordination.py"])

                    ack = claude.tool("hub_mail", action="ack", message_ids=[msg["id"]])
                    self.assertEqual(ack["acked_count"], 1)
                    inbox_after = claude.tool("hub_mail", action="inbox")
                    self.assertEqual(inbox_after["count"], 0)

                    # Lock + get_status coordination summary + admin release-all-locks + audit
                    codex.tool("hub_lock", action="acquire", resource="foreground_input", ttl_s=60)
                    status_tool = codex.tool("get_status")
                    self.assertEqual(status_tool["coordination"]["online_count"], 2)
                    self.assertEqual(status_tool["coordination"]["lock_count"], 1)

                    adm_code, adm_body = admin_request(port, "GET", "/_hub/admin/status", "secret-hub-token")
                    self.assertEqual(adm_code, 200)
                    self.assertEqual(adm_body["coordination"]["lock_count"], 1)

                    rel_code, rel_body = admin_request(port, "POST", "/_hub/admin/release-all-locks", "secret-hub-token")
                    self.assertEqual(rel_code, 200)
                    self.assertEqual(rel_body["released"], 1)
                    self.assertEqual(rel_body["coordination"]["lock_count"], 0)

                    audit_events = codex.tool("get_audit_log", limit=10)["events"]
                    self.assertTrue(any(ev.get("tool") == "hub_release_all_locks" for ev in audit_events))

                    # Emergency stop clears locks & freezes acquisitions
                    codex.tool("hub_lock", action="acquire", resource="path:C:/temp/work", ttl_s=60)
                    stop_res = codex.tool("emergency_stop")
                    self.assertTrue(stop_res["stopped"])
                    self.assertEqual(stop_res["coordination"]["lock_count"], 0)
                    self.assertTrue(stop_res["coordination"]["emergency_stopped"])
                    frozen = claude.tool("hub_lock", action="acquire", resource="foreground_input", ttl_s=10)
                    self.assertFalse(frozen["acquired"])
                    self.assertEqual(frozen["error_code"], "EMERGENCY_STOP")
                finally:
                    codex.request("DELETE")
                    claude.request("DELETE")

    def test_dual_stdio_subprocesses_share_single_hub_daemon(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime_path = root / "hub-runtime.json"
            state_dir = root / "state"
            db_path = root / "coordination.db"
            env = {
                **os.environ,
                "PYTHONPATH": str(REPO_ROOT / "src"),
                "GEMINI_MCP_DISABLE_UPDATE_CHECK": "1",
                "GEMINI_MCP_HUB_RUNTIME_PATH": str(runtime_path),
                "GEMINI_MCP_STATE_DIR": str(state_dir),
                "GEMINI_MCP_COORDINATION_DB": str(db_path),
                "GEMINI_MCP_HUB_PORT": "0",
                "PYTHONUTF8": "1",
            }
            env.pop("GEMINI_MCP_NO_HUB_BRIDGE", None)

            def launch_stdio():
                return subprocess.Popen(
                    [sys.executable, "-m", "gemini_computer_use", "--stdio"],
                    cwd=str(root),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=env,
                )

            def rpc(proc: subprocess.Popen, req_id: int, method: str, params: dict | None = None, *, notice: bool = False):
                assert proc.stdin is not None and proc.stdout is not None
                payload = {"jsonrpc": "2.0", "method": method, "params": params or {}}
                if not notice:
                    payload["id"] = req_id
                proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
                proc.stdin.flush()
                if notice:
                    return None
                while True:
                    raw = proc.stdout.readline()
                    if not raw:
                        err = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
                        self.fail(f"EOF from bridged --stdio process; stderr={err}")
                    msg = json.loads(raw.decode("utf-8"))
                    if msg.get("id") == req_id:
                        return msg

            def init_proc(proc: subprocess.Popen, name: str):
                init_resp = rpc(
                    proc, 1, "initialize",
                    {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": name, "version": "1.0"},
                    },
                )
                self.assertIn("result", init_resp)
                rpc(proc, 0, "notifications/initialized", {}, notice=True)

            def call_tool(proc: subprocess.Popen, req_id: int, name: str, arguments: dict) -> dict:
                resp = rpc(proc, req_id, "tools/call", {"name": name, "arguments": arguments})
                self.assertFalse(resp["result"].get("isError", False), f"{name} returned error: {resp}")
                return json.loads(resp["result"]["content"][0]["text"])

            daemon_pid: int | None = None
            p1 = launch_stdio()
            try:
                init_proc(p1, "codex-stdio")
                self.assertTrue(runtime_path.is_file())
                runtime_data = json.loads(runtime_path.read_text(encoding="utf-8"))
                daemon_pid = int(runtime_data["pid"])
                self.assertNotEqual(daemon_pid, p1.pid)

                p2 = launch_stdio()
                try:
                    init_proc(p2, "claude-stdio")
                    runtime_data_2 = json.loads(runtime_path.read_text(encoding="utf-8"))
                    self.assertEqual(int(runtime_data_2["pid"]), daemon_pid)

                    call_tool(p1, 2, "agent_register", {"action": "register", "agent_id": "codex", "client_type": "codex"})
                    call_tool(p2, 2, "agent_register", {"action": "register", "agent_id": "claude", "client_type": "claude"})

                    agents = call_tool(p2, 3, "agent_register", {"action": "list"})
                    self.assertEqual({a["agent_id"] for a in agents["agents"]}, {"codex", "claude"})

                    lock_res = call_tool(p1, 3, "hub_lock", {"action": "acquire", "resource": "foreground_input", "ttl_s": 30})
                    self.assertTrue(lock_res["acquired"])
                    blocked = call_tool(p2, 4, "hub_lock", {"action": "acquire", "resource": "foreground_input", "ttl_s": 30})
                    self.assertFalse(blocked["acquired"])
                    self.assertEqual(blocked["error_code"], "LOCK_HELD")
                    self.assertEqual(blocked["holder_agent_id"], "codex")

                    call_tool(
                        p1, 4, "hub_mail",
                        {"action": "send", "to_agent": "claude", "subject": "handoff", "body": "Ready for review"},
                    )
                    inbox = call_tool(p2, 5, "hub_mail", {"action": "inbox"})
                    self.assertEqual(inbox["count"], 1)
                    self.assertEqual(inbox["messages"][0]["from_agent"], "codex")
                    self.assertEqual(inbox["messages"][0]["body"], "Ready for review")
                finally:
                    if p2.stdin and not p2.stdin.closed:
                        p2.stdin.close()
                    p2.wait(timeout=10)
            finally:
                if p1.stdin and not p1.stdin.closed:
                    p1.stdin.close()
                p1.wait(timeout=10)
                if daemon_pid:
                    import ctypes

                    handle = ctypes.windll.kernel32.OpenProcess(0x00100000, False, daemon_pid)
                    subprocess.run(["taskkill", "/T", "/F", "/PID", str(daemon_pid)], capture_output=True)
                    if handle:
                        ctypes.windll.kernel32.WaitForSingleObject(handle, 5000)
                        ctypes.windll.kernel32.CloseHandle(handle)
                runtime_path.unlink(missing_ok=True)
