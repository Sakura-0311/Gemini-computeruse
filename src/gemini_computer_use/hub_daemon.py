"""Local hub daemon discovery, singleton locking, and runtime descriptor management."""

from __future__ import annotations

from collections.abc import Sequence
import ctypes
from ctypes import wintypes
import hashlib
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any

from . import SERVER_NAME, VERSION
from .oauth import default_user_data_dir

_RUNTIME_FILENAME = "hub-runtime.json"
_KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True) if os.name == "nt" else None
_WAIT_OBJECT_0 = 0x00000000
_WAIT_ABANDONED = 0x00000080

if _KERNEL32 is not None:
    _KERNEL32.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    _KERNEL32.CreateMutexW.restype = wintypes.HANDLE
    _KERNEL32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    _KERNEL32.WaitForSingleObject.restype = wintypes.DWORD
    _KERNEL32.ReleaseMutex.argtypes = (wintypes.HANDLE,)
    _KERNEL32.ReleaseMutex.restype = wintypes.BOOL
    _KERNEL32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _KERNEL32.CloseHandle.restype = wintypes.BOOL


def default_hub_runtime_path() -> Path:
    override = os.environ.get("GEMINI_MCP_HUB_RUNTIME_PATH", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return default_user_data_dir() / _RUNTIME_FILENAME


def _mutex_name_for_path(runtime_path: Path) -> str:
    digest = hashlib.sha256(str(runtime_path.resolve()).encode("utf-8", errors="replace")).hexdigest()[:16]
    return f"Local\\GeminiComputerUseMCPHub_{digest}"


class LocalHubMutex:
    """Cross-process Windows named mutex scoped to a runtime descriptor path."""

    def __init__(self, runtime_path: Path | None = None, *, timeout_s: float = 15.0) -> None:
        self.runtime_path = (runtime_path or default_hub_runtime_path()).resolve()
        self.timeout_s = max(0.5, float(timeout_s))
        self.name = _mutex_name_for_path(self.runtime_path)
        self._handle: wintypes.HANDLE | None = None
        self._acquired = False
        self._fallback_lock = threading.Lock()

    def __enter__(self) -> LocalHubMutex:
        if _KERNEL32 is None:
            self._fallback_lock.acquire()
            self._acquired = True
            return self
        handle = _KERNEL32.CreateMutexW(None, False, self.name)
        if not handle:
            err = ctypes.get_last_error()
            raise OSError(err, f"CreateMutexW failed for {self.name}")
        self._handle = handle
        wait_ms = max(1, int(self.timeout_s * 1000))
        rc = _KERNEL32.WaitForSingleObject(handle, wait_ms)
        if rc not in (_WAIT_OBJECT_0, _WAIT_ABANDONED):
            _KERNEL32.CloseHandle(handle)
            self._handle = None
            raise TimeoutError(f"Timed out waiting for local hub mutex ({self.name}, rc={rc}).")
        self._acquired = True
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if _KERNEL32 is None:
            if self._acquired:
                self._acquired = False
                self._fallback_lock.release()
            return
        if self._handle:
            try:
                if self._acquired:
                    _KERNEL32.ReleaseMutex(self._handle)
            finally:
                self._acquired = False
                _KERNEL32.CloseHandle(self._handle)
                self._handle = None


def read_hub_runtime(runtime_path: Path | None = None) -> dict[str, Any] | None:
    path = runtime_path or default_hub_runtime_path()
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict):
            return None
        port = int(data.get("port", 0))
        token = str(data.get("local_token", "")).strip()
        if port <= 0 or not token:
            return None
        return data
    except (OSError, ValueError, TypeError):
        return None


def write_hub_runtime(
    info: dict[str, Any],
    runtime_path: Path | None = None,
) -> Path:
    path = (runtime_path or default_hub_runtime_path()).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(info, ensure_ascii=False, indent=2) + "\n"
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return path


def clear_hub_runtime(
    runtime_path: Path | None = None,
    *,
    pid: int | None = None,
    local_token: str | None = None,
) -> bool:
    path = (runtime_path or default_hub_runtime_path()).resolve()
    if pid is not None or local_token is not None:
        current = read_hub_runtime(path)
        if current is None:
            return False
        if pid is not None and current.get("pid") != pid:
            return False
        if local_token is not None and current.get("local_token") != local_token:
            return False
    try:
        path.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def build_hub_runtime_info(
    *,
    port: int,
    local_token: str,
    access_mode: str,
    state_dir: Path,
    db_path: Path,
    pid: int | None = None,
) -> dict[str, Any]:
    actual_pid = os.getpid() if pid is None else int(pid)
    return {
        "server": SERVER_NAME,
        "version": VERSION,
        "pid": actual_pid,
        "host": "127.0.0.1",
        "port": int(port),
        "url": f"http://127.0.0.1:{int(port)}/mcp",
        "admin_url": f"http://127.0.0.1:{int(port)}/_hub/admin",
        "local_token": local_token,
        "access_mode": access_mode,
        "state_dir": str(state_dir),
        "db_path": str(db_path),
        "started_at": round(time.time(), 3),
    }


def probe_hub_daemon(info: dict[str, Any] | None, *, timeout_s: float = 1.5) -> dict[str, Any] | None:
    """Return admin status JSON when the runtime descriptor points to a live hub daemon."""
    if not info:
        return None
    try:
        host = str(info.get("host") or "127.0.0.1")
        port = int(info.get("port", 0))
        token = str(info.get("local_token", "")).strip()
        expected_pid = info.get("pid")
    except (TypeError, ValueError):
        return None
    if port <= 0 or not token or host not in {"127.0.0.1", "localhost"}:
        return None
    conn = http.client.HTTPConnection(host, port, timeout=max(0.2, float(timeout_s)))
    try:
        conn.request("GET", "/_hub/admin/status", headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Connection": "close",
        })
        resp = conn.getresponse()
        body = resp.read()
        if resp.status != 200:
            return None
        payload = json.loads(body.decode("utf-8"))
        if not isinstance(payload, dict) or not payload.get("ok"):
            return None
        if expected_pid is not None and payload.get("pid") not in (None, expected_pid):
            return None
        return payload
    except (OSError, http.client.HTTPException, ValueError, UnicodeDecodeError):
        return None
    finally:
        conn.close()


def _default_daemon_command(port: int | None = None) -> list[str]:
    if getattr(sys, "frozen", False):
        cmd = [sys.executable, "--hub-daemon"]
    else:
        cmd = [sys.executable, "-m", "gemini_computer_use", "--hub-daemon"]
    if port is not None:
        cmd.extend(["--hub-port", str(int(port))])
    return cmd


def ensure_hub_daemon(
    *,
    runtime_path: Path | None = None,
    timeout_s: float = 15.0,
    port: int | None = None,
    daemon_cmd: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Return a live hub daemon runtime descriptor, starting one if absent."""
    resolved_runtime = (runtime_path or default_hub_runtime_path()).resolve()
    current = read_hub_runtime(resolved_runtime)
    if probe_hub_daemon(current) is not None:
        assert current is not None
        return current

    with LocalHubMutex(resolved_runtime, timeout_s=max(timeout_s, 15.0)):
        current = read_hub_runtime(resolved_runtime)
        if probe_hub_daemon(current) is not None:
            assert current is not None
            return current

        cmd = list(daemon_cmd) if daemon_cmd is not None else _default_daemon_command(port=port)
        env = os.environ.copy()
        env["GEMINI_MCP_HUB_RUNTIME_PATH"] = str(resolved_runtime)
        env.setdefault("PYTHONUTF8", "1")
        creationflags = 0
        if os.name == "nt":
            creationflags = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            )
        proc = subprocess.Popen(
            cmd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=creationflags,
        )
        deadline = time.monotonic() + max(2.0, float(timeout_s))
        while time.monotonic() < deadline:
            current = read_hub_runtime(resolved_runtime)
            if current is not None and probe_hub_daemon(current, timeout_s=1.5) is not None:
                return current
            exit_code = proc.poll()
            if exit_code is not None:
                # A concurrent external launcher (e.g. GUI app) might have won right before exit.
                current = read_hub_runtime(resolved_runtime)
                if current is not None and probe_hub_daemon(current, timeout_s=1.5) is not None:
                    return current
                raise RuntimeError(f"Hub daemon exited prematurely with code {exit_code}.")
            time.sleep(0.05)
        raise TimeoutError(f"Timed out waiting for local hub daemon ({resolved_runtime}).")
