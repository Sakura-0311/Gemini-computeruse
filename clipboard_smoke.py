"""Exercise clipboard approval and optionally use a private Windows window station."""

import ctypes as ct
from ctypes import wintypes as wt
import sys
from unittest.mock import Mock, patch

from gemini_computer_use import clipboard
from gemini_computer_use.desktop import ActionRejected


def rejected(operation):
    try:
        operation()
    except ActionRejected:
        return
    raise AssertionError("A clipboard access without its required guard was accepted.")


def verify_private_win32(message="Synthetic 安全 fixture"):
    from gemini_computer_use.windows import _kernel, _object_name, _user, _winapi

    current_station = _winapi(_user, "GetProcessWindowStation", wt.HANDLE)
    set_station = _winapi(_user, "SetProcessWindowStation", wt.BOOL, wt.HANDLE)
    close_station = _winapi(_user, "CloseWindowStation", wt.BOOL, wt.HANDLE)
    create_station = _winapi(_user, "CreateWindowStationW", wt.HANDLE, wt.LPCWSTR, wt.DWORD, wt.DWORD, ct.c_void_p)
    create_desktop = _winapi(_user, "CreateDesktopW", wt.HANDLE, wt.LPCWSTR, wt.LPCWSTR, ct.c_void_p,
                             wt.DWORD, wt.DWORD, ct.c_void_p)
    current_desktop = _winapi(_user, "GetThreadDesktop", wt.HANDLE, wt.DWORD)
    thread_id = _winapi(_kernel, "GetCurrentThreadId", wt.DWORD)
    set_desktop = _winapi(_user, "SetThreadDesktop", wt.BOOL, wt.HANDLE)
    close_desktop = _winapi(_user, "CloseDesktop", wt.BOOL, wt.HANDLE)
    original_station, original_desktop = current_station(), current_desktop(thread_id())
    # Windows permits a caller without elevation to use a system-generated station name.
    station = create_station(None, 0, 0x11F, None)
    if not station:
        raise ct.WinError(ct.get_last_error())
    assert station != original_station
    desktop = None
    try:
        name = _object_name(station)
        assert name and name.casefold() not in {"winsta0", _object_name(original_station).casefold()}
        assert set_station(station) and current_station() == station
        desktop = create_desktop("ClipboardFixture", None, None, 0, 0x1FF, None)
        assert desktop and set_desktop(desktop) and current_desktop(thread_id()) == desktop
        assert _object_name(current_station()).casefold() == name.casefold()
        with patch.object(clipboard, "_foreground", return_value=23):
            approval = Mock()
            approval.current.return_value = {"hwnd": 23, "process": "notepad.exe"}
            approval.observer.focused_element.return_value = {"password": False}
            assert clipboard.clipboard_text(approval, True, "private-fixture", message)["written"]
            assert clipboard.clipboard_text(approval, True, "private-fixture") == {"text": message, "redacted": False}
            seeded = message + "\npassword=synthetic"
            clipboard._write(23, clipboard._sequence(), (seeded + "\0").encode("utf-16-le"))
            assert clipboard.clipboard_text(approval, True, "private-fixture") == {
                "text": message + "\n[redacted]", "redacted": True,
            }
            assert approval.approve.call_count == 3
            with clipboard.private_paste_clipboard(23, message) as sequence:
                assert clipboard._read(23, sequence) == message
                assert all(clipboard._available(clipboard._register(name)) for name in (
                    "ExcludeClipboardContentFromMonitorProcessing", "CanIncludeInClipboardHistory",
                    "CanUploadToCloudClipboard",
                ))
            assert clipboard._read(23, clipboard._sequence()) == seeded
    finally:
        if desktop:
            set_desktop(original_desktop)
            close_desktop(desktop)
        set_station(original_station)
        close_station(station)


if __name__ == "__main__":
    if "--private-roundtrip" in sys.argv:
        verify_private_win32(sys.stdin.readline().rstrip("\r\n"))
        print("Private clipboard round-trip passed.")
        sys.exit(0)
    desktop = Mock()
    desktop.current.return_value = {"hwnd": 23, "process": "notepad.exe"}
    desktop.observer.focused_element.return_value = {"password": False}
    with patch.multiple(clipboard, _read=Mock(), _write=Mock(), _sequence=Mock(return_value=113)):
        clipboard._read.return_value = "Hello fixture\nBearer <FIXTURE_TOKEN>\npassword=\"two words\""
        rejected(lambda: clipboard.clipboard_text(desktop, False, "fixture-lease"))
        rejected(lambda: clipboard.clipboard_text(desktop, True, "fixture-lease", "secret=fixture"))
        desktop.observer.focused_element.return_value = {"password": True}
        rejected(lambda: clipboard.clipboard_text(desktop, True, "fixture-lease"))
        desktop.observer.focused_element.return_value = {"password": False}
        desktop.approve.assert_not_called()
        desktop.approve.side_effect = ActionRejected("denied")
        rejected(lambda: clipboard.clipboard_text(desktop, True, "fixture-lease"))
        clipboard._read.assert_not_called()
        desktop.approve.side_effect = None
        result = clipboard.clipboard_text(desktop, True, "fixture-lease")
        assert result == {"text": "Hello fixture\n[redacted]\n[redacted]", "redacted": True}
        assert desktop.approve.call_args.kwargs == {"risk": "L3"}
        clipboard._read.assert_called_once_with(23, 113)
        desktop._same_target.side_effect = ActionRejected("revoked")
        rejected(lambda: clipboard.clipboard_text(desktop, True, "fixture-lease", "temporary draft"))
        clipboard._write.assert_not_called()
        desktop._same_target.side_effect = None
        assert clipboard.clipboard_text(desktop, True, "fixture-lease", "temporary draft") == {"written": True}
        clipboard._write.assert_called_once_with(23, 113, "temporary draft\0".encode("utf-16-le"))
        assert desktop.approve.call_args.kwargs == {"risk": "L3"}

    with patch.multiple(clipboard, _open=Mock(return_value=True), _close=Mock(),
                        _foreground=Mock(return_value=23), _sequence=Mock(return_value=114)):
        def changed():
            with clipboard._opened(23, 113):
                raise AssertionError("The clipboard sequence changed after approval.")
        rejected(changed)
        clipboard._close.assert_called_once_with()
    if "--native-private" in sys.argv:
        verify_private_win32()
    print("Clipboard opt-in, approval, redaction, revocation and sequence guards passed.")
