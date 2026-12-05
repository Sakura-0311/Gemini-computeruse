"""Windows transport for the optional Chromium companion (requires pywin32)."""

import ctypes
import os
from pathlib import PureWindowsPath
import secrets
import struct
import threading
import time

import pywintypes
import win32api
import win32con
import win32file
import win32pipe
import win32security

from .tab_bridge import MAX_FRAME, decode, encode
from .tab_leases import TabError
from .windows import _read_process, companion_process_identity


class _ProcessBasicInformation(ctypes.Structure):
    _fields_ = [(name, ctypes.c_void_p) for name in
                ("status", "peb", "affinity", "priority", "pid", "parent")]


_query_process = ctypes.WinDLL("ntdll").NtQueryInformationProcess
_query_process.argtypes = (ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p)
_query_process.restype = ctypes.c_long


def _parent(process):
    basic = _ProcessBasicInformation()
    status = _query_process(int(process), 0, ctypes.byref(basic), ctypes.sizeof(basic), None)
    return basic.parent if status == 0 else None


def identity(process):
    token = win32security.OpenProcessToken(process, win32con.TOKEN_QUERY)
    try:
        user = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
        session = win32security.GetTokenInformation(token, win32security.TokenSessionId)
        groups = win32security.GetTokenInformation(token, win32security.TokenGroups)
    finally:
        token.Close()
    logons = [sid for sid, flags in groups if flags & 0xC0000000 == 0xC0000000]
    if session <= 0 or len(logons) != 1:
        raise PermissionError("The tab bridge requires an interactive logon session.")
    return win32security.ConvertSidToStringSid(user), session, win32security.ConvertSidToStringSid(logons[0])


def security_attributes(user, logon):
    # Two allow ACEs are a union. The peer-token check independently requires BOTH
    # SIDs and the same session. Clients receive data rights, not instance creation.
    descriptor = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        f"D:P(A;;0x12018b;;;{user})(A;;0x12018b;;;{logon})", 1,
    )
    attrs = pywintypes.SECURITY_ATTRIBUTES()
    attrs.SECURITY_DESCRIPTOR = descriptor
    return attrs


class PipeServer:
    def __init__(self, bridge):
        self.bridge = bridge
        self.stop = threading.Event()
        self.self_identity = identity(win32api.GetCurrentProcess())

    def __enter__(self):
        user, _, logon = self.self_identity
        self.pipe = win32pipe.CreateNamedPipe(
            self.bridge.name, win32pipe.PIPE_ACCESS_DUPLEX | 0x00080000,
            win32pipe.PIPE_TYPE_BYTE | win32pipe.PIPE_NOWAIT | win32pipe.PIPE_REJECT_REMOTE_CLIENTS,
            1, MAX_FRAME + 4, MAX_FRAME + 4, 0, security_attributes(user, logon),
        )
        self.thread = threading.Thread(target=self._accept, name="private-tab-pipe", daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.thread.join(3)
        self.pipe.Close()
        if self.thread.is_alive():
            raise RuntimeError("Private tab pipe did not stop.")

    def _peer(self):
        pid = win32pipe.GetNamedPipeClientProcessId(self.pipe)
        process = win32api.OpenProcess(0x1000, False, pid)
        try:
            if identity(process) != self.self_identity:
                raise PermissionError("Unexpected pipe peer.")
            return self._browser_parent(pid, process)
        finally:
            process.Close()

    def _browser_parent(self, pid, process):
        """Resolve the browser which launched the Host, including cmd.exe launchers."""
        image, started = _read_process(pid, full_path=True)
        if PureWindowsPath(image).name.casefold() != "tabfixturehost.exe" or not started:
            return None
        parent = _parent(process)
        system = PureWindowsPath(os.environ["SystemRoot"])
        intermediaries = {system / "System32" / "cmd.exe", system / "SysWOW64" / "cmd.exe"}
        for _ in range(3):
            if not parent:
                return None
            image, parent_started = _read_process(parent, full_path=True)
            if not 0 < parent_started <= started:
                return None
            candidate = companion_process_identity(parent)
            if candidate is not None:
                return candidate if candidate.started == parent_started else None
            if PureWindowsPath(image) not in intermediaries:
                return None
            handle = win32api.OpenProcess(0x1000, False, parent)
            try:
                if identity(handle) != self.self_identity:
                    return None
                parent, started = _parent(handle), parent_started
            finally:
                handle.Close()
        return None

    def _accept(self):
        while not self.stop.is_set():
            try:
                status = win32pipe.ConnectNamedPipe(self.pipe, None)
                if status not in (None, 0, 535):
                    if status in (232, 536):
                        self.stop.wait(.02)
                        continue
                    return
            except pywintypes.error as error:
                if error.winerror == 535:  # ERROR_PIPE_CONNECTED
                    pass
                elif error.winerror == 536:  # ERROR_PIPE_LISTENING
                    self.stop.wait(.02)
                    continue
                elif error.winerror == 232:  # Previous peer is closing.
                    self._disconnect()
                    continue
                else:
                    return
            connection = secrets.token_hex(16)
            try:
                browser = self._peer()
                self._serve(connection, browser)
            except (OSError, TabError, pywintypes.error):
                pass
            finally:
                self.bridge.leases.disconnect(connection)
                self.bridge.extension_closed()
                self._disconnect()

    def _disconnect(self):
        try:
            win32pipe.DisconnectNamedPipe(self.pipe)
        except pywintypes.error:
            pass

    def _read(self, size):
        data = bytearray()
        end = time.monotonic() + 3
        while len(data) < size:
            if self.stop.is_set() or time.monotonic() >= end:
                raise OSError("Pipe read ended.")
            _, available, _ = win32pipe.PeekNamedPipe(self.pipe, 0)
            if not available:
                self.stop.wait(.01)
                continue
            _, part = win32file.ReadFile(self.pipe, min(size - len(data), available))
            data.extend(part)
        return bytes(data)

    def _message(self):
        size, = struct.unpack("<I", self._read(4))
        if not 0 < size <= MAX_FRAME:
            raise TabError("tab_protocol_error")
        return decode(self._read(size))

    def _write(self, value):
        data = encode(value)
        _, count = win32file.WriteFile(self.pipe, data)
        if count != len(data):
            raise OSError("Incomplete pipe write.")

    def _serve(self, connection, browser):
        hello = self._message()
        if (hello["type"] != "hello" or not secrets.compare_digest(
                hello["secret"].encode(), self.bridge.secret.encode())):
            return
        self._write({"ok": True, "epoch": self.bridge.epoch})
        while not self.stop.is_set():
            message = self._message()
            try:
                result = self.bridge.message(connection, message, browser=browser)
            except TabError as error:
                self._write({"ok": False, "code": error.code})
            else:
                self._write({"ok": True, **result})
