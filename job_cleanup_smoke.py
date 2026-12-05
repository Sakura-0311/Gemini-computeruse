"""Verify the launcher and operation Job Objects with disposable local processes."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
import threading
import subprocess
import sys
import time


def start(mode, **kwargs):
    return subprocess.Popen(
        [sys._base_executable, str(Path(__file__).resolve()), mode],
        creationflags=subprocess.CREATE_NO_WINDOW, **kwargs,
    )


def child(mode):
    if mode == "owner":
        launcher = runpy.run_path(str(Path(__file__).with_name("start-public.py")), run_name="fixture_launcher")
        launcher["attach_cleanup_job"](ctypes.WinDLL("kernel32", use_last_error=True))
        start("child", stdin=subprocess.DEVNULL)
        sys.stdin.read(1)
    else:
        print(os.getpid(), flush=True)
        if mode == "guarded-child":
            if sys.stdin.read(1) != "x":
                return
            start("grandchild", stdin=subprocess.DEVNULL)
        if mode == "child":
            start("grandchild", stdin=subprocess.DEVNULL)
        time.sleep(45)


def verify():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handles = []
    with start("owner", stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as owner, ThreadPoolExecutor(1) as reader:
        try:
            pids = reader.submit(lambda: [int(owner.stdout.readline()), int(owner.stdout.readline())]).result(8)
            assert len(set(pids)) == 2
            for pid in pids:
                handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
                assert handle, ctypes.get_last_error()
                handles.append(handle)
                assert kernel.WaitForSingleObject(handle, 0) == 258  # WAIT_TIMEOUT
            owner.stdin.write("x")
            owner.stdin.flush()
            owner.wait(timeout=5)
            assert all(kernel.WaitForSingleObject(handle, 5000) == 0 for handle in handles)
        finally:
            if owner.poll() is None:
                owner.stdin.close()
                try:
                    owner.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    owner.kill()
                    owner.wait(timeout=5)
            for handle in handles:
                kernel.CloseHandle(handle)
    print("Job Object released both the synthetic child and grandchild.")


async def verify_worker_stop(*, send_f11: bool = False):
    from gemini_computer_use.approval import StopHotkey, _HOTKEY_ID, _WM_HOTKEY
    from gemini_computer_use.core import Controls, ExecutionError
    from gemini_computer_use.input_devices import KEY_UP, key_event, send_input
    from gemini_computer_use.state import LocalState
    from gemini_computer_use.windows import _kernel, _user, _winapi
    from gemini_computer_use.worker_job import guard_worker

    create_desktop = _winapi(_user, "CreateDesktopW", wintypes.HANDLE, wintypes.LPCWSTR, wintypes.LPCWSTR,
                             ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p)
    bind_desktop = _winapi(_user, "SetThreadDesktop", wintypes.BOOL, wintypes.HANDLE)
    close_desktop = _winapi(_user, "CloseDesktop", wintypes.BOOL, wintypes.HANDLE)
    open_child = _winapi(_kernel, "OpenProcess", wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    wait_child = _winapi(_kernel, "WaitForSingleObject", wintypes.DWORD, wintypes.HANDLE, wintypes.DWORD)
    close_child = _winapi(_kernel, "CloseHandle", wintypes.BOOL, wintypes.HANDLE)
    post = _winapi(_user, "PostThreadMessageW", wintypes.BOOL,
                   wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    desktop = None
    if not send_f11:
        desktop = create_desktop(f"GeminiP2HotkeyFixture-{os.getpid()}", None, None, 0, 0x1FF, None)
        if not desktop:
            raise ctypes.WinError(ctypes.get_last_error())

    class PrivateDesktopHotkey(StopHotkey):
        def _run(self):
            if not bind_desktop(desktop):
                self._started.set()
                return
            super()._run()

    try:
        with TemporaryDirectory() as temporary:
            controls = Controls(LocalState(Path(temporary)))
            completed = threading.Event()
            hotkey_type = StopHotkey if send_f11 else PrivateDesktopHotkey
            hotkey = hotkey_type(lambda: (controls.stop(), completed.set()))
            handles = []
            child_available = asyncio.get_running_loop().create_future()
            loop = asyncio.get_running_loop()
            starting_calls = []

            def active_operation():
                starting_calls.append(True)
                with start("guarded-child", stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as process:
                    try:
                        guard_worker(process)
                        assert int(process.stdout.readline()) == process.pid
                        process.stdin.write("x")
                        process.stdin.flush()
                        grandchild = int(process.stdout.readline())
                        assert grandchild != process.pid
                        loop.call_soon_threadsafe(child_available.set_result, (process.pid, grandchild))
                        process.wait(timeout=20)
                    finally:
                        if process.poll() is None:
                            process.kill()

            pending = None
            try:
                if send_f11 and not controls.observer.is_interactive():
                    raise RuntimeError("An unlocked Windows input desktop is required for the exact hotkey probe.")
                registered = hotkey.start()
                if not registered and send_f11:
                    raise RuntimeError("The fixture could not register Ctrl+Alt+F11. No input was sent.")
                if not registered:
                    hotkey.close()
                    hotkey._virtual_key = 0x87  # VK_F24 has the same native dispatch and leaves the live binding alone.
                    registered = hotkey.start()
                pending = asyncio.create_task(controls.run("p2_fixture_foreground", "L2", active_operation))
                pids = await asyncio.wait_for(asyncio.shield(child_available), 8)
                for pid in pids:
                    handle = open_child(0x00100000, False, pid)
                    assert handle, ctypes.get_last_error()
                    handles.append(handle)
                    assert wait_child(handle, 0) == 258
                begun = time.perf_counter()
                if send_f11:
                    if not hotkey._registered or not hotkey._thread.is_alive() or not controls.observer.is_interactive():
                        raise RuntimeError("The fixture lost its exact shortcut registration or input desktop.")
                    chord = (0xA2, 0xA4, 0x7A)  # left Ctrl, left Alt, F11
                    send_input([key_event(key, 0, 0) for key in chord]
                               + [key_event(key, 0, KEY_UP) for key in reversed(chord)])
                    assert completed.wait(2)
                elif registered:
                    # Address the fixture's thread only. No input goes to the user's desktop.
                    assert post(hotkey._thread.native_id, _WM_HOTKEY, _HOTKEY_ID, (hotkey._virtual_key << 16) | 3)
                    assert completed.wait(2)
                else:
                    controls.stop()
                assert all(wait_child(handle, 2000) == 0 for handle in handles)
                assert controls.activity() == "emergency"
                elapsed_ms = (time.perf_counter() - begun) * 1000
                try:
                    await asyncio.wait_for(asyncio.shield(pending), 3)
                except ExecutionError as error:
                    assert "action_outcome_unknown" in str(error)
                else:
                    raise AssertionError("The interrupted operation reported success.")
                try:
                    await controls.run("p2_fixture_new_input", "L2", active_operation)
                except ExecutionError as error:
                    assert "emergency_stop" in str(error)
                else:
                    raise AssertionError("Emergency stop accepted a new foreground operation.")
                assert len(starting_calls) == 1
                key = "F11" if hotkey._virtual_key == 0x7A else "F24"
                mode = f"private Ctrl+Alt+{key} WM_HOTKEY" if registered else "direct emergency stop"
                if send_f11:
                    mode = "Ctrl+Alt+F11 through Windows keyboard input"
                print(f"{mode} stopped foreground control and its Worker Job tree in {elapsed_ms:.3f} ms.")
            finally:
                hotkey.close()
                try:
                    controls.stop()
                    if pending is not None:
                        with suppress(ExecutionError, asyncio.CancelledError):
                            await pending
                finally:
                    controls.shutdown()
                    for handle in handles:
                        close_child(handle)
    finally:
        if desktop:
            close_desktop(desktop)


if __name__ == "__main__":
    if "--worker-stop" in sys.argv:
        asyncio.run(verify_worker_stop(send_f11="--send-f11" in sys.argv))
    elif len(sys.argv) == 2:
        child(sys.argv[1])
    else:
        verify()
