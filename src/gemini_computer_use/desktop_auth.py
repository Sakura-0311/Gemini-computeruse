"""State for locally approved window access."""

from dataclasses import dataclass, field
from enum import Enum
from functools import wraps
import json
from pathlib import Path
import secrets
from threading import RLock
import time
from typing import Literal


SESSION_MAX_TIMEOUT_SECONDS = 2 * 60 * 60
MCP_SESSION_TIMEOUT_SECONDS = 15 * 60
GOOGLE_SESSION_TIMEOUT_SECONDS = MCP_SESSION_TIMEOUT_SECONDS
WINDOW_ACTIONS = {
    "chrome_home": "Chrome HTTPS 首页",
    "chrome_url": "Chrome 其他 HTTPS 网址",
    "scroll": "滚动",
    "navigation_keys": "导航按键",
    "notepad_text": "记事本文字输入",
    "type_text": "通用文字输入",
    "other_keys": "其他按键（含回车）",
    "click": "点击（可能提交、上传或删除）",
    "drag": "拖拽（可能移动或上传）",
    "background_invoke": "后台触发或切换控件",
    "background_edit": "后台修改控件内容",
    "window_state": "更改窗口状态",
}
MCP_ACTIONS = {
    "app_launch": "启动本机已安装的图形应用",
    "browser_start": "启动独立浏览器",
    "browser_navigation": "在独立浏览器打开网页",
    "browser_click": "点击独立网页控件",
    "browser_type": "填写独立网页内容",
    "browser_scroll": "滚动独立浏览器网页",
    "browser_download": "下载独立网页文件",
    "browser_close": "关闭独立浏览器",
    "workspace_read": "读取 V2 文件区文本",
    "workspace_create": "在 V2 文件区新建文本",
    "workspace_move": "在 V2 文件区移动文本",
    "powershell_diagnostics": "运行固定只读 PowerShell 诊断",
}
AUTHORIZATION_ACTIONS = {**WINDOW_ACTIONS, **MCP_ACTIONS}
DEFAULT_WINDOW_ACTIONS = frozenset({"chrome_home", "scroll", "navigation_keys", "notepad_text"})
DEFAULT_MCP_ACTIONS = frozenset({
    "app_launch", "browser_start", "browser_navigation", "browser_scroll", "browser_close", "workspace_read",
})
DEFAULT_BUNDLED_ACTIONS = DEFAULT_WINDOW_ACTIONS | DEFAULT_MCP_ACTIONS


class CapabilityScope(Enum):
    GOOGLE = "google-connected-apps"


@dataclass(frozen=True)
class ClientScope:
    label: str
    generation: str = field(repr=False)


DesktopTransport = str | CapabilityScope | ClientScope | None


class DesktopAuthorizationError(RuntimeError):
    """A desktop grant is unavailable or invalid."""


class LeaseExpired(DesktopAuthorizationError):
    code = "LEASE_EXPIRED"


def window_identity(window: dict) -> tuple:
    return tuple(window.get(field) for field in ("hwnd", "pid", "process_started", "thread_id", "class_name", "process"))


@dataclass(frozen=True)
class AuthorizationPolicy:
    mode: str = "session"
    minutes: int = 120
    revision: str = ""
    permission_mode: str = "custom"
    bundled_actions: frozenset[str] = DEFAULT_BUNDLED_ACTIONS

    @property
    def permission_scope(self) -> tuple[str, str, int, str, frozenset[str]]:
        return self.revision, self.mode, self.minutes, self.permission_mode, self.bundled_actions

    def actions_for_window(self, window: dict, background: bool) -> frozenset[str]:
        actions = self.bundled_actions & WINDOW_ACTIONS.keys()
        process = window["process"].lower()
        if process != "chrome.exe":
            actions -= {"chrome_home", "chrome_url"}
        if process != "notepad.exe":
            actions -= {"notepad_text"}
        if not background:
            actions -= {"background_invoke", "background_edit"}
        return actions

    def lifetime_seconds(self, transport: DesktopTransport) -> int | None:
        if self.mode == "duration":
            return self.minutes * 60
        if transport is CapabilityScope.GOOGLE or isinstance(transport, ClientScope):
            return GOOGLE_SESSION_TIMEOUT_SECONDS
        return SESSION_MAX_TIMEOUT_SECONDS

    @classmethod
    def load(cls, path: Path) -> "AuthorizationPolicy":
        try:
            with path.open(encoding="utf-8-sig") as source:
                text = source.read(4097)
        except FileNotFoundError:
            return cls()
        except (OSError, UnicodeError):
            raise DesktopAuthorizationError("Desktop authorization settings are unavailable.") from None
        try:
            value = json.loads(text)
            mode, minutes, revision = value["mode"], value["minutes"], value["revision"]
            permission_mode = value.get("permission_mode", "custom")
            actions = value.get("bundled_actions", list(DEFAULT_BUNDLED_ACTIONS))
            if (
                len(text) > 4096 or mode not in ("session", "duration")
                or permission_mode not in ("custom", "full")
                or type(minutes) is not int or not 1 <= minutes <= 480
                or not isinstance(revision, str) or len(revision) > 128
                or not isinstance(actions, list) or len(actions) > len(AUTHORIZATION_ACTIONS)
                or any(not isinstance(action, str) or action not in AUTHORIZATION_ACTIONS for action in actions)
                or len(set(actions)) != len(actions)
            ):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise DesktopAuthorizationError("Open the EXE and save valid desktop authorization settings.") from None
        if permission_mode == "full":
            actions = list(AUTHORIZATION_ACTIONS)
        return cls(mode, minutes, revision, permission_mode, frozenset(actions))


@dataclass
class WindowGrant:
    token: str
    desktop_session: str
    transport: DesktopTransport
    window: dict
    expires_at: float | None
    bundled_actions: frozenset[str] = frozenset()
    observation: dict | None = None
    background: bool = False
    application: tuple[str, str] | None = None
    owner_agent_id: str | None = None
    lease_mode: Literal["exclusive", "shared_read"] = "exclusive"
    semantic_observation: dict | None = field(default=None, repr=False)
    uia_snapshot: tuple | None = field(default=None, repr=False)
    display_topology: tuple | None = field(default=None, repr=False)


@dataclass
class TaskGrant:
    token: str
    transport: DesktopTransport
    expires_at: float
    bundled_actions: frozenset[str]
    scoped_approvals: dict[tuple[str, tuple[str, ...]], float] = field(default_factory=dict, repr=False, compare=False)
    application_approvals: set[tuple[str, str]] = field(default_factory=set, repr=False, compare=False)

    def allows_scope(self, capability: str, scope: tuple[str, ...]) -> bool:
        now = time.monotonic()
        for key, expires_at in tuple(self.scoped_approvals.items()):
            if now >= expires_at:
                del self.scoped_approvals[key]
        return (capability, scope) in self.scoped_approvals

    def remember_scope(self, capability: str, scope: tuple[str, ...]) -> None:
        self.allows_scope(capability, scope)
        if len(self.scoped_approvals) < 32:
            self.scoped_approvals[capability, scope] = min(self.expires_at, time.monotonic() + 300)


def _locked(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        with self.lock:
            return method(self, *args, **kwargs)
    return call


class WindowGrants:
    """Shared grant metadata, protected independently of UI and worker calls."""

    def __init__(self, policy_path: Path, *, startup_policy: AuthorizationPolicy | None = None):
        self.lock = RLock()
        self.policy_path = policy_path
        self.startup_policy = startup_policy
        self.permission_scope = None
        self.grants: dict[str, WindowGrant] = {}
        self.task_grants: dict[str, TaskGrant] = {}
        self.recently_closed: dict[str, None] = {}

    @_locked
    def close_transport(self, transport: str) -> None:
        self.recently_closed[transport] = None
        while len(self.recently_closed) > 128:
            del self.recently_closed[next(iter(self.recently_closed))]
        for records in (self.task_grants, self.grants):
            for token, grant in tuple(records.items()):
                if grant.transport == transport:
                    del records[token]

    @_locked
    def policy(self) -> AuthorizationPolicy:
        policy = self.startup_policy or AuthorizationPolicy.load(self.policy_path)
        if self.permission_scope != policy.permission_scope:
            self.grants.clear()
            self.task_grants.clear()
            self.permission_scope = policy.permission_scope
        now = time.monotonic()
        expired_tasks = set()
        for token, grant in tuple(self.task_grants.items()):
            if now >= grant.expires_at:
                expired_tasks.add(token)
                del self.task_grants[token]
        for token, grant in tuple(self.grants.items()):
            if (grant.desktop_session in expired_tasks
                    or (grant.expires_at is not None and now >= grant.expires_at)):
                del self.grants[token]
        return policy

    @_locked
    def select_session(self, requested: str | None, transport: DesktopTransport) -> str:
        self.policy()
        if requested is not None:
            self.valid_session(requested, transport)
            return requested
        if isinstance(transport, str):
            for grant in self.task_grants.values():
                if grant.transport == transport:
                    return grant.token
        return secrets.token_urlsafe(24)

    @_locked
    def discard_client(self, client: ClientScope) -> None:
        """Release only the invalidated credential generation on the worker thread."""
        for token, grant in tuple(self.task_grants.items()):
            if grant.transport == client:
                del self.task_grants[token]
        for token, grant in tuple(self.grants.items()):
            if grant.transport == client:
                del self.grants[token]

    @_locked
    def issue_session(
        self, token: str, transport: DesktopTransport, policy: AuthorizationPolicy,
    ) -> TaskGrant:
        latest = self.policy()
        if transport in self.recently_closed:
            raise DesktopAuthorizationError("The MCP transport session closed during confirmation.")
        if policy.permission_scope != latest.permission_scope:
            raise DesktopAuthorizationError("Local desktop authorization was revoked during confirmation.")
        existing = self.task_grants.get(token)
        if existing:
            if existing.transport != transport:
                raise DesktopAuthorizationError("Desktop session authorization belongs to another session.")
            return existing
        if len(self.task_grants) >= 64:
            raise DesktopAuthorizationError("End an existing MCP task before authorizing another task.")
        lifetime = policy.lifetime_seconds(transport)
        if lifetime is None:
            raise DesktopAuthorizationError("MCP task authorization must have a bounded lifetime.")
        grant = TaskGrant(token, transport, time.monotonic() + lifetime, policy.bundled_actions)
        self.task_grants[token] = grant
        return grant

    @_locked
    def valid_session(self, token: str, transport: DesktopTransport) -> TaskGrant:
        self.policy()
        grant = self.task_grants.get(token)
        if not grant or grant.transport != transport:
            raise DesktopAuthorizationError("Desktop task authorization is missing, expired, or belongs to another session.")
        return grant

    @_locked
    def issue(
        self, window: dict, transport: DesktopTransport, desktop_session: str, policy: AuthorizationPolicy,
        *, background: bool = False, application: tuple[str, str] | None = None,
        display_topology: tuple | None = None, owner_agent_id: str | None = None,
        lease_mode: Literal["exclusive", "shared_read"] = "exclusive",
    ) -> WindowGrant:
        latest = self.policy()
        if transport in self.recently_closed:
            raise DesktopAuthorizationError("The MCP transport session closed during confirmation.")
        if policy.permission_scope != latest.permission_scope:
            raise DesktopAuthorizationError("Local desktop authorization was revoked during confirmation.")
        task = (self.valid_session(desktop_session, transport) if self.startup_policy else
                self.issue_session(desktop_session, transport, latest))
        for token, grant in tuple(self.grants.items()):
            if grant.desktop_session == desktop_session and window_identity(grant.window) == window_identity(window):
                del self.grants[token]
        if len(self.grants) >= 24:
            raise DesktopAuthorizationError("End an existing desktop session before authorizing more windows.")
        lifetime = policy.lifetime_seconds(transport)
        expires_at = None if lifetime is None else time.monotonic() + lifetime
        if self.startup_policy is not None:
            expires_at = task.expires_at
        result = WindowGrant(
            secrets.token_urlsafe(24), desktop_session, transport, window, expires_at,
            bundled_actions=policy.actions_for_window(window, background), background=background,
            application=application, owner_agent_id=owner_agent_id, lease_mode=lease_mode,
            display_topology=display_topology,
        )
        self.grants[result.token] = result
        return result

    @_locked
    def valid(self, lease: str, transport: DesktopTransport) -> WindowGrant:
        self.policy()
        grant = self.grants.get(lease)
        if not grant or grant.transport != transport:
            raise LeaseExpired("The window lease is unavailable. Call get_status and select_window for a new lease.")
        return grant

    @_locked
    def end(self, desktop_session: str, transport: DesktopTransport) -> int:
        self.policy()
        session = self.task_grants.get(desktop_session)
        if not session or session.transport != transport:
            raise DesktopAuthorizationError("Desktop task authorization is missing, expired, or belongs to another session.")
        doomed = [
            token for token, grant in self.grants.items()
            if grant.transport == transport and grant.desktop_session == desktop_session
        ]
        for token in doomed:
            del self.grants[token]
        del self.task_grants[desktop_session]
        return len(doomed)
