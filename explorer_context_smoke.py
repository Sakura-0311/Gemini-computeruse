"""Run the Shell reader against a fresh local Explorer fixture window."""

import ctypes as ct
from ctypes import wintypes as wt
from copy import deepcopy
import json
from pathlib import Path
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

from gemini_computer_use.explorer_context import read_explorer
from gemini_computer_use.desktop_auth import window_identity
from gemini_computer_use.local_tools import WorkspaceFiles
from gemini_computer_use.policy_loader import load_policy
from gemini_computer_use.windows import WindowsObserver


def wait_window(observer, before, folder):
    deadline = monotonic() + 10
    while monotonic() < deadline:
        candidates = [window for window in observer.list_windows()
                      if window["hwnd"] not in before and window["process"] == "explorer.exe"
                      and folder.name in window["title"]]
        if len(candidates) == 1:
            return candidates[0]
        sleep(0.1)
    raise AssertionError("Explorer did not open a separate identifiable fixture window.")


def wait_focus(observer, window, seconds=28):
    deadline = monotonic() + seconds
    while monotonic() < deadline and (observer.foreground_window() or {}).get("hwnd") != window["hwnd"]:
        sleep(0.1)
    assert (observer.foreground_window() or {}).get("hwnd") == window["hwnd"], "Explorer fixture was not focused."


def main():
    observer = WindowsObserver()
    before = {window["hwnd"] for window in observer.list_windows()}
    user = ct.WinDLL("user32", use_last_error=True)
    user.PostMessageW.argtypes = (wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
    with TemporaryDirectory() as temp:
        folder = Path(temp) / f"GeminiExplorerFixture-{uuid.uuid4().hex[:8]}"
        folder.mkdir()
        shell = Path.home().anchor + "Windows\\explorer.exe"
        subprocess.Popen([shell, f"/n,{folder}"])
        opened = []
        try:
            found = wait_window(observer, before, folder)
            opened.append(found)
            if "--wait-for-focus" in sys.argv:
                print(f"Explorer fixture ready: {folder.name}", flush=True)
                wait_focus(observer, found)
            assert (observer.foreground_window() or {}).get("hwnd") == found["hwnd"] or observer.focus_window(
                found["hwnd"], expected=found
            ), "Cannot focus the native Explorer fixture."
            directory = Path(temp).resolve()
            policy = deepcopy(load_policy())
            policy["filesystem_scope"].update(workspace_root=str(directory), mounted_read_only_roots=[str(folder)],
                                              mounted_read_write_roots=[], hard_deny_paths=[str(directory / "private")])
            desktop = Mock()
            desktop.current.return_value = found
            desktop._grant.return_value = SimpleNamespace(desktop_session="fixture")
            scoped = WorkspaceFiles(directory / "state" / "workspace", desktop, mounts={"fixture": str(folder)})
            times = []
            with patch("gemini_computer_use.local_tools.load_policy", return_value=policy), \
                    patch("gemini_computer_use.policy_loader.load_policy", return_value=policy):
                for _ in range(5):
                    start = monotonic()
                    result = scoped.explorer_context("fixture-lease", "fixture")
                    times.append((monotonic() - start) * 1000)
                    assert result == {"status": "ok", "mount": "fixture", "relative_path": ".",
                                      "selected_names": [], "truncated": False}, result["status"]
            size = len(json.dumps(result, separators=(",", ":")).encode())
            print(f"Native Explorer fixture: P50 {median(times):.2f} ms, max {max(times):.2f} ms, {size} bytes.")
            if "--wait-for-tab" in sys.argv:
                print("Explorer tab fixture ready", flush=True)
                deadline = monotonic() + 28
                while monotonic() < deadline:
                    if read_explorer(found)["status"] == "ambiguous_tab":
                        print("Native Explorer multiple tabs: path withheld.", flush=True)
                        break
                    sleep(0.2)
                else:
                    raise AssertionError("A separate Explorer tab was not observed.")
            if "--wait-for-peer" in sys.argv:
                peer_folder = directory / f"GeminiExplorerPeer-{uuid.uuid4().hex[:8]}"
                peer_folder.mkdir()
                subprocess.Popen([shell, f"/n,{peer_folder}"])
                peer = wait_window(observer, before | {found["hwnd"]}, peer_folder)
                opened.append(peer)
                print(f"Explorer peer fixture ready: {peer_folder.name}", flush=True)
                wait_focus(observer, peer)
                assert read_explorer(found)["status"] == "window_changed"
                assert read_explorer(peer)["status"] == "ok"
                print(f"Native Explorer peer: inactive window withheld; "
                      f"same process={peer['pid'] == found['pid']}.", flush=True)
        finally:
            for window in reversed(opened):
                current = observer.window_info(window["hwnd"])
                if current and window_identity(current) == window_identity(window):
                    user.PostMessageW(window["hwnd"], 0x0010, 0, 0)


if __name__ == "__main__":
    main()
