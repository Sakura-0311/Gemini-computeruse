"""Tests for Phase B: SQLite shared task board, git worktree isolation, and controlled CLI dispatcher."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import ctypes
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

import uvicorn

from desktop_smoke import Client, use_fixture_observer
from gemini_computer_use.cli_dispatcher import CliDispatcher
from gemini_computer_use.core import Controls
from gemini_computer_use.recovery import recovery_text
from gemini_computer_use.server import create_app
from gemini_computer_use.state import LocalState
from gemini_computer_use.worktree_manager import validate_repo_path


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    for cmd in (
        ["git", "init"],
        ["git", "config", "user.name", "Phase B Test"],
        ["git", "config", "user.email", "phaseb@example.invalid"],
    ):
        subprocess.run(cmd, cwd=str(repo_dir), check=True, capture_output=True, text=True)
    (repo_dir / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo_dir), check=True, capture_output=True, text=True)
    subprocess.run(["git", "commit", "-m", "initial commit"], cwd=str(repo_dir), check=True, capture_output=True, text=True)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        SYNCHRONIZE = 0x00100000
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        WAIT_TIMEOUT = 0x00000102
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            return kernel32.WaitForSingleObject(handle, 0) == WAIT_TIMEOUT
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _admin_call(port: int, method: str, path: str, token: str | None) -> tuple[int, dict | None]:
    headers = {"Accept": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
        conn.request(method, path, body=b"" if method == "POST" else None, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, (json.loads(raw.decode("utf-8")) if raw else None)


@contextmanager
def stage_phase_b(folder: Path, listener: socket.socket, *, hub_local_token: str = "phaseb-hub-token"):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "config.toml").write_text('tool_profile = "gemini_v1_full"\n', encoding="ascii")
    state = LocalState(folder)
    state.initialize()
    controls = Controls(state, coordination_db_path=folder / "coordination.db")
    use_fixture_observer(controls)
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
            yield state, controls, port
        finally:
            server.should_exit = True
            worker.join(8)
            controls.shutdown()


_MOCK_CLI_SCRIPT = r"""
import os
import subprocess
import sys
import time
from pathlib import Path

prompt = sys.argv[-1]
agent_id = os.environ.get("GEMINI_MCP_AGENT_ID", "")
task_id = os.environ.get("GEMINI_MCP_TASK_ID", "")
worktree = os.environ.get("GEMINI_MCP_WORKTREE", "")
git_prompt = os.environ.get("GIT_TERMINAL_PROMPT", "")
secret_leak = os.environ.get("GEMINI_MCP_LOCAL_TOKEN", "")

print(f"BOOT agent={agent_id} task={task_id} git_prompt={git_prompt} leak={bool(secret_leak)}", flush=True)
print(f"CWD={os.getcwd()}", flush=True)

if prompt == "stream_and_edit":
    print("STEP1: starting work", flush=True)
    time.sleep(0.05)
    target_dir = Path(worktree) if worktree else Path.cwd()
    (target_dir / "worker_output.txt").write_text("phase-b-artifact\n", encoding="utf-8")
    print("STEP2: UTF8中文日志输出完毕", flush=True)
    sys.exit(0)
elif prompt.startswith("sleep_tree:"):
    marker_file = Path(prompt.split(":", 1)[1])
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    marker_file.write_text(f"{os.getpid()},{child.pid}", encoding="utf-8")
    print(f"SLEEPING child={child.pid}", flush=True)
    time.sleep(60)
"""


class PhaseBTasksAndDispatchTests(unittest.TestCase):
    def test_task_board_claim_race_dependencies_and_wait(self):
        with TemporaryDirectory() as tmp, socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            with stage_phase_b(Path(tmp), listener) as (state, _controls, port):
                codex = Client(port, state.token())
                claude = Client(port, state.token())
                try:
                    codex.tool("agent_register", action="register", agent_id="codex", client_type="codex")
                    claude.tool("agent_register", action="register", agent_id="claude", client_type="claude")

                    dep1 = codex.tool("hub_task", action="create", title="Phase B step 1")["task"]["task_id"]
                    dep2 = codex.tool("hub_task", action="create", title="Phase B step 2")["task"]["task_id"]
                    downstream = codex.tool(
                        "hub_task",
                        action="create",
                        title="Downstream merge",
                        depends_on=[dep1, dep2],
                    )["task"]["task_id"]

                    # Recovery hints must be registered for new error codes
                    for code in ("TASK_ALREADY_CLAIMED", "DEPENDENCIES_UNMET", "WORKTREE_DIRTY"):
                        self.assertIn(f'"code":"{code}"', recovery_text(code, "detail", tool="hub_task"))

                    # Both claim and spawn must be rejected while dependencies are unmet
                    blocked_claim = claude.tool("hub_task", action="claim", task_id=downstream)
                    self.assertFalse(blocked_claim["ok"])
                    self.assertEqual(blocked_claim["error_code"], "DEPENDENCIES_UNMET")
                    self.assertEqual(set(blocked_claim["blocking_task_ids"]), {dep1, dep2})

                    blocked_spawn = claude.tool(
                        "hub_dispatch", action="spawn", adapter="codex", prompt="noop", task_id=downstream,
                    )
                    self.assertFalse(blocked_spawn["ok"])
                    self.assertEqual(blocked_spawn["error_code"], "DEPENDENCIES_UNMET")
                    self.assertEqual(set(blocked_spawn["blocking_task_ids"]), {dep1, dep2})

                    # Concurrent claim race on dep1: strictly 1 succeeds, 1 receives TASK_ALREADY_CLAIMED
                    def race_claim(agent_name: str):
                        c = Client(port, state.token())
                        try:
                            return c.tool("hub_task", action="claim", task_id=dep1, agent_id=agent_name)
                        finally:
                            c.request("DELETE")

                    with ThreadPoolExecutor(max_workers=2) as pool:
                        results = list(pool.map(race_claim, ["codex", "claude"]))
                    wins = [r for r in results if r.get("claimed")]
                    losses = [r for r in results if not r.get("claimed")]
                    self.assertEqual(len(wins), 1)
                    self.assertEqual(len(losses), 1)
                    self.assertEqual(losses[0]["error_code"], "TASK_ALREADY_CLAIMED")

                    # Wait(mode="all") wakes cleanly within <2s once both dependencies complete
                    wait_box: dict = {}
                    observer_client = Client(port, state.token(), timeout=12)

                    def wait_worker():
                        wait_box["res"] = observer_client.tool(
                            "hub_task", action="wait", task_ids=[dep1, dep2], mode="all", timeout_s=8.0,
                        )

                    try:
                        t0 = time.monotonic()
                        thread = threading.Thread(target=wait_worker, daemon=True)
                        thread.start()
                        time.sleep(0.2)
                        codex.tool("hub_task", action="complete", task_id=dep1, summary="dep1 done")
                        time.sleep(0.2)
                        claude.tool("hub_task", action="claim", task_id=dep2)
                        claude.tool("hub_task", action="complete", task_id=dep2, summary="dep2 done")
                        thread.join(timeout=4.0)
                        elapsed = time.monotonic() - t0
                        self.assertFalse(thread.is_alive())
                        self.assertLess(elapsed, 2.5)
                        self.assertFalse(wait_box["res"]["timed_out"])
                        self.assertEqual(set(wait_box["res"]["completed_task_ids"]), {dep1, dep2})
                    finally:
                        observer_client.request("DELETE")

                    # Downstream claim succeeds once dependencies complete
                    ok_claim = claude.tool("hub_task", action="claim", task_id=downstream)
                    self.assertTrue(ok_claim["claimed"])
                    self.assertEqual(ok_claim["task"]["status"], "claimed")

                    listed = codex.tool("hub_task", action="list", status="claimed", prefix="Downstream")
                    self.assertEqual([t["task_id"] for t in listed["tasks"]], [downstream])

                    status_snap = codex.tool("get_status")
                    self.assertEqual(status_snap["coordination"]["active_tasks"], 1)
                finally:
                    codex.request("DELETE")
                    claude.request("DELETE")

    def test_real_git_repo_worktree_isolation_and_dirty_cleanup(self):
        with TemporaryDirectory() as tmp, socket.socket() as listener:
            root = Path(tmp)
            repo = root / "sample-repo"
            _init_git_repo(repo)
            listener.bind(("127.0.0.1", 0))
            listener.listen()

            # Protected or non-git paths must be rejected
            with self.assertRaises(ValueError):
                validate_repo_path("C:\\")
            if os.environ.get("SystemRoot"):
                with self.assertRaises(ValueError):
                    validate_repo_path(os.environ["SystemRoot"])
            non_git = root / "not-git"
            non_git.mkdir()
            with self.assertRaises(ValueError):
                validate_repo_path(str(non_git))

            with stage_phase_b(root / "state", listener) as (state, _controls, port):
                c1 = Client(port, state.token())
                c2 = Client(port, state.token())
                try:
                    c1.tool("agent_register", action="register", agent_id="codex", client_type="codex")
                    c2.tool("agent_register", action="register", agent_id="claude", client_type="claude")

                    t1 = c1.tool(
                        "hub_task",
                        action="create",
                        title="Isolated wt 1",
                        repo_path=str(repo),
                        worktree_mode="auto",
                    )["task"]["task_id"]
                    t2 = c2.tool(
                        "hub_task",
                        action="create",
                        title="Isolated wt 2",
                        repo_path=str(repo),
                        worktree_mode="auto",
                    )["task"]["task_id"]

                    def claim_task(pair):
                        client, tid = pair
                        return client.tool("hub_task", action="claim", task_id=tid)

                    with ThreadPoolExecutor(max_workers=2) as pool:
                        res1, res2 = list(pool.map(claim_task, [(c1, t1), (c2, t2)]))

                    self.assertTrue(res1["claimed"])
                    self.assertTrue(res2["claimed"])
                    wt1 = Path(res1["worktree"]["worktree_path"])
                    wt2 = Path(res2["worktree"]["worktree_path"])
                    self.assertTrue(wt1.is_dir())
                    self.assertTrue(wt2.is_dir())
                    self.assertNotEqual(wt1, wt2)
                    self.assertEqual(res1["worktree"]["branch_name"], f"agent/{t1}")
                    self.assertEqual(res2["worktree"]["branch_name"], f"agent/{t2}")

                    b1 = subprocess.check_output(["git", "branch", "--show-current"], cwd=str(wt1), text=True).strip()
                    b2 = subprocess.check_output(["git", "branch", "--show-current"], cwd=str(wt2), text=True).strip()
                    self.assertEqual(b1, f"agent/{t1}")
                    self.assertEqual(b2, f"agent/{t2}")

                    # Each worktree must hold an exclusive path lock under its owner
                    conflict = c2.tool("hub_lock", action="acquire", resource=f"path:{wt1}")
                    self.assertFalse(conflict["acquired"])
                    self.assertEqual(conflict["error_code"], "LOCK_HELD")
                    self.assertEqual(conflict["holder_agent_id"], "codex")

                    # Dirty uncommitted file blocks cleanup unless force=True
                    (wt1 / "dirty.txt").write_text("uncommitted", encoding="utf-8")
                    dirty_res = c1.tool("hub_task", action="cleanup_worktree", task_id=t1)
                    self.assertFalse(dirty_res["ok"])
                    self.assertEqual(dirty_res["error_code"], "WORKTREE_DIRTY")
                    self.assertTrue(wt1.is_dir())

                    forced_res = c1.tool("hub_task", action="cleanup_worktree", task_id=t1, force=True)
                    self.assertTrue(forced_res["ok"])
                    self.assertTrue(forced_res["cleaned"])
                    self.assertFalse(wt1.exists())

                    res_wt2 = c2.tool("hub_task", action="cleanup_worktree", task_id=t2, force=True)
                    self.assertTrue(res_wt2["cleaned"])
                    self.assertFalse(wt2.exists())

                    # After cleanup, path lock is freed
                    reacquired = c2.tool("hub_lock", action="acquire", resource=f"path:{wt1}")
                    self.assertTrue(reacquired["acquired"])

                    wt_list = subprocess.check_output(["git", "worktree", "list"], cwd=str(repo), text=True)
                    self.assertEqual(len([line for line in wt_list.splitlines() if line.strip()]), 1)
                finally:
                    c1.request("DELETE")
                    c2.request("DELETE")

    def test_controlled_cli_dispatch_logs_mail_limits_and_emergency_stop(self):
        with TemporaryDirectory() as tmp, socket.socket() as listener:
            root = Path(tmp)
            repo = root / "dispatch-repo"
            _init_git_repo(repo)
            mock_script = root / "mock_cli.py"
            mock_script.write_text(_MOCK_CLI_SCRIPT, encoding="utf-8")
            marker_file = root / "sleep_pids.txt"

            listener.bind(("127.0.0.1", 0))
            listener.listen()

            # Production config must reject shells / arbitrary python executables
            for bad_exe in (sys.executable, "C:\\Windows\\System32\\cmd.exe"):
                if Path(bad_exe).is_file():
                    with self.assertRaises(ValueError):
                        CliDispatcher._validate_production_executable("codex", bad_exe)

            with stage_phase_b(root / "state", listener, hub_local_token="secret-phaseb-admin") as (state, controls, port):
                controls.dispatcher.set_test_adapter_overrides({
                    "codex": {"executable": sys.executable, "args_prefix": ["-u", str(mock_script)]},
                    "claude": {"executable": sys.executable, "args_prefix": ["-u", str(mock_script)]},
                })
                # Write max_concurrent_workers=1 to verify concurrency cap cleanly
                controls.dispatcher.adapters_path.write_text(
                    json.dumps({"max_concurrent_workers": 1}), encoding="utf-8",
                )

                lead = Client(port, state.token())
                try:
                    lead.tool("agent_register", action="register", agent_id="lead-agent", client_type="antigravity")

                    # Illegal adapter name rejected at MCP layer and Python layer
                    bad_mcp = lead.tool(
                        "hub_dispatch", action="spawn", adapter="powershell", prompt="Get-Process", denied=True,
                    )
                    self.assertTrue(bad_mcp["isError"])
                    with self.assertRaises(ValueError):
                        controls.dispatcher.spawn(adapter="bash", prompt="ls", caller_agent_id="lead-agent")

                    # Task with auto worktree -> spawn forces worktree cwd, logs stream, completion sends hub_mail
                    task = lead.tool(
                        "hub_task",
                        action="create",
                        title="CLI dispatch worktree edit",
                        repo_path=str(repo),
                        worktree_mode="auto",
                    )["task"]
                    claimed = lead.tool("hub_task", action="claim", task_id=task["task_id"])
                    wt_path = claimed["worktree"]["worktree_path"]

                    spawned = lead.tool(
                        "hub_dispatch",
                        action="spawn",
                        adapter="codex",
                        task_id=task["task_id"],
                        cwd=str(root),  # Must be ignored in favor of bound worktree_path
                        prompt="stream_and_edit",
                    )
                    self.assertTrue(spawned["ok"])
                    self.assertEqual(Path(spawned["cwd"]).resolve(), Path(wt_path).resolve())
                    run_id = spawned["run_id"]

                    mail = lead.tool("hub_mail", action="wait", timeout_s=8.0)
                    self.assertFalse(mail["timed_out"])
                    self.assertGreaterEqual(mail["count"], 1)
                    note = mail["messages"][0]
                    self.assertIn("[dispatch:done]", note["subject"])
                    self.assertIn("worker_output.txt", note["body"])
                    self.assertIn(spawned["log_path"], note["artifacts"])
                    self.assertIn(wt_path, note["artifacts"])
                    lead.tool("hub_mail", action="ack", message_ids=[note["id"]])

                    # Incremental byte-offset log reading
                    collected = []
                    offset = 0
                    while True:
                        chunk = lead.tool(
                            "hub_dispatch", action="logs", run_id=run_id, offset=offset, max_bytes=24,
                        )
                        self.assertTrue(chunk["ok"])
                        if chunk["bytes_read"] == 0:
                            break
                        collected.append(chunk["content"])
                        offset = chunk["next_offset"]
                        if chunk["eof"]:
                            break
                    full_log = "".join(collected)
                    self.assertIn("STEP2: UTF8中文日志输出完毕", full_log)
                    self.assertIn("git_prompt=0", full_log)
                    self.assertIn("leak=False", full_log)

                    # Spawn long-running sleeping tree to test concurrency limit + cancel + Esc emergency stop
                    sleep_run = lead.tool(
                        "hub_dispatch",
                        action="spawn",
                        adapter="claude",
                        prompt=f"sleep_tree:{marker_file}",
                    )
                    self.assertTrue(sleep_run["ok"])
                    sleep_run_id = sleep_run["run_id"]

                    deadline = time.monotonic() + 6.0
                    while not marker_file.is_file() and time.monotonic() < deadline:
                        time.sleep(0.05)
                    self.assertTrue(marker_file.is_file())
                    parent_pid_s, child_pid_s = marker_file.read_text(encoding="utf-8").split(",")
                    parent_pid, child_pid = int(parent_pid_s), int(child_pid_s)
                    self.assertTrue(_pid_alive(parent_pid))
                    self.assertTrue(_pid_alive(child_pid))

                    # Second concurrent spawn must hit CONCURRENCY_LIMIT
                    capped = lead.tool("hub_dispatch", action="spawn", adapter="codex", prompt="stream_and_edit")
                    self.assertFalse(capped["ok"])
                    self.assertEqual(capped["error_code"], "CONCURRENCY_LIMIT")

                    # get_status & admin /_hub/admin/status reflect running_dispatches=1
                    self.assertEqual(lead.tool("get_status")["coordination"]["running_dispatches"], 1)
                    adm_code, adm_json = _admin_call(port, "GET", "/_hub/admin/status", "secret-phaseb-admin")
                    self.assertEqual(adm_code, 200)
                    self.assertEqual(adm_json["coordination"]["running_dispatches"], 1)

                    # Admin cancel endpoint must reject missing/invalid token with 401
                    self.assertEqual(_admin_call(port, "POST", "/_hub/admin/cancel-all-dispatches", None)[0], 401)

                    # Controls.stop() (Esc emergency stop) must immediately kill entire worker process tree
                    controls.stop()
                    wait_dead = time.monotonic() + 5.0
                    while (_pid_alive(parent_pid) or _pid_alive(child_pid)) and time.monotonic() < wait_dead:
                        time.sleep(0.05)
                    self.assertFalse(_pid_alive(parent_pid))
                    self.assertFalse(_pid_alive(child_pid))

                    run_after = controls.dispatcher.run_status(run_id=sleep_run_id)["run"]
                    self.assertEqual(run_after["status"], "canceled")
                    self.assertEqual(controls.hub.summary()["running_dispatches"], 0)
                    events = state.recent_audit(15)
                    self.assertTrue(any(ev.get("tool") == "hub_dispatch_emergency_stop" for ev in events))
                finally:
                    lead.request("DELETE")

    def test_dispatch_cancel_and_admin_cancel_all(self):
        with TemporaryDirectory() as tmp, socket.socket() as listener:
            root = Path(tmp)
            mock_script = root / "mock_cli.py"
            mock_script.write_text(_MOCK_CLI_SCRIPT, encoding="utf-8")
            marker1 = root / "p1.txt"
            marker2 = root / "p2.txt"
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            with stage_phase_b(root / "state", listener, hub_local_token="adm-secret") as (state, controls, port):
                controls.dispatcher.set_test_adapter_overrides({
                    "codex": {"executable": sys.executable, "args_prefix": ["-u", str(mock_script)]},
                    "gemini": {"executable": sys.executable, "args_prefix": ["-u", str(mock_script)]},
                })
                lead = Client(port, state.token())
                try:
                    # Run 1: cancel individually via hub_dispatch(action="cancel")
                    r1 = lead.tool("hub_dispatch", action="spawn", adapter="codex", prompt=f"sleep_tree:{marker1}")
                    self.assertTrue(r1["ok"])
                    deadline = time.monotonic() + 5.0
                    while not marker1.is_file() and time.monotonic() < deadline:
                        time.sleep(0.05)
                    p1, c1 = (int(x) for x in marker1.read_text(encoding="utf-8").split(","))
                    controls.hub.try_acquire_lock(
                        resource="foreground_input",
                        agent_id=r1["worker_agent_id"],
                        session_key="worker-s",
                        ttl_s=60,
                    )
                    cancel_res = lead.tool("hub_dispatch", action="cancel", run_id=r1["run_id"])
                    self.assertTrue(cancel_res["canceled"])
                    self.assertEqual(cancel_res["released_locks"], 1)
                    self.assertFalse(_pid_alive(p1))
                    self.assertFalse(_pid_alive(c1))

                    # Run 2: cancel via POST /_hub/admin/cancel-all-dispatches
                    r2 = lead.tool("hub_dispatch", action="spawn", adapter="gemini", prompt=f"sleep_tree:{marker2}")
                    self.assertTrue(r2["ok"])
                    deadline = time.monotonic() + 5.0
                    while not marker2.is_file() and time.monotonic() < deadline:
                        time.sleep(0.05)
                    p2, c2 = (int(x) for x in marker2.read_text(encoding="utf-8").split(","))

                    code, payload = _admin_call(port, "POST", "/_hub/admin/cancel-all-dispatches", "adm-secret")
                    self.assertEqual(code, 200)
                    self.assertEqual(payload["canceled"], 1)
                    self.assertEqual(payload["coordination"]["running_dispatches"], 0)
                    self.assertFalse(_pid_alive(p2))
                    self.assertFalse(_pid_alive(c2))
                    events = lead.tool("get_audit_log", limit=10)["events"]
                    self.assertTrue(any(ev.get("tool") == "hub_cancel_all_dispatches" for ev in events))
                finally:
                    lead.request("DELETE")
