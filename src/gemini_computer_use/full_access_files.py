"""Handle-checked local data roots for the explicitly activated MCP instance."""

from contextlib import ExitStack, contextmanager
import ctypes as ct
from ctypes import wintypes as wt
from hashlib import sha256
import msvcrt
import os
from pathlib import Path
import re
import secrets
import stat

from .input_devices import ActionRejected
from .local_tools import _close_file, _drive_type, _open_delete, _set_file_info, _verify_opened_path
from .windows import _kernel, _winapi


TEXT_BYTES = 256 * 1024
_INVALID = ct.c_void_p(-1).value
_READ = 0x80000000
_WRITE = 0x40000000
_DELETE = 0x10000
_ATTRIBUTES = 0x80
_OPEN_REPARSE = 0x00200000
_BACKUP_SEMANTICS = 0x02000000
_DRIVE_REMOVABLE = 2
_DRIVE_FIXED = 3
_FILE_SUPPORTS_HARD_LINKS = 0x00400000
_MOVEFILE_REPLACE_EXISTING = 0x1
_MOVEFILE_WRITE_THROUGH = 0x8
_SYSTEM_ROOT_NAMES = {"windows", "program files", "program files (x86)", "programdata", "boot",
                      "recovery", "$recycle.bin", "system volume information", "documents and settings"}
_BINARY_SUFFIXES = {".bin", ".dll", ".exe", ".pdf", ".zip", ".7z", ".docx", ".xlsx", ".pptx",
                    ".png", ".jpg", ".jpeg", ".gif", ".mp4", ".wav", ".ico", ".lnk"}
_flush = _winapi(_kernel, "FlushFileBuffers", wt.BOOL, wt.HANDLE)
_move_file = _winapi(_kernel, "MoveFileExW", wt.BOOL, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD)
_volume_info = _winapi(_kernel, "GetVolumeInformationByHandleW", wt.BOOL, wt.HANDLE, wt.LPWSTR, wt.DWORD,
                      ct.POINTER(wt.DWORD), ct.POINTER(wt.DWORD), ct.POINTER(wt.DWORD), wt.LPWSTR, wt.DWORD)


class _Rename(ct.Structure):
    _fields_ = [("replace", wt.BOOL), ("directory", wt.HANDLE), ("length", wt.DWORD), ("name", wt.WCHAR * 1024)]


def fixed_path(value: str, *, allow_removable: bool = False) -> Path:
    if not isinstance(value, str) or not re.match(r"^[a-zA-Z]:[\\/]", value) or len(value) > 768:
        raise ActionRejected("Supply an absolute path on a local drive.", code="FILE_PATH_DENIED")
    parts = re.split(r"[\\/]+", value[3:].rstrip("\\/"))
    if any(os.path.isreserved(part) or part in {".", ".."} for part in parts):
        raise ActionRejected("Reserved names and path traversal are unavailable.", code="FILE_PATH_DENIED")
    path = Path(value)
    drive_type = _drive_type(path.anchor)
    if drive_type != _DRIVE_FIXED and not (allow_removable and drive_type == _DRIVE_REMOVABLE):
        raise ActionRejected("The path is outside the permitted local drive types.", code="FILE_PATH_DENIED")
    return path


def _checked_handle(handle):
    if handle in {None, _INVALID}:
        raise ct.WinError(ct.get_last_error())
    return handle


@contextmanager
def _open(path: Path, access: int, *, create: bool = False, directory: bool = False):
    flags = _OPEN_REPARSE | (_BACKUP_SEMANTICS if directory else 0)
    handle = _checked_handle(_open_delete(str(path), access, 1, None, 1 if create else 3, flags, None))
    mode = os.O_BINARY | os.O_NOINHERIT
    mode |= os.O_RDWR if access & _WRITE else os.O_RDONLY
    try:
        descriptor = msvcrt.open_osfhandle(handle, mode)
    except BaseException:
        try:
            if create:
                _mark_deleted(handle)
        finally:
            _close_file(handle)
        raise
    with ExitStack() as cleanup:
        if directory:
            cleanup.callback(os.close, descriptor)
            stream = None
        else:
            try:
                source = os.fdopen(descriptor, "r+b" if access & _WRITE else "rb")
            except BaseException:
                try:
                    if create:
                        _mark_deleted(handle)
                finally:
                    os.close(descriptor)
                raise
            stream = cleanup.enter_context(source)
        try:
            _verify_opened_path(handle, path)
            info = os.fstat(descriptor)
            if (info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT or
                    (not stat.S_ISDIR(info.st_mode) and not _single_link(handle, info))):
                raise ActionRejected("Redirected, nonregular and multiply linked entries are unavailable.",
                                     code="FILE_PATH_DENIED")
        except BaseException:
            if create:
                _mark_deleted(handle)
            raise
        yield handle, stream, info


def _single_link(handle, info) -> bool:
    if not stat.S_ISREG(info.st_mode):
        return False
    if info.st_nlink != 0:
        return info.st_nlink == 1
    # Some local filesystems report zero where hard links are unsupported.
    flags = wt.DWORD()
    return bool(_volume_info(handle, None, 0, None, None, ct.byref(flags), None, 0)
                and not flags.value & _FILE_SUPPORTS_HARD_LINKS)


def _fingerprint(info) -> tuple:
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size


@contextmanager
def _pinned_directories(path: Path, root_identities=None):
    with ExitStack() as stack:
        for component in (*reversed(path.parents), path):
            handle, _, info = stack.enter_context(_open(component, _ATTRIBUTES, directory=True))
            if not stat.S_ISDIR(info.st_mode):
                raise ActionRejected("A verified local directory is required.", code="FILE_PATH_DENIED")
            expected = root_identities.get(component) if root_identities else None
            if expected is not None and expected != (info.st_dev, info.st_ino):
                raise ActionRejected("A configured data root changed after local activation.", code="FILE_PATH_DENIED")
        yield handle, info


def _rename(handle, destination: Path) -> None:
    name = str(destination)
    info = _Rename(0, None, len(name.encode("utf-16-le")), name)
    if not _set_file_info(handle, 3, ct.byref(info), _Rename.name.offset + info.length):
        raise ct.WinError(ct.get_last_error())


def _text(data: bytes, path: Path, *, partial: bool = False) -> str | None:
    if path.suffix.casefold() in _BINARY_SUFFIXES:
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        # A bounded prefix may end halfway through a UTF-8 character.
        if error.reason != "unexpected end of data" or not partial:
            return None
        text = data[:error.start].decode("utf-8")
    return text if all(char >= " " or char in "\r\n\t" for char in text) else None


class FullAccessFiles:
    def __init__(self, roots: list[str], protected: tuple[Path, ...]):
        self.protected = (*protected, *(Path(os.environ[name]) for name in
                                       ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramData")
                                       if name in os.environ))
        self.roots = tuple(fixed_path(value, allow_removable=True) for value in roots)
        self._root_identities = {}
        for root in self.roots:
            self._boundary(root, change_tree=False)
            with _pinned_directories(root) as (_, info):
                self._root_identities[root] = (info.st_dev, info.st_ino)

    def _directories(self, path: Path):
        return _pinned_directories(path, self._root_identities)

    def _boundary(self, path: Path, *, change_tree: bool) -> None:
        system_path = (_drive_type(path.anchor) != _DRIVE_REMOVABLE if path == path.parent else
                       path.parts[1].casefold() in _SYSTEM_ROOT_NAMES)
        if system_path or any(
            path.is_relative_to(item) or (change_tree and item.is_relative_to(path)) for item in self.protected
        ):
            raise ActionRejected("The path intersects a protected system or control-plane location.",
                                 code="FILE_PATH_DENIED")

    def _path(self, value: str, *, change_tree: bool = False) -> Path:
        path = fixed_path(value, allow_removable=True)
        self._boundary(path, change_tree=change_tree)
        if not any(path.is_relative_to(root) for root in self.roots) or (change_tree and path in self.roots):
            raise ActionRejected("The path is outside the configured data scope.", code="FILE_PATH_DENIED")
        return path

    def run(self, operation: str, value: str, destination: str | None, text: str | None, check, confirm) -> dict:
        check()
        if (operation not in {"list", "read", "write", "mkdir", "move", "delete"}
                or (text is not None) != (operation == "write")
                or (destination is not None) != (operation == "move")):
            raise ActionRejected("Supply the parameters required by the selected file operation.", code="FILE_INPUT_INVALID")
        path = self._path(value, change_tree=operation in {"move", "delete"})
        if operation != "list" and path in self._root_identities:
            raise ActionRejected("Select an entry inside the data root.", code="FILE_PATH_DENIED")
        if operation == "list":
            with self._directories(path), os.scandir(path) as entries:
                names = []
                truncated = False
                for index, entry in enumerate(entries):
                    if index >= 256:
                        truncated = True
                        break
                    try:
                        child = path / entry.name
                        self._boundary(child, change_tree=False)
                        with _open(child, _ATTRIBUTES, directory=True) as (_, _, info):
                            names.append({"name": entry.name, "directory": stat.S_ISDIR(info.st_mode)})
                    except (OSError, ActionRejected):
                        continue
                check()
                return {"entries": names, "truncated": truncated}
        if operation == "read":
            with self._directories(path.parent), _open(path, _READ) as (_, source, info):
                data = source.read(TEXT_BYTES)
                content = _text(data, path, partial=info.st_size > len(data))
                check()
                if content is None:
                    return {"kind": "binary", "size": info.st_size, "sha256": sha256(data).hexdigest(),
                            "digest_bytes": len(data), "digest_complete": len(data) == info.st_size}
                if info.st_size > TEXT_BYTES:
                    raise ActionRejected("The text file exceeds 256 KiB.", code="FILE_SIZE_LIMIT")
                return {"kind": "text", "size": len(data), "text": content}
        if operation == "write":
            return self._write(path, text, check)
        if operation == "mkdir":
            with self._directories(path.parent):
                check()
                path.mkdir()
            return {"created": True}
        if operation == "move":
            target = self._path(destination, change_tree=True)
            if path.drive.casefold() != target.drive.casefold():
                raise ActionRejected("Move requires paths on the same local volume.", code="FILE_PATH_DENIED")
            with (self._directories(path.parent), self._directories(target.parent) as (_, volume),
                  _open(path, _DELETE | _ATTRIBUTES, directory=True) as (handle, _, info)):
                if info.st_dev != volume.st_dev:
                    raise ActionRejected("Move requires paths on the same local volume.", code="FILE_PATH_DENIED")
                check()
                _rename(handle, target)
            return {"moved": True}
        return self._delete(path, check, confirm)

    def _write(self, path: Path, text: str, check) -> dict:
        data = text.encode("utf-8")
        if len(data) > TEXT_BYTES:
            raise ActionRejected("The text exceeds 256 KiB.", code="FILE_SIZE_LIMIT")
        if _text(data, path) is None:
            raise ActionRejected("Only UTF-8 text can be written.", code="FILE_BINARY_DENIED")
        temporary = path.with_name(".gemini-write-" + secrets.token_hex(12))
        with self._directories(path.parent):
            try:
                original = path.lstat()
            except FileNotFoundError:
                original = None
            staged_id = None
            try:
                with _open(temporary, _READ | _WRITE | _DELETE, create=True) as (handle, staged, info):
                    staged_id = info.st_dev, info.st_ino
                    staged.write(data)
                    staged.flush()
                    if not _flush(handle):
                        raise ct.WinError(ct.get_last_error())
                self._publish(temporary, staged_id, data, path, original, check)
                staged_id = None
            finally:
                if staged_id is not None:
                    _remove_staged(temporary, staged_id)
        return {"bytes": len(data)}

    @staticmethod
    def _publish(temporary: Path, staged_id: tuple, data: bytes, path: Path, original, check) -> None:
        with _open(temporary, _READ) as (_, source, staged):
            # The write timestamp may change when the writer closes on FAT.
            if ((staged.st_dev, staged.st_ino) != staged_id or staged.st_size != len(data)
                    or source.read(len(data)) != data):
                raise ActionRejected("The temporary file changed before publication.", code="FILE_PATH_DENIED")
            flags = _MOVEFILE_WRITE_THROUGH
            check()
            if original is not None:
                with _open(path, _READ) as (_, target, info):
                    if _fingerprint(original) != _fingerprint(info):
                        raise ActionRejected("The overwrite target changed before verification.", code="FILE_PATH_DENIED")
                    if info.st_size > TEXT_BYTES or _text(target.read(TEXT_BYTES), path) is None:
                        raise ActionRejected("The existing file is not bounded UTF-8 text.", code="FILE_BINARY_DENIED")
                    check()
                flags |= _MOVEFILE_REPLACE_EXISTING
        # Close both file handles for portable rename. The directory chain
        # remains pinned, and no callback runs before this path-based operation.
        if not _move_file(str(temporary), str(path), flags):
            raise ct.WinError(ct.get_last_error())

    def _delete(self, path: Path, check, confirm) -> dict:
        with (self._directories(path.parent),
              _open(path, _DELETE | _ATTRIBUTES, directory=True) as (handle, _, info)):
            check()
            started = confirm(path, "空目录" if stat.S_ISDIR(info.st_mode) else "文件")
            check()
            if not started:
                raise ActionRejected("The local deletion confirmation expired.", code="FILE_DELETE_EXPIRED")
            _mark_deleted(handle)
        return {"deleted": True}


def _mark_deleted(handle):
    disposition = ct.c_ubyte(1)
    if not _set_file_info(handle, 4, ct.byref(disposition), ct.sizeof(disposition)):
        raise ct.WinError(ct.get_last_error())


def _remove_staged(temporary: Path, identity: tuple) -> None:
    try:
        with _open(temporary, _DELETE | _ATTRIBUTES) as (handle, _, info):
            if (info.st_dev, info.st_ino) == identity:
                _mark_deleted(handle)
    except FileNotFoundError:
        pass
