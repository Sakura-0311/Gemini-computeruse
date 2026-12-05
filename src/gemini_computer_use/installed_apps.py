"""Resolve installed desktop apps without activating shell links or associations."""

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat
import struct
import unicodedata
import winreg

from .application_policy import _version_identity, launch_executable_identity


_APP_PATHS = r"Software\Microsoft\Windows\CurrentVersion\App Paths"
_DRIVE = re.compile(r"[A-Za-z]:")
_ENV_REFERENCE = re.compile(r"%([A-Za-z][A-Za-z0-9_()]*)%")
_INSTALL_VARIABLES = {
    "appdata", "localappdata", "programfiles", "programfiles(x86)", "programw6432", "systemroot", "windir",
}
_LINK_HEADER = bytes.fromhex("4c0000000114020000000000c000000000000046")
_LINK_LIMIT = 256 * 1024
_REGISTRY_LIMIT = 4096
_MENU_LIMIT = 4096
_ALIASES = tuple(map(frozenset, (
    ("chrome", "googlechrome"),
    ("msedge", "microsoftedge", "edge"),
    ("code", "visualstudiocode", "vscode"),
    ("wps", "wpsoffice"),
    ("wechat", "weixin", "微信"),
    ("paint", "mspaint"),
    ("calculator", "calc"),
    ("explorer", "fileexplorer"),
)))
_LAUNCHERS = {
    "bash", "cmd", "conhost", "cscript", "dash", "electron", "fish", "forfiles", "installutil",
    "java", "javaw", "msbuild", "mshta", "msiexec", "node", "nu", "nushell", "odbcconf",
    "perl", "php", "powershell", "powershellise", "pwsh", "py", "python", "pythonw", "pyw",
    "regsvr32", "rscript", "ruby", "runas", "rundll32", "sh", "ssh", "wmic", "wscript",
    "wsl", "wt", "zsh",
}
_LAUNCHER_METADATA = (
    "commandprompt", "powershell", "windowsscripthost", "windowscommandprocessor", "windowsterminal",
    "pythoninterpreter", "pythonlauncher", "nodejs", "javaplatform",
    "windowsinstaller", "installshield", "innosetup", "uninstaller",
)

_shell = ctypes.WinDLL("shell32", use_last_error=True)
_folder_path = _shell.SHGetFolderPathW
_folder_path.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR]
_folder_path.restype = ctypes.c_long
_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_drive_type = _kernel.GetDriveTypeW
_drive_type.argtypes = [wintypes.LPCWSTR]
_drive_type.restype = wintypes.UINT
_windows_directory = _kernel.GetWindowsDirectoryW
_windows_directory.argtypes = [wintypes.LPWSTR, wintypes.UINT]
_windows_directory.restype = wintypes.UINT


@dataclass(frozen=True)
class InstalledApp:
    name: str
    path: Path
    fingerprint: str


def _name_key(value: str) -> str:
    return "".join(character for character in value.casefold().removesuffix(".exe") if character.isalnum())


def _launcher_name(value: str) -> bool:
    key = _name_key(Path(value).name)
    return key in _LAUNCHERS or re.fullmatch(r"(?:pythonw?|node(?:js)?|pwsh|powershell|ruby|perl)\d+", key) is not None


def _literal_executable(value: str, *, expand: bool = False) -> Path | None:
    """Accept a single absolute EXE path before any executable lookup."""
    if len(value) > 482:
        return None
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        value = value[1:-1]
    if expand:
        environment = {key.casefold(): item for key, item in os.environ.items() if key.casefold() in _INSTALL_VARIABLES}
        value = _ENV_REFERENCE.sub(lambda match: environment.get(match[1].casefold(), match[0]), value)
    if (len(value) > 480 or "%" in value or any(character in value[2:] for character in ':*?"<>|')
            or any(unicodedata.category(character) in {"Cc", "Cf"} for character in value)):
        return None
    path = Path(value)
    if (not path.is_absolute() or not _DRIVE.fullmatch(path.drive) or path.suffix.casefold() != ".exe"
            or ".." in path.parts or os.path.isreserved(path)):
        return None
    return path


def _registry_entries():
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                root = winreg.OpenKey(hive, _APP_PATHS, 0, winreg.KEY_READ | view)
            except OSError:
                continue
            with root:
                for index in range(_REGISTRY_LIMIT):
                    try:
                        name = winreg.EnumKey(root, index)
                    except OSError:
                        break
                    if not name.casefold().endswith(".exe"):
                        continue
                    try:
                        with winreg.OpenKey(root, name) as key:
                            value, kind = winreg.QueryValueEx(key, None)
                    except OSError:
                        continue
                    if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) and isinstance(value, str):
                        if path := _literal_executable(value, expand=kind == winreg.REG_EXPAND_SZ):
                            yield name, path


def _program_folders():
    for csidl in (0x002, 0x017):  # CSIDL_PROGRAMS and CSIDL_COMMON_PROGRAMS
        path = ctypes.create_unicode_buffer(260)
        if _folder_path(None, csidl | 0x4000, None, 0, path) == 0 and path.value:  # CSIDL_FLAG_DONT_VERIFY
            yield Path(path.value)


def _local_program_folder(folder: Path) -> bool:
    if not folder.is_absolute() or not _DRIVE.fullmatch(folder.drive) or _drive_type(folder.anchor) != 3:
        return False
    return all(
        not path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
        for path in (*reversed(folder.parents), folder)
    )


def _menu_shortcuts():
    budget = _MENU_LIMIT
    for folder in _program_folders():
        try:
            if not _local_program_folder(folder):
                continue
        except OSError:
            continue
        directories = [folder]
        while directories and budget:
            try:
                with os.scandir(directories.pop()) as entries:
                    for entry in entries:
                        if not budget:
                            break
                        budget -= 1
                        try:
                            attributes = entry.stat(follow_symlinks=False).st_file_attributes
                        except OSError:
                            continue
                        if attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                            continue
                        if attributes & stat.FILE_ATTRIBUTE_DIRECTORY:
                            directories.append(entry.path)
                        elif entry.name.casefold().endswith(".lnk"):
                            yield Path(entry.path)
            except OSError:
                continue


def _link_string(info: bytes, offset: int, header: int, *, unicode: bool) -> str:
    if not header <= offset < len(info):
        raise ValueError("Invalid Shell Link string offset.")
    if unicode:
        for end in range(offset, len(info) - 1, 2):
            if info[end:end + 2] == b"\0\0":
                return info[offset:end].decode("utf-16-le")
    else:
        end = info.index(b"\0", offset)
        return info[offset:end].decode("mbcs")
    raise ValueError("Unterminated Shell Link string.")


def _link_target(data: bytes) -> Path | None:
    """Read the explicit local LinkInfo path without invoking the shell."""
    if len(data) < 76 or not data.startswith(_LINK_HEADER):
        return None
    flags, = struct.unpack_from("<I", data, 20)
    if not flags & 0x2 or flags & (0x100 | 0x1000 | 0x2000):  # ForceNoLinkInfo, HasDarwinID, RunAsUser
        return None
    offset = 76
    try:
        if flags & 0x1:
            size, = struct.unpack_from("<H", data, offset)
            offset += 2 + size
        size, header, where, _, local, _, suffix = struct.unpack_from("<7I", data, offset)
        if (where != 1 or size > len(data) - offset or size <= header
                or (header != 28 and header < 36)):
            return None
        info = data[offset:offset + size]
        if header >= 36:
            local_unicode, suffix_unicode = struct.unpack_from("<2I", info, 28)
        else:
            local_unicode = suffix_unicode = 0
        base = _link_string(info, local_unicode or local, header, unicode=bool(local_unicode))
        ending = _link_string(info, suffix_unicode or suffix, header, unicode=bool(suffix_unicode))
        # The suffix is the second half of the stored path. Neither part is
        # passed to a path search, an association handler, or the command line.
        return _literal_executable(base + ending)
    except (IndexError, struct.error, ValueError):
        return None


def _menu_entries():
    for shortcut in _menu_shortcuts():
        try:
            with shortcut.open("rb") as source:
                data = source.read(_LINK_LIMIT + 1)
            if len(data) <= _LINK_LIMIT and (target := _link_target(data)) is not None:
                yield shortcut.stem, target
        except OSError:
            continue


def _safe_identity(path: Path) -> tuple[Path, str]:
    if _launcher_name(path.name):
        raise ValueError("Command and script hosts cannot be launched.")
    canonical, fingerprint = launch_executable_identity(str(path))
    executable = Path(canonical)
    original, product, description = _version_identity(executable)
    if (_launcher_name(original) or _launcher_name(executable.name) or _launcher_name(product)
            or any(marker in _name_key(product + " " + description) for marker in _LAUNCHER_METADATA)):
        raise ValueError("Command and script hosts cannot be launched.")
    return executable, fingerprint


def _legacy_system_app(aliases: frozenset[str]) -> InstalledApp | None:
    # Some Windows installs expose neither of these previous tool entries
    # through an App Paths key nor a normal Win32 Start Menu executable link.
    if "calc" in aliases:
        relative = Path("System32/calc.exe")
    elif "explorer" in aliases:
        relative = Path("explorer.exe")
    else:
        return None
    directory = ctypes.create_unicode_buffer(260)
    if not 0 < _windows_directory(directory, len(directory)) < len(directory):
        return None
    try:
        path, digest = _safe_identity(Path(directory.value) / relative)
        return InstalledApp(path.stem, path, digest)
    except (OSError, ValueError):
        return None


def resolve_installed_app(name: str) -> InstalledApp:
    if (not isinstance(name, str) or not 1 <= len(name) <= 100
            or any(not character.isalnum() and character not in " .-_()" for character in name)):
        raise ValueError("Supply an installed app name, without a path, arguments or a command.")
    query = _name_key(name.strip())
    if not query or _launcher_name(query):
        raise ValueError("Supply the name of an installed graphical app.")
    aliases = next((group for group in _ALIASES if query in group), frozenset({query}))
    ranked: dict[int, dict[str, InstalledApp]] = {}
    for entries in (_registry_entries(), _menu_entries()):
        for label, path in entries:
            target_key, label_key = _name_key(path.name), _name_key(label)
            if query == target_key:
                rank = 0
            elif query == label_key:
                rank = 1
            elif target_key in aliases or label_key in aliases:
                rank = 2
            else:
                continue
            try:
                selected, digest = _safe_identity(path)
            except (OSError, ValueError):
                continue
            ranked.setdefault(rank, {})[os.path.normcase(str(selected))] = InstalledApp(selected.stem, selected, digest)
    if not ranked:
        if app := _legacy_system_app(aliases):
            return app
        raise ValueError("No eligible installed graphical app matches that name.")
    matches = ranked[min(ranked)]
    if len(matches) != 1:
        raise ValueError("Several installed apps match that name. Use the exact app or executable name.")
    return next(iter(matches.values()))


def validate_installed_app(app: InstalledApp) -> None:
    """Recheck the approved executable and fingerprint immediately before launch."""
    try:
        selected, digest = _safe_identity(app.path)
        if selected == app.path and digest == app.fingerprint:
            return
    except (OSError, ValueError):
        pass
    raise ValueError("The installed executable changed after it was resolved. Select the app again.")
