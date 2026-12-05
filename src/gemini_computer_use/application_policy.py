"""Classify local GUI executables and maintain remembered application identities."""

from contextlib import contextmanager, suppress
from ctypes import (
    POINTER, Structure, WinDLL, byref, c_int64, c_uint, c_uint16, c_void_p, cast, create_string_buffer, sizeof, wstring_at,
)
from ctypes import wintypes
from functools import lru_cache
from hashlib import file_digest
import json
import msvcrt
import os
from pathlib import Path
import re
import secrets
import stat
import struct
import sys


_MAX_FILE_BYTES = 384 * 1024 * 1024
_MAX_SETTINGS_BYTES = 32 * 1024
_MAX_APPS = 24
_DRIVE = re.compile(r"[A-Za-z]:")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_REVISION = re.compile(r"[0-9a-f]{32}")
_PROTECTED_BASENAMES = {
    "1password", "applicationframehost", "authui", "bash", "bitwarden", "chatgpt",
    "cmd", "codex", "conhost", "consent", "control", "credentialuibroker", "dashlane",
    "fish", "gemini", "geminimcp", "gitbash", "gpg", "keepass", "keepassxc", "lastpass",
    "lockapp", "logonui", "mintty", "mmc", "msedgewebview2", "mshta", "nordpass",
    "nushell", "powershell", "powershellise", "pwsh", "putty", "regedit", "runas",
    "securityhealthsystray", "securecrt", "sh", "ssh", "systemsettings", "taskmgr",
    "wezterm", "windowsterminal", "windowsterminalpreview", "winlogon", "wscript", "wsl", "wt", "zsh",
    "cscript", "rundll32", "regsvr32", "msiexec", "dllhost", "shellexperiencehost", "startmenuexperiencehost",
}
_PROTECTED_PRODUCTS = (
    "1password", "bitwarden", "chatgpt", "codex", "consolehost", "commandprompt",
    "credential", "dashlane", "geminimcp", "keepass", "lastpass", "nordpass", "passwordmanager",
    "powershell", "securityhealth", "webview2", "windowsdefender", "windowssecurity", "windowsterminal",
)


def _compact(value: str) -> str:
    return "".join(char for char in value.casefold() if char.isalnum())


def _path_key(path: str | Path) -> str:
    return os.path.normcase(str(path))


def _local_executable(value: str, *, observed: bool = False) -> Path:
    path = Path(value)
    if (
        len(value) > 480 or not path.is_absolute() or not _DRIVE.fullmatch(path.drive)
        or path.suffix.casefold() != ".exe" or any(char in value[2:] for char in ":\r\n\x00")
        or ".." in path.parts
    ):
        raise ValueError("Select an EXE on a fixed local drive.")
    if _compact(path.stem) in _PROTECTED_BASENAMES:
        raise ValueError("This executable is protected.")
    drives = WinDLL("kernel32", use_last_error=True).GetDriveTypeW
    drives.argtypes = [wintypes.LPCWSTR]
    drives.restype = wintypes.UINT
    if drives(path.anchor) != 3:  # DRIVE_FIXED
        raise ValueError("Select an EXE on a fixed local drive.")

    # Check parents before descending into them so redirect targets are not opened.
    if any(
        ancestor.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
        for ancestor in reversed((path, *path.parents))
    ):
        raise ValueError("Redirected executable paths cannot be registered.")
    real = path.resolve(strict=True)
    if not observed and _path_key(real) != _path_key(path):
        raise ValueError("Redirected executable paths cannot be registered.")
    if _compact(real.stem) in _PROTECTED_BASENAMES:
        raise ValueError("This executable is protected.")
    return real


def _gui_subsystem(source) -> bool:
    header = source.read(64)
    if len(header) != 64 or header[:2] != b"MZ":
        return False
    offset = struct.unpack_from("<I", header, 60)[0]
    if not 64 <= offset <= 1_048_576:
        return False
    source.seek(offset)
    pe = source.read(24 + 70)
    if len(pe) != 94 or pe[:4] != b"PE\0\0":
        return False
    optional_length, flags = struct.unpack_from("<HH", pe, 20)
    magic = struct.unpack_from("<H", pe, 24)[0]
    subsystem = struct.unpack_from("<H", pe, 24 + 68)[0]
    return optional_length >= 70 and not flags & 0x2000 and magic in (0x10B, 0x20B) and subsystem == 2


def _version_identity(path: Path) -> tuple[str, str, str]:
    version = WinDLL("version", use_last_error=True)
    size_of = version.GetFileVersionInfoSizeW
    size_of.argtypes = [wintypes.LPCWSTR, POINTER(wintypes.DWORD)]
    size_of.restype = wintypes.DWORD
    read = version.GetFileVersionInfoW
    read.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, c_void_p]
    read.restype = wintypes.BOOL
    query = version.VerQueryValueW
    query.argtypes = [c_void_p, wintypes.LPCWSTR, POINTER(c_void_p), POINTER(c_uint)]
    query.restype = wintypes.BOOL
    size = size_of(str(path), None)
    if not 0 < size <= 262_144:
        raise ValueError("No identifiable Windows application version information.")
    data = create_string_buffer(size)
    if not read(str(path), 0, size, data):
        raise ValueError("Could not read Windows application version information.")

    pointer, count = c_void_p(), c_uint()
    keys = []
    if query(data, r"\VarFileInfo\Translation", byref(pointer), byref(count)) and pointer and count.value >= 4:
        words = cast(pointer, POINTER(c_uint16))
        for i in range(0, min(count.value // 2 - 1, 16), 2):
            keys.append(f"{words[i]:04x}{words[i+1]:04x}")
    keys.extend(("040904b0", "040904e4", "000004b0"))

    def read_text(field: str) -> str:
        for key in keys:
            if query(data, f"\\StringFileInfo\\{key}\\{field}", byref(pointer), byref(count)) and pointer:
                if 1 < count.value <= 512:
                    return wstring_at(pointer, count.value).strip("\0 ")
        return ""

    return tuple(read_text(field) for field in ("OriginalFilename", "ProductName", "FileDescription"))


class _BasicFileInfo(Structure):
    _fields_ = [
        ("creation_time", c_int64), ("last_access_time", c_int64), ("last_write_time", c_int64),
        ("change_time", c_int64), ("attributes", wintypes.DWORD),
    ]


_basic_file_info = WinDLL("kernel32", use_last_error=True).GetFileInformationByHandleEx
_basic_file_info.argtypes = [wintypes.HANDLE, wintypes.DWORD, POINTER(_BasicFileInfo), wintypes.DWORD]
_basic_file_info.restype = wintypes.BOOL


def _identity_stamp(info) -> tuple:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _file_stamp(source) -> tuple:
    status, basic = os.fstat(source.fileno()), _BasicFileInfo()
    # Windows path stat and fd stat disagree on st_ctime for valid files.
    # Use the same handle API for every change-time comparison and cache key.
    if not _basic_file_info(msvcrt.get_osfhandle(source.fileno()), 0, byref(basic), sizeof(basic)):
        raise OSError("Windows could not verify the executable's change time.")
    return (*_identity_stamp(status), basic.change_time)


@lru_cache(maxsize=48)
def _inspect_executable(path: Path, expected_stamp: tuple) -> tuple[bool, bool]:
    with path.open("rb") as source:
        if _file_stamp(source) != expected_stamp or not _gui_subsystem(source):
            raise ValueError("Only Windows GUI applications are supported.")
        try:
            original, product, description = _version_identity(path)
        except ValueError:
            return False, False
        if _compact(Path(original).stem) in _PROTECTED_BASENAMES or any(
            item in _compact(field) for field in (product, description) for item in _PROTECTED_PRODUCTS
        ):
            raise ValueError("This executable is protected.")
        return bool(original), bool(product or description)


@lru_cache(maxsize=48)
def _digest(path: Path, expected_stamp: tuple) -> str:
    with path.open("rb") as source:
        if _file_stamp(source) != expected_stamp:
            raise ValueError("The application changed while its identity was checked.")
        digest = file_digest(source, "sha256").hexdigest()
        if _file_stamp(source) != expected_stamp or _identity_stamp(path.stat()) != expected_stamp[:-1]:
            raise ValueError("The application changed while its identity was checked.")
        return digest


def executable_identity(path: str) -> tuple[str, str]:
    return launch_executable_identity(path)


def launch_executable_identity(path: str) -> tuple[str, str]:
    real = _local_executable(path, observed=True)
    stamp = _executable_stamp(real)
    if not any(_inspect_executable(real, stamp)):
        raise ValueError("No identifiable Windows application version information.")
    return str(real), _digest(real, stamp)


@contextmanager
def pin_launch_executable(path: Path):
    """Keep the approved file open without write or delete sharing through CreateProcess."""
    kernel = WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, c_void_p,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    final = kernel.GetFinalPathNameByHandleW
    final.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)
    final.restype = wintypes.DWORD
    handle = create(str(path), 0x80000000, 1, None, 3, 0x00200000, None)
    if handle in {None, c_void_p(-1).value}:
        raise OSError("Windows could not pin the installed executable.")
    try:
        buffer = create_string_buffer(32768 * sizeof(wintypes.WCHAR))
        wide = cast(buffer, wintypes.LPWSTR)
        count = final(handle, wide, 32768, 0)
        if not 0 < count < 32768 or _path_key(wide.value.removeprefix("\\\\?\\")) != _path_key(path):
            raise OSError("Windows opened a different executable.")
        yield
    finally:
        close(handle)


def observed_executable_identity(path: str, *, fingerprint: bool = True) -> tuple[str, str]:
    real = _local_executable(path, observed=True)
    stamp = _executable_stamp(real)
    _inspect_executable(real, stamp)
    return str(real), _digest(real, stamp) if fingerprint else ""


def _executable_stamp(real: Path) -> tuple:
    info = real.stat()
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= _MAX_FILE_BYTES:
        raise ValueError("Select a regular executable smaller than 384 MiB.")
    with real.open("rb") as source:
        stamp = _file_stamp(source)
    if stamp[:-1] != _identity_stamp(info):
        raise ValueError("The application changed while its identity was checked.")
    return stamp


def load_registered_apps(path: Path, *, strict: bool = False) -> tuple[str, dict[str, str]]:
    """Read a bounded local configuration. An invalid file grants no extra apps."""
    try:
        with path.open("rb") as source:
            raw = source.read(_MAX_SETTINGS_BYTES + 1)
        if len(raw) > _MAX_SETTINGS_BYTES:
            raise ValueError
        document = json.loads(raw.decode("utf-8-sig"))
        apps = document["apps"]
        revision = document["revision"]
        if (
            type(document["schema_version"]) is not int or document["schema_version"] != 1
            or not isinstance(revision, str) or not _REVISION.fullmatch(revision)
            or not isinstance(apps, list) or len(apps) > _MAX_APPS
        ):
            raise ValueError
        result = {}
        for app in apps:
            saved, digest = app["path"], app["sha256"]
            if not isinstance(saved, str) or len(saved) > 480 or not isinstance(digest, str) or not _SHA256.fullmatch(digest):
                raise ValueError
            key = _path_key(saved)
            if key in result:
                raise ValueError
            result[key] = digest
        return revision, result
    except FileNotFoundError:
        return "", {}
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        if strict:
            raise ValueError("The local always_allow_apps list is unavailable.") from None
        return "", {}


def registered_image(image: str, apps: dict[str, str]) -> bool:
    try:
        # QueryFullProcessImageName can return a DOS short path for a long, registered path.
        # The alias still has to pass reparse checks and match the canonical path and digest.
        path, fingerprint = observed_executable_identity(image)
        return apps.get(_path_key(path)) == fingerprint
    except (OSError, ValueError):
        return False


def eligible_window(window: dict) -> bool:
    process = Path(window.get("process", "")).stem
    if _compact(process) in _PROTECTED_BASENAMES or window.get("class_name") in {"ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS"}:
        return False
    if process.casefold() == "explorer" and window.get("class_name") not in {"CabinetWClass", "ExploreWClass"}:
        return False
    title = _compact(window.get("title", ""))
    return not any(term in title for term in (
        "windowssecurity", "credential", "authentication", "securitywarning", "useraccountcontrol",
        "身份验证", "安全警告", "权限请求", "用户帐户控制", "windows安全中心", "密码管理器",
    ))


def eligible_full_access_window(window: dict) -> bool:
    """Allow ordinary main windows, including shells, before the OS identity check."""
    process = _compact(Path(window["process"]).stem)
    if window.get("owner_hwnd") or window["class_name"] in {
        "Credential Dialog Xaml Host", "Credential Dialog", "LogonUI", "Shell_TrayWnd",
        "Shell_SecondaryTrayWnd", "Progman", "WorkerW",
    }:
        return False
    if process in {
        "consent", "credentialuibroker", "lockapp", "logonui", "securityhealthsystray", "sechealthui",
        "winlogon", "geminimcp", "1password", "bitwarden", "dashlane", "keepass", "keepassxc", "lastpass", "nordpass",
    }:
        return False
    title = _compact(window["title"])
    if title in {"geminimcp连接控制台", "geminicomputeruse本机授权", "geminicomputeruse本机凭据"}:
        return False
    return not any(term in title for term in (
        "windowssecurity", "credentialdialog", "networkcredentials", "passwordmanager",
        "useraccountcontrol", "身份验证", "网络凭据", "用户帐户控制", "windows安全中心", "密码管理器",
    ))


def remember_application(path: Path, identity: tuple[str, str], *, previous_revision: str) -> None:
    kernel = WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = (c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.ReleaseMutex.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    gate = kernel.CreateMutexW(None, False, r"Local\GeminiMcpApplicationPolicy")
    if not gate:
        raise OSError("The local application preference lock is unavailable.")
    held = False
    try:
        held = kernel.WaitForSingleObject(gate, 1200) in {0, 128}
        if not held:
            raise OSError("The local application preference is busy.")
        revision, entries = load_registered_apps(path, strict=True)
        image, digest = identity
        if revision != previous_revision:
            raise ValueError("The local application preference changed during approval.")
        entries[_path_key(image)] = digest
        if len(entries) > _MAX_APPS:
            raise ValueError("The local always_allow_apps list is full.")
        data = json.dumps({
            "schema_version": 1, "revision": secrets.token_hex(16),
            "apps": [{"path": key, "sha256": value} for key, value in entries.items()],
        }).encode("utf-8")
        if len(data) > _MAX_SETTINGS_BYTES:
            raise ValueError("The local always_allow_apps list is full.")
        temporary = path.with_name(".desktop-applications-" + secrets.token_hex(12) + ".tmp")
        try:
            with temporary.open("xb") as output:
                output.write(data)
            temporary.replace(path)
        finally:
            with suppress(OSError):
                temporary.unlink()
    finally:
        if held:
            kernel.ReleaseMutex(gate)
        kernel.CloseHandle(gate)


def _check_picker() -> int:
    # Invoked only by the local console. The selected path arrives on a private pipe.
    if len(sys.argv) != 2 or sys.argv[1] != "--check-local":
        return 2
    try:
        selected = sys.stdin.readline(482).rstrip("\r\n")
        path, digest = executable_identity(selected)
        print(json.dumps({"path": path, "sha256": digest}))
    except (OSError, ValueError):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_check_picker())
