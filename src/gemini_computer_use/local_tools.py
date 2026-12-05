"""Restricted local file operations and fixed diagnostic PowerShell commands."""

from hashlib import sha256
from contextlib import ExitStack, contextmanager
import ctypes as ct
from ctypes import wintypes as wt
from dataclasses import dataclass
import msvcrt
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile

from .desktop import ActionRejected, Desktop
from .policy_loader import PolicyError, _expand, _resolved_roots, load_policy, redact_text, validate_path
from .powershell_sandbox import SandboxError, run_fixed_diagnostic
from .system_status import process_name, service_state
from .windows import _kernel, _winapi


SAFE_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9 _.-]{0,78}[a-zA-Z0-9_]|[a-zA-Z0-9]")
MOUNT_LABEL = re.compile(r"[a-z][a-z0-9_-]{0,31}\Z")
PS_COMMANDS = {
    "version": "$PSVersionTable.PSVersion.ToString()",
    "utc_time": "[DateTime]::UtcNow.ToString('o')",
}
PS_READ_OPERATIONS = {"process_status", "service_status"}
SERVICE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,39}\Z", re.ASCII)
_open_delete = _winapi(_kernel, "CreateFileW", wt.HANDLE, wt.LPCWSTR, wt.DWORD, wt.DWORD, ct.c_void_p,
                      wt.DWORD, wt.DWORD, wt.HANDLE)
_set_file_info = _winapi(_kernel, "SetFileInformationByHandle", wt.BOOL, wt.HANDLE, ct.c_int,
                         ct.c_void_p, wt.DWORD)
_close_file = _winapi(_kernel, "CloseHandle", wt.BOOL, wt.HANDLE)
_get_file_path = _winapi(_kernel, "GetFinalPathNameByHandleW", wt.DWORD, wt.HANDLE, wt.LPWSTR, wt.DWORD, wt.DWORD)
_drive_type = _winapi(_kernel, "GetDriveTypeW", wt.UINT, wt.LPCWSTR)


def _verify_opened_path(handle: int, expected: Path) -> None:
    buffer = ct.create_unicode_buffer(32768)
    length = _get_file_path(handle, buffer, len(buffer), 0)
    path = buffer.value.removeprefix("\\\\?\\")
    if not 0 < length < len(buffer) or Path(path) != expected:
        raise ActionRejected("Windows opened a different file path than the approved workspace path.")


@dataclass(frozen=True)
class WorkspaceScope:
    root: Path
    denied: tuple[Path, ...]


def _require_local_unredirected(candidate: Path) -> None:
    if (not candidate.is_absolute() or candidate.drive.startswith("\\") or _drive_type(candidate.anchor) != 3
            or ".." in candidate.parts):
        raise ValueError("A local fixed-volume path is required.")
    for ancestor in (*reversed(candidate.parents), candidate):
        if ancestor.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("Redirected Explorer paths are unavailable.")


@contextmanager
def _pin_directory(root: Path):
    _require_local_unredirected(root)
    with ExitStack() as handles:
        for path in (*reversed(root.parents), root):
            handle = _open_delete(str(path), 0x80, 3, None, 3, 0x02200000, None)
            if handle in {None, ct.c_void_p(-1).value}:
                raise OSError("Could not lock the workspace directory.")
            handles.callback(_close_file, handle)
            _verify_opened_path(handle, path)
            if path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise OSError("The workspace directory was redirected.")
        yield


def explorer_relative_path(value: str, scope: WorkspaceScope, *, directory: bool = False) -> Path:
    candidate = Path(value)
    if (not candidate.is_relative_to(scope.root)
            or any(os.path.isreserved(part) for part in candidate.relative_to(scope.root).parts)
            or any(candidate.is_relative_to(path) for path in scope.denied)):
        raise ValueError("Path is outside the local Explorer context.")
    _require_local_unredirected(candidate)
    if validate_path(candidate) != candidate or (directory and not candidate.is_dir()):
        raise ValueError("The Explorer context path changed.")
    return candidate.relative_to(scope.root)


class WorkspaceFiles:
    def __init__(self, directory: Path, desktop: Desktop, *, scoped_approval: bool = False, mounts=None):
        self.directory = directory.absolute()
        self.desktop = desktop
        self.scoped_approval = scoped_approval
        self.mounts = mounts if mounts is not None else {}
        if not isinstance(self.mounts, dict) or any(
            not isinstance(label, str) or not MOUNT_LABEL.fullmatch(label) or not isinstance(path, str)
            or not Path(_expand(path)).is_absolute()
            or Path(_expand(path)).drive.startswith("\\") for label, path in self.mounts.items()
        ):
            raise ValueError("Workspace mounts require named absolute local directories.")

    def _root(self, mount: str | None = None, *, write: bool = False) -> WorkspaceScope:
        root = self.directory
        try:
            _, writable, readonly, denied = _resolved_roots(load_policy())
            if mount is not None:
                if mount not in self.mounts:
                    raise ActionRejected("The requested workspace mount is not configured locally.")
                root = Path(_expand(self.mounts[mount]))
                allowed = writable if write else writable + readonly
                state_directory = self.directory.parent.resolve(strict=False)
                if (root == root.parent or root == Path.home().resolve()
                        or root.is_relative_to(state_directory) or state_directory.is_relative_to(root)
                        or root not in allowed):
                    raise PolicyError("The named mount does not have the required policy scope.")
            if root.resolve(strict=False) != root or any(root.is_relative_to(path) for path in denied):
                raise PolicyError("The workspace has been redirected or denied.")
            if mount is None:
                root.mkdir(exist_ok=True)
            if not root.is_dir():
                raise PolicyError("The workspace directory is missing.")
        except (PolicyError, OSError, RuntimeError) as error:
            raise ActionRejected("The requested workspace is outside the approved policy scope or unavailable.") from error
        return WorkspaceScope(root, tuple(denied))

    def _path(self, name: str, scope: WorkspaceScope) -> Path:
        if not SAFE_NAME.fullmatch(name) or os.path.isreserved(name):
            raise ActionRejected("Use a plain, non-reserved filename within the V2 workspace.")
        path = scope.root / name
        if any(path.is_relative_to(denied) for denied in scope.denied):
            raise ActionRejected("The requested file is in a hard-denied workspace location.")
        try:
            info = path.lstat()
        except FileNotFoundError:
            return path
        if not stat.S_ISREG(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT or info.st_nlink != 1:
            raise ActionRejected("Use a regular, unlinked file in the V2 workspace.")
        return path

    def explorer_context(self, lease: str, mount: str | None) -> dict:
        from .explorer_context import EXPLORER_WINDOW_CLASSES, read_explorer

        if mount is None:
            return {"status": "mount_required"}
        self.desktop.require_scope("filesystem")
        window = self.desktop.current(lease)
        if window["process"].casefold() != "explorer.exe" or window.get("class_name") not in EXPLORER_WINDOW_CLASSES:
            return {"status": "unsupported_window"}
        try:
            configured = self.mounts.get(mount)
            if configured is None:
                return {"status": "unavailable"}
            _require_local_unredirected(Path(_expand(configured)))
            scope = self._root(mount)
            _, _, readonly, _ = _resolved_roots(load_policy())
            if scope.root not in readonly:
                return {"status": "unavailable"}
            grant = self.desktop._grant(lease)
            self.desktop.authorize_mcp_action(
                grant.desktop_session, "workspace_read", "读取资源管理器目录", mount, "读取已授权挂载内的活动目录和选中文件名",
                scoped_to=("mount", mount, "explorer_context"),
            )
            self.desktop._same_target(lease, window)
            result = read_explorer(window)
            self.desktop._same_target(lease, window)
            if result["status"] != "ok":
                return {"status": result["status"]}
            _require_local_unredirected(scope.root)
            if self._root(mount) != scope or scope.root not in _resolved_roots(load_policy())[2]:
                return {"status": "unavailable"}
            directory = explorer_relative_path(result["path"], scope, directory=True)
            relative = redact_text(str(directory))
            budget = 4096 - len(relative.encode("utf-8"))
            if budget <= 0:
                return {"status": "unavailable"}
            names = []
            omitted = False
            for value in result["selected"]:
                try:
                    item = explorer_relative_path(value, scope)
                    if item.parent != directory:
                        raise ValueError
                except (OSError, PolicyError, ValueError):
                    omitted = True
                    continue
                name = redact_text(item.name)
                budget -= len(name.encode("utf-8"))
                if budget < 0:
                    omitted = True
                    break
                names.append(name)
            return {"status": "ok", "mount": mount, "relative_path": relative,
                    "selected_names": names, "truncated": result["truncated"] or omitted}
        except (ActionRejected, OSError, PolicyError, ValueError):
            return {"status": "unavailable"}

    def list(self, mount: str | None = None, desktop_session: str | None = None) -> dict:
        self.desktop.require_scope("filesystem")
        if mount is not None:
            self._root(mount)
            desktop_session = self.desktop.authorize_mcp_action(
                desktop_session, "workspace_read", "列出工作区文件", mount, "列出已配置目录中的文件名",
                scoped_to=("mount", mount, "list"),
            )
        root = self._root(mount)
        names = []
        for path in root.root.iterdir():
            try:
                self._path(path.name, root)
            except ActionRejected:
                continue
            names.append(path.name)
            if len(names) == 100:
                break
        return {"names": sorted(names), "limit": 100,
                **({"mount": mount, "desktop_session": desktop_session} if mount is not None else {})}

    def read(self, name: str, desktop_session: str | None = None, mount: str | None = None) -> dict:
        self.desktop.require_scope("filesystem")
        self._path(name, self._root(mount))
        desktop_session = self.desktop.authorize_mcp_action(
            desktop_session, "workspace_read", "读取文件", mount or "V2 文件区", name,
            scoped_to=("mount", mount, "read", name) if mount is not None else None,
        )
        path = self._path(name, self._root(mount))
        with path.open("rb") as source:
            _verify_opened_path(msvcrt.get_osfhandle(source.fileno()), path)
            data = source.read(65_537)
        if len(data) > 65_536:
            raise ActionRejected("The maximum text read size is 64 KiB.")
        try:
            return {"name": name, "text": data.decode("utf-8"), "desktop_session": desktop_session}
        except UnicodeDecodeError:
            raise ActionRejected("The file is not UTF-8 text.") from None

    def create(self, name: str, text: str, desktop_session: str | None = None, mount: str | None = None) -> dict:
        self.desktop.require_scope("filesystem")
        self._path(name, self._root(mount, write=True))
        encoded = text.encode("utf-8")
        desktop_session = self.desktop.authorize_mcp_action(
            desktop_session, "workspace_create", "创建文本文件", mount or "V2 文件区",
            f"{name} · {len(text)} 字符 · 不覆盖",
            scoped_to=(mount or "", name, sha256(encoded).hexdigest()) if self.scoped_approval or mount else None,
        )
        path = self._path(name, self._root(mount, write=True))
        try:
            with path.open("xb") as target:
                target.write(encoded)
        except FileExistsError:
            raise ActionRejected("The target already exists; its contents were preserved.") from None
        return {"created": name, "desktop_session": desktop_session}

    def write(self, mount: str, name: str, text: str, mode: str, desktop_session: str) -> dict:
        self.desktop.require_scope("filesystem")

        def checked_scope():
            self.desktop.require_running()
            self.desktop.authorizations.valid_session(desktop_session, self.desktop.transport)
            try:
                scope = self._root(mount, write=True)
            except ActionRejected as error:
                raise ActionRejected("The mount is outside the writable workspace policy.", code="FILE_PATH_DENIED") from error
            if scope.root not in self.desktop.local_policy().allowed_write_dirs:
                raise ActionRejected("The local policy does not allow writes to this mount.", code="FILE_PATH_DENIED")
            return scope

        if mode not in {"create", "overwrite", "append"} or Path(name).suffix.casefold() not in {".txt", ".md", ".csv"}:
            raise ActionRejected("Only plain text workspace files support create, overwrite or append.", code="FILE_PATH_DENIED")
        if "\0" in text:
            raise ActionRejected("Workspace text cannot contain NUL characters.")
        data = text.encode("utf-8")
        scope = checked_scope()
        with _pin_directory(scope.root):
            try:
                path = self._path(name, scope)
            except ActionRejected as error:
                raise ActionRejected(str(error), code="FILE_PATH_DENIED") from error
            before = None
            if mode != "create":
                before = path.lstat()
                with path.open("rb") as source:
                    _verify_opened_path(msvcrt.get_osfhandle(source.fileno()), path)
                    original = source.read(65_537)
                if len(original) > 65_536 or b"\0" in original:
                    raise ActionRejected("The file is not a bounded text file.")
                try:
                    original.decode("utf-8")
                except UnicodeDecodeError as error:
                    raise ActionRejected("The file is not UTF-8 text.") from error
                if mode == "append":
                    data = original + data
            if len(data) > 65_536:
                raise ActionRejected("The maximum workspace write size is 64 KiB.")
            with NamedTemporaryFile(dir=scope.root, delete=False, suffix=".tmp") as staged:
                temporary = Path(staged.name)
                try:
                    staged.write(data)
                    staged.flush()
                    os.fsync(staged.fileno())
                    staged.close()
                    if checked_scope() != scope or self._path(name, scope) != path:
                        raise ActionRejected("The workspace policy or target changed.", code="FILE_PATH_DENIED")
                    if mode == "create":
                        temporary.rename(path)
                    else:
                        current = path.lstat()
                        if (before.st_ino, before.st_mtime_ns, before.st_size) != (
                            current.st_ino, current.st_mtime_ns, current.st_size,
                        ):
                            raise ActionRejected("The workspace file changed before it could be replaced.", code="FILE_PATH_DENIED")
                        temporary.replace(path)
                finally:
                    temporary.unlink(missing_ok=True)
        return {"name": name, "operation": mode, "bytes": len(data)}

    def move(self, name: str, destination: str, desktop_session: str | None = None, mount: str | None = None) -> dict:
        self.desktop.require_scope("filesystem")
        root = self._root(mount, write=True)
        self._path(name, root)
        self._path(destination, root)
        desktop_session = self.desktop.authorize_mcp_action(
            desktop_session, "workspace_move", "移动文件", mount or "V2 文件区", f"{name} → {destination} · 不覆盖",
            scoped_to=("mount", mount, "move", name, destination) if mount is not None else None,
        )
        root = self._root(mount, write=True)
        try:
            self._path(name, root).rename(self._path(destination, root))
        except FileExistsError:
            raise ActionRejected("The destination already exists; its contents were preserved.") from None
        return {"moved": name, "destination": destination, "desktop_session": desktop_session}

    def remove(self, enabled: bool, name: str, desktop_session: str | None, mount: str | None = None) -> dict:
        self.desktop.require_scope("filesystem")
        self.desktop.require_scope("destructive_delete")
        if not enabled:
            raise ActionRejected("Workspace deletion is disabled in the local V2 configuration.")
        self.desktop.require_running()
        if desktop_session is None:
            raise ActionRejected("A current desktop task is required before requesting file deletion.")
        self.desktop.authorizations.valid_session(desktop_session, self.desktop.transport)
        file_path = self._path(name, self._root(mount, write=True))
        before = file_path.lstat()
        self.desktop.approve("一次性批准永久删除文件", str(file_path), "此操作不可撤销", risk="L3",
                             scope="destructive_delete")
        self.desktop.require_running()
        self.desktop.authorizations.valid_session(desktop_session, self.desktop.transport)
        if self._path(name, self._root(mount, write=True)) != file_path:
            raise ActionRejected("The approved workspace path changed before deletion.")

        # Pin the opened file against replacement or rename and examine this handle before deleting.
        handle = _open_delete(str(file_path), 0x10080, 1, None, 3, 0x200000, None)
        if handle in {None, ct.c_void_p(-1).value}:
            raise ActionRejected("The approved file could not be opened for deletion.")
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_NOINHERIT)
        except OSError:
            _close_file(handle)
            raise
        with os.fdopen(fd, "rb") as pinned:
            _verify_opened_path(handle, file_path)
            info = os.fstat(pinned.fileno())
            if ((info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
                    != (before.st_dev, before.st_ino, before.st_mtime_ns, before.st_size) or not stat.S_ISREG(info.st_mode)
                    or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT or info.st_nlink != 1):
                raise ActionRejected("The approved file changed before deletion.")
            self.desktop.require_running()
            self.desktop.authorizations.valid_session(desktop_session, self.desktop.transport)
            disposition = ct.c_ubyte(1)
            if not _set_file_info(handle, 4, ct.byref(disposition), ct.sizeof(disposition)):
                raise ActionRejected("Windows rejected deletion of the exact approved file.")
        return {"removed": name, "engine": "win32", "desktop_session": desktop_session}


def powershell(desktop: Desktop, operation: str, enabled: bool, desktop_session: str | None = None,
               pid: int | None = None, service: str | None = None, *, scoped_approval: bool = False) -> dict:
    desktop.require_scope("shell")
    if not enabled:
        raise ActionRejected("PowerShell diagnostics are disabled in the local V2 settings.")
    if operation in PS_READ_OPERATIONS:
        valid_process = operation == "process_status" and type(pid) is int and 1 <= pid <= 2147483647 and service is None
        valid_service = operation == "service_status" and isinstance(service, str) and SERVICE_NAME.fullmatch(service) and pid is None
        if not (valid_process or valid_service):
            raise ActionRejected("Supply one valid process ID or exact service name appropriate to the diagnostic.")
        desktop.require_running()
        if desktop_session is None:
            raise ActionRejected("A current approved task with PowerShell diagnostics permission is required.")
        task = desktop.authorizations.valid_session(desktop_session, desktop.transport)
        if desktop.approval_settings.scope_only is not True and "powershell_diagnostics" not in task.bundled_actions:
            raise ActionRejected("This task does not include PowerShell diagnostics permission.")
        try:
            value = process_name(pid) if valid_process else service_state(service)
        except OSError as error:
            raise ActionRejected(str(error)) from None
        desktop.require_running()
        desktop.authorizations.valid_session(desktop_session, desktop.transport)
        return {"operation": operation, "value": value, "engine": "win32", "desktop_session": desktop_session}
    elif operation in PS_COMMANDS and pid is None and service is None:
        statement = PS_COMMANDS[operation]
        desktop_session = desktop.authorize_mcp_action(
            desktop_session, "powershell_diagnostics", "运行只读 PowerShell 诊断", "Windows PowerShell", operation,
            scoped_to=("fixed-diagnostic", operation) if scoped_approval else None,
        )
    else:
        raise ActionRejected("Only the fixed PowerShell diagnostics and their typed parameters are supported.")
    runner = Path(__file__).with_name("powershell_diagnostics.ps1")
    source = f"& {{\n{runner.read_text(encoding='utf-8')}\n}} -Operation {operation}"
    try:
        status, output = run_fixed_diagnostic(source, statement.encode("ascii"), cancelled=desktop._approval_interrupted)
    except SandboxError as error:
        desktop.require_running()
        raise ActionRejected(str(error)) from None
    if status == 3:
        raise ActionRejected("The diagnostic command did not pass local PowerShell AST validation.")
    if status or len(output) > 128:
        raise ActionRejected("The local PowerShell diagnostic did not complete.")
    desktop.require_running()
    desktop.authorizations.valid_session(desktop_session, desktop.transport)
    return {"operation": operation, "value": output.decode("utf-8").strip(), "desktop_session": desktop_session}
