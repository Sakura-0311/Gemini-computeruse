"""Explicit, foreground-bound clipboard operations for bounded Unicode text."""

from collections import Counter
from contextlib import contextmanager
import ctypes as ct
from ctypes import wintypes as wt
from math import log2
import re

from .desktop import ActionRejected, Desktop
from .windows import _kernel, _user, _winapi


_MAX_BYTES = 8192
_UNICODE_TEXT = 13
_PROTECTED = ("1password", "keepass", "bitwarden", "lastpass", "credentialuibroker", "consent", "dashlane")
_SECRET = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"
    r"|\bBearer[ \t]+[^\s,;]+"
    r"|\b(?:password|passwd|token|secret|api[_-]?key|credential|authorization|cookie)"
    r"[ \t]*[:=][ \t]*(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s,;]+)", re.IGNORECASE,
)
_TOKEN = re.compile(r"[A-Za-z0-9_+/=.\-]{20,}")

_sequence = _winapi(_user, "GetClipboardSequenceNumber", wt.DWORD)
_foreground = _winapi(_user, "GetForegroundWindow", wt.HWND)
_open = _winapi(_user, "OpenClipboard", wt.BOOL, wt.HWND)
_close = _winapi(_user, "CloseClipboard", wt.BOOL)
_available = _winapi(_user, "IsClipboardFormatAvailable", wt.BOOL, wt.UINT)
_get = _winapi(_user, "GetClipboardData", wt.HANDLE, wt.UINT)
_empty = _winapi(_user, "EmptyClipboard", wt.BOOL)
_set = _winapi(_user, "SetClipboardData", wt.HANDLE, wt.UINT, wt.HANDLE)
_owner = _winapi(_user, "GetClipboardOwner", wt.HWND)
_formats = _winapi(_user, "EnumClipboardFormats", wt.UINT, wt.UINT)
_register = _winapi(_user, "RegisterClipboardFormatW", wt.UINT, wt.LPCWSTR)
_create = _winapi(_user, "CreateWindowExW", wt.HWND, wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
                  wt.INT, wt.INT, wt.INT, wt.INT, wt.HWND, wt.HMENU, wt.HINSTANCE, ct.c_void_p)
_destroy = _winapi(_user, "DestroyWindow", wt.BOOL, wt.HWND)
_alloc = _winapi(_kernel, "GlobalAlloc", wt.HANDLE, wt.UINT, ct.c_size_t)
_size = _winapi(_kernel, "GlobalSize", ct.c_size_t, wt.HANDLE)
_lock = _winapi(_kernel, "GlobalLock", ct.c_void_p, wt.HANDLE)
_unlock = _winapi(_kernel, "GlobalUnlock", wt.BOOL, wt.HANDLE)
_free = _winapi(_kernel, "GlobalFree", wt.HANDLE, wt.HANDLE)


def _redact(text: str) -> dict:
    def token(match):
        value = match[0]
        entropy = -sum((count / len(value)) * log2(count / len(value)) for count in Counter(value).values())
        return "[redacted]" if entropy >= 3.6 else value

    safe = _TOKEN.sub(token, _SECRET.sub("[redacted]", text))
    return {"text": safe, "redacted": safe != text}


def _target(desktop: Desktop, lease: str) -> dict:
    window = desktop.current(lease)
    focus = desktop.observer.focused_element(window["hwnd"])
    if not focus or focus.get("password") or any(word in window["process"].casefold() for word in _PROTECTED):
        raise ActionRejected("Clipboard access is blocked in a protected application or field.")
    return window


@contextmanager
def _opened(hwnd: int, sequence: int, owner=None):
    if not _open(owner):
        raise ActionRejected("The Windows clipboard is busy.")
    try:
        if _foreground() != hwnd or _sequence() != sequence:
            raise ActionRejected("The foreground or clipboard changed. Request approval again.")
        yield
    finally:
        _close()


def _read(hwnd: int, sequence: int) -> str:
    with _opened(hwnd, sequence):
        if not _available(_UNICODE_TEXT):
            raise ActionRejected("The clipboard does not contain Unicode text.")
        block = _get(_UNICODE_TEXT)
        size = _size(block) if block else 0
        if not 2 <= size <= _MAX_BYTES + 2:
            raise ActionRejected("Clipboard text exceeds the allowed size or is unavailable.")
        address = _lock(block)
        if not address:
            raise ActionRejected("Clipboard text is unavailable.")
        try:
            text = ct.string_at(address, size - size % 2).decode("utf-16-le", errors="replace")
        finally:
            _unlock(block)
        value, terminator, _ = text.partition("\x00")
        if not terminator:
            raise ActionRejected("Windows clipboard text is not terminated correctly.")
        return value


def _write(hwnd: int, sequence: int, data: bytes) -> None:
    owner = _create(0, "STATIC", "", 0, 0, 0, 0, 0, wt.HWND(-3), None, None, None)
    block = None
    try:
        if not owner:
            raise ActionRejected("Could not acquire a local clipboard owner.")
        block = _alloc(2, len(data))  # GMEM_MOVEABLE
        address = _lock(block) if block else None
        if not address:
            raise ActionRejected("Could not prepare clipboard text.")
        try:
            ct.memmove(address, data, len(data))
        finally:
            _unlock(block)
        with _opened(hwnd, sequence, owner):
            if not _empty():
                raise ActionRejected("Windows could not clear the existing clipboard.")
            if not _set(_UNICODE_TEXT, block):
                raise ActionRejected("Clipboard contents may have changed. Inspect locally before retrying.",
                                     code="clipboard_outcome_unknown", outcome_unknown=True)
            block = None  # Windows owns successful SetClipboardData memory.
    finally:
        if block:
            _free(block)
        if owner:
            _destroy(owner)


def clipboard_text(desktop: Desktop, enabled: bool, lease: str, text: str | None = None, *, verify_target=None) -> dict:
    desktop.require_scope("clipboard_read" if text is None else "clipboard_write")
    if not enabled:
        raise ActionRejected("Clipboard tools are disabled in the local V2 settings.")
    try:
        data = None if text is None else text.encode("utf-16-le")
    except UnicodeEncodeError:
        raise ActionRejected("Clipboard text must be valid Unicode.") from None
    if data is not None and (not text or "\x00" in text or len(data) > _MAX_BYTES or _redact(text)["redacted"]):
        raise ActionRejected("Supply bounded clipboard text without credentials or NUL characters.")
    window = _target(desktop, lease)
    sequence = _sequence()
    action = "一次性批准读取并脱敏剪贴板" if data is None else "一次性批准替换系统剪贴板"
    details = "仅将脱敏后的 Unicode 文本返回请求客户端" if data is None else f"{len(text)} 个字符，替换现有剪贴板内容"
    desktop.approve(action, window["process"], details, risk="L3")
    desktop._same_target(lease, window)
    _target(desktop, lease)
    if verify_target is not None:
        verify_target()
    if data is None:
        safe = _redact(_read(window["hwnd"], sequence))
        desktop._same_target(lease, window)
        return safe
    _write(window["hwnd"], sequence, data + b"\x00\x00")
    return {"written": True}


def confirm_paste_contents(hwnd: int, text: str) -> int:
    """Verify the exact approved text immediately before emitting the paste chord."""
    sequence = _sequence()
    if _read(hwnd, sequence) != text or _sequence() != sequence:
        raise ActionRejected("The approved clipboard text changed. Inspect the field and clipboard.")
    return sequence


def verify_paste_sequence(sequence: int) -> None:
    if _sequence() != sequence:
        raise ActionRejected("The clipboard changed while the paste was pending.")


def _snapshot(private_formats: tuple[int, ...]) -> dict[int, bytes]:
    saved = {}
    format_id = 0
    while True:
        ct.set_last_error(0)
        format_id = _formats(format_id)
        if not format_id:
            if ct.get_last_error():
                raise ActionRejected("The clipboard formats could not be inspected.")
            return saved
        if format_id not in (1, 7, _UNICODE_TEXT, 16, *private_formats):
            raise ActionRejected("The clipboard has a format that cannot be safely restored.")
        handle = _get(format_id)
        size = _size(handle) if handle else 0
        address = _lock(handle) if 0 < size <= 1_048_576 else None
        if not address:
            raise ActionRejected("The clipboard data cannot be safely restored.")
        try:
            saved[format_id] = ct.string_at(address, size)
        finally:
            _unlock(handle)


def _prepare_formats(formats: dict[int, bytes], blocks: dict[int, int]) -> None:
    for format_id, data in formats.items():
        block = _alloc(2, len(data))
        if not block:
            raise ActionRejected("Windows could not allocate clipboard memory.")
        blocks[format_id] = block
        address = _lock(block)
        if not address:
            raise ActionRejected("Windows could not access clipboard memory.")
        try:
            ct.memmove(address, data, len(data))
        finally:
            _unlock(block)


def _publish(blocks: dict[int, int]) -> None:
    for format_id, block in tuple(blocks.items()):
        if not _set(format_id, block):
            raise ActionRejected("A clipboard format could not be restored or published.",
                                 code="clipboard_outcome_unknown", outcome_unknown=True)
        del blocks[format_id]


@contextmanager
def private_paste_clipboard(hwnd: int, text: str):
    """Temporarily own the clipboard, restoring it only while ownership is ours."""
    if not text or "\0" in text or _redact(text)["redacted"]:
        raise ActionRejected("Supply clipboard text without credentials or NUL characters.")
    try:
        data = (text + "\0").encode("utf-16-le")
    except UnicodeEncodeError as error:
        raise ActionRejected("Clipboard text must be valid Unicode.") from error
    if len(data) > _MAX_BYTES:
        raise ActionRejected("Private clipboard text exceeds the allowed size.")
    markers = tuple(_register(name) for name in (
        "ExcludeClipboardContentFromMonitorProcessing", "CanIncludeInClipboardHistory", "CanUploadToCloudClipboard",
    ))
    if not all(markers):
        raise ActionRejected("Windows could not register clipboard privacy formats.")
    owner = _create(0, "STATIC", "", 0, 0, 0, 0, 0, wt.HWND(-3), None, None, None)
    if not owner:
        raise ActionRejected("Windows could not create a private clipboard owner.")
    original, temporary = {}, {}
    changed = False
    try:
        with _opened(hwnd, _sequence(), owner):
            _prepare_formats(_snapshot(markers), original)
            _prepare_formats({**dict.fromkeys(markers, bytes(4)), _UNICODE_TEXT: data}, temporary)
            if not _empty():
                raise ActionRejected("Windows could not prepare the private clipboard.")
            changed = True
            _publish(temporary)
        yield _sequence()
    finally:
        try:
            if changed:
                if not _open(owner):
                    raise ActionRejected("The clipboard could not be restored. Inspect it locally.",
                                         code="clipboard_outcome_unknown", outcome_unknown=True)
                try:
                    if _owner() == owner:
                        if not _empty():
                            raise ActionRejected("The clipboard could not be restored. Inspect it locally.",
                                                 code="clipboard_outcome_unknown", outcome_unknown=True)
                        _publish(original)
                finally:
                    _close()
        finally:
            for block in (*original.values(), *temporary.values()):
                _free(block)
            _destroy(owner)
