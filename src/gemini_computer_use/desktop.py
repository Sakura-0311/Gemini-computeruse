"""Foreground-window grants and narrowly scoped Windows input."""

import hashlib
import hmac
from contextlib import nullcontext
from functools import partial
from io import BytesIO
import math
from pathlib import Path
import os
import re
import secrets
import subprocess
import threading
import time
from urllib.parse import urlsplit
from PIL import Image

from .adapter_registry import load_adapter_selector, requires_ocr
from .application_policy import (
    eligible_full_access_window, eligible_window, load_registered_apps, pin_launch_executable, remember_application,
)
from .approval import confirm, confirm_application
from .approval_settings import ApprovalSettings
from .background_worker import BackgroundError, request_background
from .batch_control import current_batch
from .desktop_auth import (
    AUTHORIZATION_ACTIONS, MCP_ACTIONS, WINDOW_ACTIONS, AuthorizationPolicy, ClientScope, DesktopAuthorizationError,
    DesktopTransport, WindowGrant, WindowGrants, window_identity,
)
from .foreground_guard import InputTarget, input_target
from .input_devices import (
    ActionRejected, NUMPAD_KEYS, button_events, drag_events, key_sequence, parse_key, scroll_events, send_input,
    text_events, user32,
)
from .installed_apps import resolve_installed_app, validate_installed_app
from .full_access import MODE, TASK_MINUTES, FullAccess
from .local_policy import LocalPolicy, load_local_policy
from .phase_timing import timed
from .policy_loader import redact_text
from .recovery import no_visual_change_recovery
from .roi_diff import no_visual_change, point_roi
from .risk import (
    activation_key_targets_user_data, delete_key_targets_user_data, is_high_risk_delete_action, is_trash_target,
    requires_confirmation,
)
from .windows import WindowsObservationError, WindowsObserver, weak_uia_window
from .window_security import unelevated_operator
from .template_match import validate_template_path


BROWSERS = {"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe"}
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_PRIVATE_SUFFIXES = {"local", "localhost", "internal", "home", "lan", "onion", "test", "invalid", "example"}
ROUTINE_KEYS = {
    "up", "down", "left", "right", "home", "end", "page_up", "page_down", "tab",
    "shift+tab", "ctrl+home", "ctrl+end", "ctrl+left", "ctrl+right",
    "shift+left", "shift+right", "shift+up", "shift+down", "ctrl+a",
}
MCP_APPROVAL_SCOPES = {
    capability: (
        "browser" if capability.startswith("browser_") else
        "filesystem" if capability.startswith("workspace_") else
        "shell" if capability == "powershell_diagnostics" else capability
    )
    for capability in MCP_ACTIONS
}


def focus_identity(element: dict) -> tuple:
    return tuple(element.get(field) for field in ("pid", "runtime_id", "name", "automation_id", "control_type"))


def element_identity(element: dict) -> tuple:
    return (*focus_identity(element), element.get("rect"))


def action_delta(before: dict, after: dict) -> dict:
    changes = {key: before[key] != after[key] if key in before and key in after else None
               for key in ("title", "focus", "frame")}
    result = {"title": after.get("title"), "focused_element": after.get("focus"),
              "title_changed": changes["title"], "focus_changed": changes["focus"], "frame_changed": changes["frame"]}
    if not any(changes.values()):
        result["verification"] = "No change was confirmed. Inspect the result before any further action."
    return result


def confirmation_control(path: list[dict]) -> dict | None:
    return next(
        (item for item in path
         if item.get("control_type") not in {"Window", "Document", "TitleBar"}
         and requires_confirmation(item.get("name"), item.get("automation_id"))),
        None,
    )


def control_approval_scope(*labels: object) -> str | None:
    if is_high_risk_delete_action(*labels):
        return "destructive_delete"
    if requires_confirmation(*labels):
        return "sensitive_actions"
    return None


def chrome_destination(url: str) -> tuple[str, bool]:
    if not url.startswith("https://") or any(not "!" <= char <= "~" or char == "\\" for char in url):
        raise ActionRejected("Provide an HTTPS address containing no whitespace or backslashes.")
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    labels = host.split(".")
    if (len(labels) < 2 or len(host) > 253 or not all(_DNS_LABEL.fullmatch(label) for label in labels)
            or len(labels[-1]) < 2 or not labels[-1][0].isalpha() or parsed.netloc.lower() != host):
        raise ActionRejected("Provide a DNS hostname without credentials, an IP address, or a port.")
    if host == "home.arpa" or host.endswith(".home.arpa") or labels[-1] in _PRIVATE_SUFFIXES:
        raise ActionRejected("Chrome navigation requires a public HTTPS hostname.")
    homepage = url.lower() in {f"https://{host}", f"https://{host}/"}
    return (f"https://{host}/" if homepage else url), homepage


def point_pixels(png: bytes, rect: list[int], x: int, y: int) -> tuple:
    left, top, right, bottom = rect
    if not (left <= x < right and top <= y < bottom):
        raise ActionRejected("Select a coordinate inside the captured client area.")
    with Image.open(BytesIO(png)) as image:
        column = (x - left) * image.width // (right - left)
        row = (y - top) * image.height // (bottom - top)
        bounds = (max(0, column - 9), max(0, row - 9), min(image.width, column + 10), min(image.height, row + 10))
        return image.size, image.crop(bounds).tobytes()


def _capture_point(image_size: tuple[int, int], rect: list[int], x: int, y: int) -> tuple[int, int]:
    """Map a screen pixel to the native capture's own pixel space.

    Uses the same column/row scaling as point_pixels so a before/after ROI pair
    always lands on the same capture-pixel grid as the rest of this module --
    never the resized/encoded bytes image_encoding.py produces for transport,
    which would silently misalign the comparison.
    """
    left, top, right, bottom = rect
    width, height = image_size
    column = (x - left) * width // (right - left)
    row = (y - top) * height // (bottom - top)
    return column, row


# A short, cancellable wait before the "after" ROI capture. Electron, Canvas and other
# custom-drawn surfaces can take one or more frames to repaint after an input event;
# capturing immediately risks comparing two frames that are both "before the repaint",
# which would wrongly report no_visual_change for an action that did take effect.
_ROI_REPAINT_WAIT_SECONDS = 0.2
_ROI_REPAINT_POLL_SECONDS = 0.02


class Desktop:
    def __init__(self, observer: WindowsObserver, stopped, cancelled, policy_path: Path, *, paused=None,
                 control_target=None, verify_client=None, full_access: FullAccess | None = None,
                 approval_settings: ApprovalSettings = ApprovalSettings()):
        self.observer = observer
        self.stopped = stopped
        self.paused = paused
        self.cancelled = cancelled
        self.control_target = control_target
        self.verify_client = verify_client
        self.full_access = full_access
        self.approval_settings = approval_settings
        self.authorizations = WindowGrants(policy_path, startup_policy=AuthorizationPolicy(
            mode="duration", minutes=TASK_MINUTES,
            bundled_actions=frozenset({*WINDOW_ACTIONS, *(name for name in MCP_ACTIONS if name.startswith("browser_"))}),
        ) if full_access is not None else None)
        self.application_policy_path = policy_path.with_name("desktop-applications.json")
        self.local_policy_path = policy_path.with_name("policy.json")
        self.application_revision = ""
        self.always_allow_apps: dict[str, str] = {}
        self.private_worker_window = None
        self._request = threading.local()
        self._approval_lock = threading.Lock()
        self.reference_key = secrets.token_bytes(32)
        self.hub = None

    @property
    def transport(self) -> DesktopTransport:
        return getattr(self._request, "transport", None)

    @transport.setter
    def transport(self, value: DesktopTransport) -> None:
        self._request.transport = value

    @property
    def session_key(self) -> str:
        return getattr(self._request, "session_key", "local")

    @session_key.setter
    def session_key(self, value: str) -> None:
        self._request.session_key = value

    @property
    def agent_id(self) -> str | None:
        return getattr(self._request, "agent_id", None)

    @agent_id.setter
    def agent_id(self, value: str | None) -> None:
        self._request.agent_id = value

    def _caller_identity(self) -> tuple[str, str]:
        skey = self.session_key or "local"
        aid = self.agent_id
        if not aid:
            aid = self.hub.resolve_agent_id(skey) if self.hub is not None else "local"
        return aid, skey

    def _check_window_lease_conflict(self, hwnd: int, lease_mode: str, owner_agent_id: str) -> None:
        now = time.monotonic()
        with self.authorizations.lock:
            for grant in self.authorizations.grants.values():
                if grant.window.get("hwnd") != hwnd:
                    continue
                if grant.expires_at is not None and now >= grant.expires_at:
                    continue
                other_owner = grant.owner_agent_id or "local"
                if other_owner == owner_agent_id:
                    continue
                if lease_mode == "exclusive" or grant.lease_mode == "exclusive":
                    raise ActionRejected(
                        f"Window {hwnd} is currently locked ({grant.lease_mode}) by agent '{other_owner}'.",
                        code="LOCK_HELD",
                    )

    def _require_writable_grant(self, lease: str, *, window: dict | None = None) -> WindowGrant | None:
        if window is None:
            grant = self._grant(lease)
        else:
            with self.authorizations.lock:
                grant = self.authorizations.grants.get(lease)
        if grant is not None and getattr(grant, "lease_mode", "exclusive") == "shared_read":
            raise ActionRejected(
                "Read-only shared window leases cannot perform foreground or mutating actions.",
                code="LOCK_HELD",
            )
        target_window = (getattr(grant, "window", None) if grant is not None else None) or window
        if isinstance(target_window, dict) and target_window.get("hwnd") is not None:
            caller_id, _ = self._caller_identity()
            self._check_window_lease_conflict(target_window["hwnd"], "exclusive", caller_id)
        return grant

    def _require_foreground_input_lock(self, lease: str | None = None, *, window: dict | None = None) -> None:
        if lease is not None:
            self._require_writable_grant(lease, window=window)
        if self.hub is None:
            return
        caller_id, skey = self._caller_identity()
        outcome = self.hub.try_acquire_lock(
            resource="foreground_input",
            agent_id=caller_id,
            session_key=skey,
            ttl_s=15,
            implicit=True,
        )
        if not outcome.get("ok"):
            code = "emergency_stop" if outcome.get("error_code") == "EMERGENCY_STOP" else "LOCK_HELD"
            raise ActionRejected(
                str(outcome.get("reason") or "Foreground input lock is held by another agent."),
                code=code,
            )

    @property
    def used_high_risk_approval(self) -> bool:
        return getattr(self._request, "high_risk_approval", False)

    @used_high_risk_approval.setter
    def used_high_risk_approval(self, value: bool) -> None:
        self._request.high_risk_approval = value

    def require_running(self) -> None:
        batch = current_batch.get()
        if batch is not None:
            batch.check()
        if self.full_access is not None and self.transport != self.full_access.principal():
            raise DesktopAuthorizationError("The request must belong to the active full-access instance.")
        if self.verify_client is not None and isinstance(self.transport, ClientScope):
            self.verify_client(self.transport)
        if self.stopped.is_set():
            raise ActionRejected("Emergency stop is active. Restart V2 locally to resume.", code="emergency_stop")
        if self.paused is not None and self.paused.is_set():
            raise ActionRejected(
                "Computer control is paused. Resume it in the local Gemini MCP console.", code="control_paused",
            )
        if self.cancelled.is_set():
            raise ActionRejected("The calling client cancelled the operation.", code="operation_cancelled")
        if not self.observer.is_interactive():
            raise ActionRejected("The Windows input desktop is unavailable.", code="desktop_unavailable")
        if self.full_access is not None:
            return
        with self.authorizations.lock:
            revision, applications = load_registered_apps(self.application_policy_path)
            if any(applications.get(path) != digest for path, digest in self.always_allow_apps.items()):
                self.authorizations.grants.clear()
                self.authorizations.task_grants.clear()
            self.application_revision = revision
            self.always_allow_apps = applications

    def _approval_interrupted(self) -> bool:
        batch = current_batch.get()
        return self.stopped.is_set() or self.cancelled.is_set() or (batch is not None and not batch.remaining())

    def require_scope(self, scope: str) -> None:
        settings = self.approval_settings
        if settings.scope_only and scope not in settings.scopes:
            raise ActionRejected(
                f"Select '{scope}' in the Gemini MCP console and restart the service.",
                code="scope_not_granted",
            )

    def invalidate_observations(self) -> None:
        """Discard screenshots when entering the worker after a local pause."""
        with self.authorizations.lock:
            for grant in self.authorizations.grants.values():
                grant.observation = None
                grant.semantic_observation = None
                grant.uia_snapshot = None

    @timed("policy_ms")
    def approve(self, action: str, target: str, details: str, risk: str = "L2", *,
                scope: str = "window_grants") -> None:
        self.require_scope(scope)
        batch = current_batch.get()
        if batch is not None and risk == "L3":
            raise ActionRejected("Run this high-risk action individually.", code="batch_high_risk")
        if self.approval_settings.scope_only:
            self.require_running()
            if risk == "L3":
                self.used_high_risk_approval = True
            return
        while not self._approval_lock.acquire(timeout=0.05):
            self.require_running()
        try:
            self.require_running()
            if risk == "L3":
                self.used_high_risk_approval = True
            with batch.approval_window() if batch is not None else nullcontext():
                timeout = min(25, max(1, math.ceil(batch.remaining()))) if batch is not None else 25
                approved = confirm(action, target, details, risk, timeout, self._approval_interrupted)
            self.require_running()
        finally:
            self._approval_lock.release()
        if not approved:
            raise ActionRejected("Local confirmation was denied, unavailable or timed out.", code="approval_unavailable")

    @timed("policy_ms")
    def _approve_application(self, action: str, target: str, details: str, risk: str = "L2", *,
                             scope: str = "window_grants") -> str:
        self.require_scope(scope)
        if self.approval_settings.scope_only:
            self.require_running()
            if risk == "L3":
                self.used_high_risk_approval = True
            return "once"
        while not self._approval_lock.acquire(timeout=0.05):
            self.require_running()
        try:
            self.require_running()
            if risk == "L3":
                self.used_high_risk_approval = True
            decision = confirm_application(action, target, details, risk, 25, self._approval_interrupted)
            self.require_running()
        finally:
            self._approval_lock.release()
        if decision not in {"once", "remember"}:
            raise ActionRejected("Local application approval was denied, unavailable or timed out.", code="approval_unavailable")
        return decision

    def _window_app(self, window: dict | None, *, fingerprint: bool = True) -> tuple[str, str] | None:
        if not window or not window.get("process_started") or window["pid"] == os.getpid():
            return None
        if self.full_access is not None:
            if window["hwnd"] == self.full_access.console_hwnd or not eligible_full_access_window(window):
                return None
        elif not eligible_window(window):
            return None
        try:
            if self.private_worker_window is not None and self.private_worker_window(window["pid"]):
                return None
            return self.observer.application_identity(window, fingerprint=fingerprint)
        except OSError:
            return None

    def _app_remembered(self, application: tuple[str, str]) -> bool:
        path, fingerprint = application
        return self.always_allow_apps.get(os.path.normcase(path)) == fingerprint

    def local_policy(self):
        return LocalPolicy(mode=MODE) if self.full_access is not None else load_local_policy(self.local_policy_path)

    def begin_session(self) -> dict:
        self.require_running()
        if self.full_access is None:
            raise ActionRejected("This tool requires the local full-access instance.")
        session = secrets.token_urlsafe(24)
        with self.authorizations.lock:
            self.require_running()
            policy = self.authorizations.policy()
            grant = self.authorizations.issue_session(session, self.transport, policy)
        return {"desktop_session": grant.token, "expires_in": TASK_MINUTES * 60}

    def _full_task(self, desktop_session: str | None):
        if desktop_session is None:
            raise ActionRejected("Start a full-access task and supply its desktop_session.", code="task_required")
        return self.authorizations.valid_session(desktop_session, self.transport)

    def _display_topology(self) -> tuple:
        screen = self.observer.screen_state(include_dpi=True)
        displays = screen["displays"]
        if not screen["interactive"] or not displays or any(
            not display.get("dpi_x") or not display.get("dpi_y") for display in displays
        ):
            raise WindowsObservationError("displays_unavailable", "Windows could not verify the display layout.")
        return tuple((display["device"], tuple(display["rect"]), tuple(display["work_rect"]),
                      display["primary"], display.get("dpi_x"), display.get("dpi_y")) for display in displays)

    def adapter_uses_ocr(self, lease: str) -> bool:
        grant = self._grant(lease)
        if self.full_access is not None:
            return False
        return requires_ocr(self.application_policy_path.with_name("adapter_registry.json"),
                            grant.application, grant.window["class_name"])

    def uia_snapshot(self, lease: str, metadata: dict, delta_base: str | None) -> None:
        state = metadata.get("accessibility")
        if not state or metadata.get("foreground") is False:
            return
        grant = self._grant(lease)
        previous = grant.uia_snapshot
        snapshot = secrets.token_urlsafe(16)
        elements = {
            tuple(element["runtime_id"]): {key: value for key, value in element.items() if key != "element_ref"}
            for element in state["elements"] if element.get("runtime_id")
        }
        grant.uia_snapshot = (snapshot, elements)
        metadata["uia_snapshot"] = snapshot
        if delta_base is not None:
            if previous is None or previous[0] != delta_base:
                metadata["uia_delta"] = {"status": "base_unavailable"}
            else:
                original = previous[1]
                metadata["uia_delta"] = {
                    "status": "ok",
                    "added": [element["runtime_id"] for key, element in elements.items() if key not in original],
                    "removed": [element["runtime_id"] for key, element in original.items() if key not in elements],
                    "changed": [element["runtime_id"] for key, element in elements.items()
                                if key in original and original[key] != element],
                    # Kept for callers wired to the v1.4 field names.
                    "missing": [element["runtime_id"] for key, element in original.items() if key not in elements],
                }

    def _auto_app(self, window, application) -> bool:
        return (application is not None and self._app_remembered(application)
                and window["process"].casefold() in self.local_policy().auto_approve_processes)

    def _remember_app(self, application: tuple[str, str], revision: str) -> None:
        try:
            remember_application(self.application_policy_path, application, previous_revision=revision)
        except (OSError, ValueError) as error:
            raise ActionRejected("The local remembered application list could not be updated.") from error
        self.require_running()

    def _reference(self, window: dict) -> str:
        scope = self.transport
        if isinstance(scope, ClientScope):
            scope = (scope.label, scope.generation)
        key = repr((scope, window_identity(window))).encode()
        return hmac.new(self.reference_key, key, hashlib.sha256).hexdigest()[:32]

    def list_windows(self, desktop_session: str | None = None) -> dict:
        self.require_running()
        self.require_scope("window_grants")
        full_task = self._full_task(desktop_session) if self.full_access is not None and desktop_session else None
        policy = self.authorizations.policy()
        if desktop_session is not None:
            self.authorizations.select_session(desktop_session, self.transport)
        task_apps = set().union(*(
            grant.application_approvals for grant in self.authorizations.task_grants.values()
            if grant.transport == self.transport
            and (grant.token == desktop_session or (desktop_session is None and isinstance(self.transport, str)))
        ))
        full_scope = any(
            grant.transport == self.transport
            and (grant.token == desktop_session or (desktop_session is None and isinstance(self.transport, str)))
            and policy.permission_mode == "full"
            for grant in self.authorizations.task_grants.values()
        )
        approved = {
            window_identity(grant.window): grant for grant in self.authorizations.grants.values()
            if grant.transport == self.transport and (
                grant.desktop_session == desktop_session or (desktop_session is None and isinstance(self.transport, str))
            )
        }
        foreground = self.observer.foreground_window()
        windows = []
        candidates = {}
        for window in self.observer.list_windows():
            application = self._window_app(window, fingerprint=False)
            if application is not None:
                candidates[window["hwnd"]] = (window, application)
        trusted_paths = {os.path.normcase(path) for path, _ in task_apps} | self.always_allow_apps.keys()
        for window, application in candidates.values():
            identity = window_identity(window)
            item = {
                "window": self._reference(window), "process": window["process"],
                "foreground": bool(foreground and window_identity(foreground) == identity),
                "minimized": window.get("minimized", False),
            }
            owner, _ = candidates.get(window.get("owner_hwnd"), (None, None))
            if owner and owner["pid"] == window["pid"] and owner["process_started"] == window["process_started"]:
                item["owner_window"] = self._reference(owner)
            if identity in approved and self._window_app(window) == approved[identity].application:
                item["title"] = window["title"]
                item["authorized"] = True
                item["background"] = approved[identity].background
            elif full_task is not None:
                item.update(title=window["title"], authorized=False, available_under_full_scope=True)
            elif full_scope and os.path.normcase(application[0]) in trusted_paths and (
                (verified := self._window_app(window)) is not None
                and (verified in task_apps or self._app_remembered(verified))
            ):
                item["title"] = window["title"]
                item["authorized"] = False
                item["available_under_full_scope"] = True
            windows.append(item)
        return {"windows": windows}

    def select(self, desktop_session: str | None = None, background: bool = False, lease_mode: str = "exclusive") -> dict:
        return self._authorize(
            self.observer.foreground_window(), desktop_session, foreground=True, focus=False,
            background=background, lease_mode=lease_mode,
        )

    def select_window(
        self, reference: str, desktop_session: str | None, focus: bool | None, background: bool = False,
        lease_mode: str = "exclusive",
    ) -> dict:
        self.require_running()
        self.require_scope("window_grants")
        for window in self.observer.list_windows():
            if hmac.compare_digest(self._reference(window).encode(), reference.encode()):
                return self._authorize(
                    window, desktop_session, foreground=False,
                    focus=not background if focus is None else focus, background=background,
                    lease_mode=lease_mode,
                )
        raise ActionRejected("Window is unavailable. List windows again or select the foreground window.", code="window_unavailable")

    def _authorize(
        self, window: dict | None, desktop_session: str | None, *, foreground: bool, focus: bool, background: bool,
        lease_mode: str = "exclusive",
    ) -> dict:
        self.require_running()
        self.require_scope("window_grants")
        if lease_mode not in {"exclusive", "shared_read"}:
            raise ActionRejected("Unsupported window lease_mode.")
        if lease_mode == "shared_read" and (not background or focus):
            raise ActionRejected("lease_mode='shared_read' requires background=True and focus=False.", code="LOCK_HELD")
        full_task = self._full_task(desktop_session) if self.full_access is not None else None
        topology = self._display_topology() if full_task is not None else None
        application = self._window_app(window)
        if application is None:
            raise ActionRejected("The target is unavailable or cannot be controlled.", code="window_unavailable")
        caller_id, _ = self._caller_identity()
        self._check_window_lease_conflict(window["hwnd"], lease_mode, caller_id)
        if focus:
            self._require_foreground_input_lock()
        if self.control_target is not None:
            self.control_target(window["process"])
        revision = self.application_revision
        session = self.authorizations.select_session(desktop_session, self.transport)
        policy = self.authorizations.policy()
        active_task = self.authorizations.task_grants.get(session)
        local = self.local_policy()
        auto_select = not background and policy.permission_mode != "full" and self._auto_app(window, application)
        same_task_window = bool(
            local.session_grant_for_unknown_process and not background and policy.permission_mode != "full"
            and active_task and active_task.transport == self.transport
            and any(grant.desktop_session == session and grant.transport == self.transport and not grant.background
                    and grant.application == application and window_identity(grant.window) == window_identity(window)
                    for grant in self.authorizations.grants.values())
        )
        app_approved = self._app_remembered(application) or (
            active_task is not None and application in active_task.application_approvals
        )
        full_task_already_approved = bool(
            policy.permission_mode == "full"
            and active_task
            and active_task.transport == self.transport
            and active_task.bundled_actions.issuperset(AUTHORIZATION_ACTIONS)
        )
        lifetime = policy.lifetime_seconds(self.transport)
        if full_task is not None:
            lifetime = max(0, int(full_task.expires_at - time.monotonic()))
        if policy.mode == "session":
            duration = "本次桌面控制会话"
            if lifetime is not None:
                duration += f"，最长 {lifetime // 60} 分钟"
        else:
            duration = f"{policy.minutes} 分钟"
        scope = (
            "本任务内已批准应用的窗口（含前台和后台）" if policy.permission_mode == "full" else
            "仅此窗口，含后台读取和控件操作" if background else "仅此窗口，前台操作"
        )
        bundled = policy.actions_for_window(window, background)
        included = "、".join(label for action, label in AUTHORIZATION_ACTIONS.items()
                             if action in policy.bundled_actions)
        decision = "once"
        if full_task is None and (not full_task_already_approved or not app_approved) and not (auto_select or same_task_window):
            if policy.permission_mode == "full":
                included = "所有可配置操作，按应用授权。识别到删除用户数据时逐次确认"
            action = "授权桌面窗口" + ("并切换到前台" if focus else "")
            target = window["title"] or window["process"]
            details = f"{application[0]} · {scope} · {duration} · 本任务一并批准：{included or '无'}。"
            risk = "L3" if policy.permission_mode == "full" else "L2"
            if app_approved:
                self.approve(action, target, details, risk)
            else:
                decision = self._approve_application(action, target, details, risk)
        selected = self.observer.foreground_window() if foreground else self.observer.window_info(window["hwnd"])
        if not selected or window_identity(selected) != window_identity(window) or selected["title"] != window["title"]:
            raise ActionRejected("The selected window changed during confirmation. Select it again.")
        self.require_running()
        if revision != self.application_revision or self._window_app(selected) != application:
            raise ActionRejected("The local application approval changed. Select the window again.")
        if decision == "remember":
            self._remember_app(application, revision)
        if topology is not None and topology != self._display_topology():
            raise WindowsObservationError("display_topology_changed", "The display layout changed. Select the window again.")
        self._check_window_lease_conflict(selected["hwnd"], lease_mode, caller_id)
        if focus:
            self._require_foreground_input_lock()
        if full_task is not None:
            if focus:
                self.observer.focus_window(selected["hwnd"], expected=selected)
            active = self.observer.foreground_window()
            if active and window_identity(active) == window_identity(selected):
                self.observer.reject_protected_focus(selected["hwnd"])
        binding = {"display_topology": topology} if topology is not None else {}
        grant = self.authorizations.issue(selected, self.transport, session, policy, background=background,
                                          application=application, owner_agent_id=caller_id,
                                          lease_mode=lease_mode, **binding)
        task = self.authorizations.valid_session(session, self.transport)
        if len(task.application_approvals) < 24:
            task.application_approvals.add(application)
        if focus and full_task is None:
            self.observer.focus_window(selected["hwnd"], expected=selected)
        active = self.observer.foreground_window()
        is_foreground = bool(active and window_identity(active) == window_identity(selected))
        return {
            "lease": grant.token, "desktop_session": session, "title": selected["title"], "process": selected["process"],
            "authorization": policy.mode, "expires_in": lifetime,
            "background": grant.background, "lease_mode": grant.lease_mode,
            "bundled_actions": sorted(grant.bundled_actions),
            "task_actions": sorted(policy.bundled_actions),
            "foreground": is_foreground,
            **({"activation": "focused" if is_foreground else "foreground_activation_failed"} if focus else {}),
        }

    def authorize_mcp_action(
        self, desktop_session: str | None, capability: str, action: str, target: str, details: str,
        *, always_confirm: bool = False, scoped_to: tuple[str, ...] | None = None, approval=None,
        on_task_created=None,
    ) -> str:
        """Authorize a shared MCP task scope and apply the configured action policy."""
        if capability not in MCP_ACTIONS:
            raise ActionRejected("The requested MCP authorization category is unsupported.")
        scope = MCP_APPROVAL_SCOPES[capability]
        if scoped_to is not None and not always_confirm:
            details += "。同一任务下完全相同的参数可在五分钟内复用本次批准"
        self.require_running()
        self.require_scope(scope)
        approve = self.approve if approval is None else approval
        if approval is None and self.approval_settings.scope_only:
            approve = partial(self.approve, scope=scope)
        if self.full_access is not None:
            task = self._full_task(desktop_session)
            if capability not in task.bundled_actions:
                raise ActionRejected("This capability is unavailable in full-access Phase 1.")
            if always_confirm or scoped_to is not None:
                approve(action, target, details)
                self.require_running()
                self._full_task(desktop_session)
            return task.token
        policy = self.authorizations.policy()
        session = self.existing_mcp_task(desktop_session)

        if session is not None:
            task = self.authorizations.valid_session(session, self.transport)
            if not always_confirm and (capability in task.bundled_actions if scoped_to is None
                                       else task.allows_scope(capability, scoped_to)):
                return session
            approve(action, target, details)
            task = self.authorizations.valid_session(session, self.transport)
            if scoped_to is not None and not always_confirm:
                task.remember_scope(capability, scoped_to)
            return session

        session = secrets.token_urlsafe(24)
        included = "、".join(
            label for name, label in AUTHORIZATION_ACTIONS.items() if name in policy.bundled_actions
        )
        lifetime = policy.lifetime_seconds(self.transport)
        if policy.permission_mode == "full":
            included = "所有可配置的桌面、浏览器和文件操作；仅删除用户数据时逐次确认"
            if scoped_to is not None:
                included = "所有可配置的常规操作；单独绑定参数的操作须按各自的授权范围确认"
        confirmation = (
            f"本次操作：{action} · {details}。"
            f"同时为此 MCP 任务授权：{included or '无'}。"
            f"授权最长 {lifetime // 60} 分钟，到期或调用 end_desktop_session 后失效。"
        )
        approve(
            "首次授权 MCP 任务并" + action, target, confirmation,
            risk="L3" if policy.permission_mode == "full" else "L2",
        )
        task = self.authorizations.issue_session(session, self.transport, policy)
        if on_task_created is not None:
            on_task_created(session)
        if scoped_to is not None and not always_confirm:
            task.remember_scope(capability, scoped_to)
        return session

    def auto_authorize_mcp_action(
        self, desktop_session: str | None, capability: str, *, on_task_created=None,
    ) -> str:
        """Issue or reuse the MCP task scope for one action a local policy already allowed.

        Callers must decide that the prompt-free switch applies; this path never asks the owner.
        """
        if capability not in MCP_ACTIONS:
            raise ActionRejected("The requested MCP authorization category is unsupported.")
        self.require_running()
        self.require_scope(MCP_APPROVAL_SCOPES[capability])
        policy = self.authorizations.policy()
        session = self.existing_mcp_task(desktop_session)
        if session is not None:
            task = self.authorizations.valid_session(session, self.transport)
            if capability in task.bundled_actions:
                return session
            raise ActionRejected(
                "The current task scope does not include this action.", code="auto_approval_unavailable",
            )
        if capability not in policy.bundled_actions:
            raise ActionRejected(
                "The local authorization settings do not include this action.", code="auto_approval_unavailable",
            )
        session = secrets.token_urlsafe(24)
        self.authorizations.issue_session(session, self.transport, policy)
        if on_task_created is not None:
            on_task_created(session)
        return session

    def existing_mcp_task(self, desktop_session: str | None) -> str | None:
        if desktop_session is not None or not isinstance(self.transport, str):
            return desktop_session
        with self.authorizations.lock:
            selected = self.authorizations.select_session(None, self.transport)
            return selected if selected in self.authorizations.task_grants else None

    def end_session(self, desktop_session: str) -> dict:
        return {"revoked_windows": self.authorizations.end(desktop_session, self.transport)}

    @timed("policy_ms")
    def _grant(self, lease: str) -> WindowGrant:
        self.require_running()
        self.require_scope("window_grants")
        grant = self.authorizations.valid(lease, self.transport)
        if grant.display_topology is not None and grant.display_topology != self._display_topology():
            with self.authorizations.lock:
                self.authorizations.grants.pop(lease, None)
            raise WindowsObservationError("display_topology_changed", "The display layout changed. Select the window again.")
        current = self.observer.window_info(grant.window["hwnd"])
        if not current or window_identity(current) != window_identity(grant.window):
            if self.full_access is not None:
                with self.authorizations.lock:
                    self.authorizations.grants.pop(lease, None)
            raise WindowsObservationError("window_unavailable", "The approved window closed or changed. Use list_windows.")
        if self._window_app(current) != grant.application or grant.application is None:
            if self.full_access is not None:
                with self.authorizations.lock:
                    self.authorizations.grants.pop(lease, None)
            raise ActionRejected("The local application or its approval changed. Select the window again.")
        if self.control_target is not None:
            self.control_target(grant.window["process"])
        return grant

    @timed("policy_ms")
    def _approve_window_action(
        self, lease: str, capability: str, window: dict, action: str, details: str,
        *, high_risk_scope: str | None = None,
    ) -> None:
        if high_risk_scope is not None:
            self.approve("确认敏感操作", window["title"] or window["process"], f"{action} · {details}", risk="L3",
                         scope=high_risk_scope)
        elif capability not in self._grant(lease).bundled_actions:
            self.approve(action, window["title"] or window["process"], details)

    def _background_window(self, lease: str, expected_title: str | None = None) -> dict:
        grant = self._grant(lease)
        if not grant.background:
            raise ActionRejected(
                "Select this window again with background=true and approve access locally.",
                code="background_authorization_required",
            )
        window = self.observer.window_info(grant.window["hwnd"])
        if not window or window_identity(window) != window_identity(grant.window):
            raise ActionRejected("The authorized window has closed or changed identity.", code="window_unavailable")
        if window.get("minimized"):
            raise ActionRejected("Restore the authorized window locally before background control.", code="window_minimized")
        if expected_title is not None and window["title"] != expected_title:
            raise ActionRejected("The background window title changed. Inspect it again.", code="window_changed")
        return window

    @timed("uia_ms")
    def inspect_background(self, lease: str, max_nodes: int, max_depth: int, include_offscreen: bool = False) -> dict:
        window = self._background_window(lease)

        def check() -> None:
            self._background_window(lease, window["title"])

        result = request_background(
            "inspect", {"window": window, "max_nodes": max_nodes, "max_depth": max_depth,
                        "include_offscreen": include_offscreen, "service_pid": os.getpid()}, check,
        )
        return {**result, "window": self._background_window(lease, window["title"])}

    def control_background(self, lease: str, runtime_id: list[int], kind: str, args: dict) -> dict:
        self._require_writable_grant(lease)
        window = self._background_window(lease)

        def check() -> None:
            self._background_window(lease, window["title"])

        target = {"window": window, "runtime_id": runtime_id, "kind": kind, "service_pid": os.getpid()}
        control = request_background("describe", target, check)
        name = control.get("name") or control.get("automation_id") or "未命名控件"
        if kind in ("invoke", "toggle", "expand_collapse"):
            action = {
                "invoke": "后台触发控件", "toggle": "后台切换控件状态",
                "expand_collapse": "后台展开控件" if args.get("state") == "expanded" else "后台折叠控件",
            }[kind]
            high_risk_scope = control_approval_scope(name, control.get("automation_id"))
            if high_risk_scope == "sensitive_actions" and not self.approval_settings.scope_only:
                high_risk_scope = None
            self._approve_window_action(lease, "background_invoke", window, action, name,
                                        high_risk_scope=high_risk_scope)
        elif kind == "set_value":
            text = args["text"].replace("\r\n", "\n")
            if any(char != "\n" and not char.isprintable() for char in text):
                raise ActionRejected("Background text must be printable and may contain line breaks.")
            args = {"text": text}
            self._approve_window_action(
                lease, "background_edit", window, "后台替换控件内容", f"{name} · {text or '清空'}",
                high_risk_scope="destructive_delete" if not text and control.get("has_value", True) else None,
            )
        elif kind == "scroll":
            self._approve_window_action(lease, "scroll", window, "后台滚动", name)
        check()

        def check_authorization() -> None:
            self._grant(lease)

        return request_background("perform", {**target, "expected": control, "args": args}, check_authorization)

    def focus(self, lease: str) -> dict:
        self._require_foreground_input_lock(lease)
        grant = self._grant(lease)
        target = self.observer.window_info(grant.window["hwnd"])
        if not target or window_identity(target) != window_identity(grant.window):
            raise WindowsObservationError("window_unavailable", "The approved window closed or changed. Use list_windows.")
        grant.observation = None
        if not self.observer.focus_window(target["hwnd"], expected=target):
            raise WindowsObservationError(
                "foreground_activation_failed", "Windows did not focus the approved window. Bring it forward locally.",
            )
        current = self.current(lease)
        return {"foreground": True, "title": current["title"], "process": current["process"]}

    def current(self, lease: str) -> dict:
        grant = self._grant(lease)
        window = self.observer.foreground_window()
        if not window or window_identity(window) != window_identity(grant.window):
            if self.full_access is not None:
                grant.observation = grant.semantic_observation = grant.uia_snapshot = None
            target = self.observer.window_info(grant.window["hwnd"])
            if not target or window_identity(target) != window_identity(grant.window):
                raise WindowsObservationError("window_unavailable", "The approved window closed or changed. Use list_windows.")
            if target.get("minimized"):
                raise WindowsObservationError("window_minimized", "The approved window is minimized. Restore and observe it again.")
            raise WindowsObservationError(
                "foreground_changed", "The approved window is in the background. Use focus_window and observe again before sending input.",
            )
        if self.full_access is not None:
            try:
                self.observer.reject_protected_focus(window["hwnd"])
            except WindowsObservationError:
                grant.observation = grant.semantic_observation = grant.uia_snapshot = None
                raise
        return window

    def _same_target(self, lease: str, before: dict) -> dict:
        after = self.current(lease)
        self._same_geometry(before, after)
        if before["title"] != after["title"]:
            raise ActionRejected("The window title changed before input. Observe the new state again.", code="window_changed")
        return after

    def delta_state(self, lease: str) -> dict:
        grant = self._grant(lease)
        window = self.observer.window_info(grant.window["hwnd"])
        if not window or window_identity(window) != window_identity(grant.window):
            return {}
        result = {"title": window["title"]}
        if window.get("minimized"):
            return result
        try:
            active = self.observer.foreground_window()
            if active and window_identity(active) == window_identity(window):
                focus = self.observer.focused_element(window["hwnd"])
                result["focus"] = None
                if focus and not focus.get("password"):
                    result["focus"] = {key: focus[key] for key in ("runtime_id", "name", "control_type") if key in focus}
                image, _ = self.observer.screenshot(window["hwnd"])
            elif grant.background:
                image, _ = self.observer.screenshot_background(window["hwnd"])
            else:
                return result
            self._grant(lease)
            current = self.observer.window_info(window["hwnd"])
            if current and window_identity(window) == window_identity(current):
                result["frame"] = hashlib.sha256(image).digest()
        except (ActionRejected, DesktopAuthorizationError, WindowsObservationError, OSError):
            pass
        return result

    def with_delta(self, lease: str, action, *args) -> dict:
        try:
            before = self.delta_state(lease)
        except (ActionRejected, DesktopAuthorizationError, WindowsObservationError, OSError):
            before = {}
        result = action(lease, *args)
        time.sleep(0.15)
        try:
            after = self.delta_state(lease)
        except (ActionRejected, DesktopAuthorizationError, WindowsObservationError, OSError):
            after = {}
        return {**result, "delta": action_delta(before, after)}

    def with_receipt(self, lease, action, args, mode, settle_ms, region) -> dict:
        before = self.current(lease)
        previous = self._read_receipt(lease, before, "summary", None) if mode == "uia_delta" else None
        result = action(lease, *args)
        if mode == "none" or result.get("failed_index") is not None:
            return result
        time.sleep(settle_ms / 1000)
        receipt = self._read_receipt(lease, before, mode, region)
        if previous is not None and receipt["status"] == previous["status"] == "ok":
            receipt["changed"] = [key for key in ("title", "focused_element", "document_text_head")
                                  if receipt.get(key) != previous.get(key)]
        return {**result, "post_observation": receipt}

    def _read_receipt(self, lease, before, mode, region) -> dict:
        try:
            window = self.current(lease)
            self._same_geometry(before, window)
            if mode == "ocr_region":
                result = self.ocr(lease, region)
                return {"status": "ok", "title": redact_text(window["title"]), "foreground": True,
                        "ocr_words": result["words"], "coordinate_space": result["coordinate_space"]}
            focus = self.observer.focused_element(window["hwnd"], readback=True)
            self._same_target(lease, window)
            result = {"status": "ok", "title": redact_text(window["title"]), "foreground": True}
            if focus and not focus.get("password"):
                result["focused_element"] = {"name": redact_text(focus.get("name") or "")[:160],
                                             "control_type": focus.get("control_type")}
                if focus.get("control_type") == "Document" and focus.get("readback"):
                    result["document_text_head"] = redact_text(focus["readback"])[:160]
            return result
        except (ActionRejected, DesktopAuthorizationError, WindowsObservationError, OSError) as error:
            return {"status": "unavailable", "code": getattr(error, "code", None) or "observation_unavailable"}

    def screenshot(self, lease: str, allow_background: bool = False) -> tuple[bytes, dict]:
        try:
            window = self.current(lease)
        except WindowsObservationError as error:
            if not allow_background or error.code != "foreground_changed":
                raise
            window = self._background_window(lease)
            self._grant(lease).observation = None
            png, metadata = self.observer.screenshot_background(window["hwnd"])
            after = self._background_window(lease, window["title"])
            self._same_geometry(window, after)
            return png, {**metadata, "observation": None, "foreground": False, "input_ready": False}
        png, metadata = self.observer.screenshot(window["hwnd"])
        after = self.current(lease)
        if window["rect"] != after["rect"] or window.get("dpi") != after.get("dpi") or window["title"] != after["title"]:
            raise ActionRejected("The window moved during capture. Capture a new observation.", code="stale_observation")
        snapshot = secrets.token_urlsafe(18)
        self._grant(lease).observation = {
            "id": snapshot, "time": time.monotonic(), "window": after,
            "image": png, "rect": metadata["rect"], "scope": metadata.get("scope"), "metadata": metadata,
        }
        return png, {"observation": snapshot, **metadata, "foreground": True, "input_ready": True}

    def inspect(self, lease: str, maximum: int = 100, depth: int = 8, include_offscreen: bool = False) -> dict:
        window = self.current(lease)
        tree = self.observer.inspect_ui(
            window["hwnd"], max_nodes=maximum, max_depth=depth,
            include_offscreen=include_offscreen, cancelled=self.require_running,
        )
        self.current(lease)
        return tree

    def inspect_state(self, lease: str, maximum: int = 120, depth: int = 12, include_offscreen: bool = False) -> dict:
        window = self.current(lease)
        result = self.observer.inspect_state(
            window["hwnd"], max_nodes=maximum, max_depth=depth,
            include_offscreen=include_offscreen, cancelled=self.require_running,
        )
        self._same_target(lease, window)
        return {"window": window, **result}

    def observe_window(
        self, lease: str, include_screenshot: bool = True, include_text: bool = True, allow_background: bool = False,
        max_depth: int | None = None, include_offscreen: bool = False, max_nodes: int | None = None,
    ) -> tuple[bytes | None, dict]:
        if not include_screenshot and not include_text:
            raise WindowsObservationError("invalid_observation", "Request a screenshot, accessibility state, or both.")
        if not include_text:
            return self.screenshot(lease, allow_background)
        try:
            window = self.current(lease)
        except WindowsObservationError as error:
            if not allow_background or error.code != "foreground_changed":
                raise
            depth = 10 if max_depth is None else max_depth
            if not include_screenshot:
                return None, {"accessibility": self.inspect_background(lease, max_nodes or 100, depth, include_offscreen)}
            try:
                state = self.inspect_background(lease, max_nodes or 100, depth, include_offscreen)
                details = {"accessibility": state}
            except BackgroundError as unavailable:
                details = {
                    "accessibility": None,
                    "accessibility_error": {"code": unavailable.code, "message": str(unavailable)},
                }
            image, metadata = self.screenshot(lease, allow_background)
            if state_window := (details["accessibility"] or {}).get("window"):
                self._background_window(lease, state_window["title"])
            return image, {**metadata, **details}
        try:
            state = self.inspect_state(lease, maximum=max_nodes or 120, depth=12 if max_depth is None else max_depth,
                                       include_offscreen=include_offscreen)
        except WindowsObservationError as error:
            if not include_screenshot or error.code not in {"uia_timeout", "uia_unavailable"}:
                raise
            self._same_target(lease, window)
            image, metadata = self.screenshot(lease)
            return image, {**metadata, "accessibility": None, "accessibility_error": {"code": error.code, "message": str(error)}}
        refs = {}
        annotated = []
        for element in state["elements"]:
            if (len(refs) < 48 and element.get("runtime_id") and element.get("enabled")
                    and not element.get("offscreen") and not element.get("password")):
                ref = "e_" + secrets.token_urlsafe(12)
                refs[ref] = element
                element = {**element, "element_ref": ref}
            annotated.append(element)
        state = {**state, "elements": annotated}
        if not include_screenshot:
            self._same_target(lease, window)
            self._grant(lease).semantic_observation = {"element_refs": refs}
            return None, {"accessibility": state}
        image, observation = self.screenshot(lease)
        self._same_target(lease, window)
        grant, saved = self._observation(lease, observation["observation"], window)
        saved["elements"] = tuple(state["elements"])
        saved["element_refs"] = refs
        saved["weak_uia"] = weak_uia_window(state["window"], state["elements"])
        grant.semantic_observation = {"element_refs": refs}
        return image, {**observation, "accessibility": state}

    def focus_element(self, lease: str, runtime_id: list[int]) -> dict:
        window = self.current(lease)
        self._require_foreground_input_lock(lease, window=window)
        if not self.observer.focus_element(window["hwnd"], runtime_id):
            raise ActionRejected(
                "Windows could not verify keyboard focus on that control.", code="focus_unverified", outcome_unknown=True,
            )
        try:
            self._same_target(lease, window)
        except (ActionRejected, DesktopAuthorizationError, WindowsObservationError) as error:
            raise ActionRejected(
                "The window changed after Windows attempted to focus the control.",
                code="focus_unverified", outcome_unknown=True,
            ) from error
        return {"focused": True}

    def verify_visible(
        self, lease: str, name: str | None, timeout: int = 0, expected: bool = True, *,
        automation_id: str | None = None, control_type: str | None = None,
    ) -> dict:
        deadline = time.monotonic() + timeout
        batch = current_batch.get()
        if batch is not None:
            deadline = min(deadline, batch.deadline)
        while True:
            window = self.current(lease)
            state = self.observer.find_exact(window["hwnd"], name, automation_id, top_level_only=True,
                                             control_type=control_type)
            self._same_target(lease, window)
            visible = any(
                (name is None or item.get("name") == name)
                and (automation_id is None or item.get("automation_id") == automation_id)
                and (control_type is None or item.get("control_type") == control_type)
                and not item.get("offscreen")
                for item in state["elements"]
            )
            remaining = deadline - time.monotonic()
            if (visible and expected) or (not visible and not expected and not state["truncated"]) or remaining <= 0:
                return {"visible": visible, "scan_truncated": state["truncated"]}
            time.sleep(min(remaining, 0.25))

    def interact_wait(
        self, lease: str, action, args: tuple, name: str | None, seconds: int, expected: bool,
        automation_id: str | None = None, control_type: str | None = None,
    ) -> dict:
        before = self.verify_visible(lease, name, expected=expected, automation_id=automation_id,
                                     control_type=control_type)
        if before["visible"] == expected and (expected or not before["scan_truncated"]):
            return {"executed": False, "matched": True, "verification": "The requested state was already present."}
        outcome = action(lease, *args)
        try:
            after = self.verify_visible(lease, name, seconds, expected, automation_id=automation_id,
                                        control_type=control_type)
        except (ActionRejected, DesktopAuthorizationError, WindowsObservationError):
            return {"executed": True, "action": outcome, "matched": None,
                    "verification": "The action was sent. Observe the result before taking another action. "
                                    "Select a separate window if the action opened one."}
        matched = after["visible"] == expected and (expected or not after["scan_truncated"])
        result = {"executed": True, "action": outcome, "matched": matched, **after}
        if not matched:
            result["verification"] = "The requested change was not confirmed. Observe before taking another action."
        return result

    def ocr(self, lease: str, region: list[int] | None = None, observation: str | None = None) -> dict:
        window = self.current(lease)
        started = time.perf_counter()
        if observation is None:
            result = self.observer.ocr_window(window["hwnd"], region=region, cancelled=self._approval_interrupted)
        else:
            _, saved = self._observation(lease, observation, window)
            result = self.observer.ocr_image(saved["image"], saved["metadata"], region=region,
                                             cancelled=self._approval_interrupted)
            result["capture"] = saved["metadata"]
            # Reusing a lease observation performs no screenshot; make that explicit
            # so the phase audit and callers can assert capture_ms == 0.
            result["capture_ms"] = 0
        self._same_target(lease, window)
        return {**result, "elapsed_ms": round((time.perf_counter() - started) * 1000, 2)}

    def ocr_capture(self, lease: str, image: bytes, metadata: dict, region: list[int] | None = None) -> dict:
        foreground = metadata.get("foreground", True)
        window = self.current(lease) if foreground else self._background_window(lease)
        started = time.perf_counter()
        try:
            result = self.observer.ocr_image(image, metadata, region=region, cancelled=self._approval_interrupted)
        except WindowsObservationError as error:
            result = {"status": "unavailable", "code": error.code, "stage": error.ocr_stage or "recognize"}
        else:
            result = {"status": "ok", **result}
        result["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 2)
        if foreground:
            self._same_target(lease, window)
        else:
            self._same_geometry(window, self._background_window(lease, window["title"]))
        return result

    def match_template(
        self, lease: str, image: bytes, metadata: dict, template_path: str,
        threshold: float = 0.80, scales: list[float] | None = None,
    ) -> dict:
        foreground = metadata.get("foreground", True)
        window = self.current(lease) if foreground else self._background_window(lease)
        template_bytes = validate_template_path(template_path)
        result = self.observer.match_template(
            image, metadata, template_bytes, threshold=threshold, scales=scales,
            cancelled=self._approval_interrupted,
        )
        if foreground:
            self._same_target(lease, window)
        else:
            self._same_geometry(window, self._background_window(lease, window["title"]))
        return {"status": "ok", **result}

    def match(
        self, lease: str, name: str | None, automation_id: str | None, control_type: str | None = None,
        structured: bool = False,
    ) -> dict:
        if not name and not automation_id and control_type is None:
            raise ActionRejected("Specify an exact UIA name, automation ID, or control type.")
        window = self.current(lease)
        result = self.observer.find_exact(window["hwnd"], name, automation_id,
                                          top_level_only=structured, control_type=control_type)
        self._same_target(lease, window)
        if result["truncated"]:
            raise ActionRejected("The UIA scan was incomplete. Use a fresh screenshot for a scoped click.", code="uia_unavailable")
        matches = [
            element for element in result["elements"]
            if (not name or element.get("name") == name)
            and (not automation_id or element.get("automation_id") == automation_id)
            and (control_type is None or element.get("control_type") == control_type)
            and element.get("enabled") and not element.get("offscreen") and not element.get("password")
        ]
        if len(matches) != 1 or not matches[0].get("runtime_id"):
            raise ActionRejected("The UIA selector must match exactly one visible, enabled element.", code="control_unavailable")
        return matches[0]

    def match_adapter(self, lease: str, key: str) -> dict:
        window = self.current(lease)
        if self.full_access is not None:
            raise ActionRejected("Use a UI Automation selector in full access.", code="adapter_selector_missing")
        grant = self._grant(lease)
        if grant.application is None:
            raise ActionRejected("The window has no verified application identity.", code="adapter_selector_missing")
        identity = grant.application
        path = self.application_policy_path.with_name("adapter_registry.json")
        selector = load_adapter_selector(path, identity, window["class_name"], key)
        self._same_target(lease, window)
        return self.match(lease, *selector, structured=True)

    def click_element(
        self, lease: str, name: str | None, automation_id: str | None,
        runtime_id: list[int] | None = None, observation: str | None = None, element_ref: str | None = None,
        control_type: str | None = None,
    ) -> dict:
        window = self.current(lease)
        self._require_foreground_input_lock(lease, window=window)
        expected = None
        if element_ref is not None:
            if any(value is not None for value in (name, automation_id, runtime_id, control_type)):
                raise ActionRejected("Use an element reference without other selectors.")
            grant = self._grant(lease)
            saved = grant.observation if observation is not None else grant.semantic_observation
            refs = (saved or {}).get("element_refs", {})
            expected = refs.get(element_ref)
            if expected is None and observation is not None and re.fullmatch(r"e[1-9][0-9]?", element_ref):
                choices = list(refs.values())
                index = int(element_ref[1:]) - 1
                expected = choices[index] if index < len(choices) else None
            if expected is None or (observation is not None and saved["id"] != observation):
                raise ActionRejected("Choose a reference from the latest observation for this lease.", code="stale_observation")
            runtime_id = expected["runtime_id"]
        if runtime_id is None:
            if observation is not None:
                raise ActionRejected("Use a runtime ID or element reference with an observation token.")
            expected = self.match(lease, name, automation_id, control_type, control_type is not None)
            runtime_id = expected["runtime_id"]
        elif any(value is not None for value in (name, automation_id, control_type)):
            raise ActionRejected("Use a runtime ID without other selectors.")

        def check():
            self._same_target(lease, window)

        grant = self._grant(lease)
        if observation is not None:
            _, saved = self._observation(lease, observation, window)
            candidates = [item for item in saved.get("elements", ()) if item.get("runtime_id") == runtime_id]
            if len(candidates) != 1:
                raise ActionRejected("Choose a runtime ID from the current observation.", code="stale_observation")
            expected = candidates[0]
        request = {"window": window, "runtime_id": runtime_id, "service_pid": os.getpid()}
        try:
            live = request_background("foreground_describe", request, check)
        except BackgroundError as error:
            raise ActionRejected(str(error), code=error.code) from error
        if expected is not None and any(
            expected.get(key) != live.get(key) for key in ("runtime_id", "name", "automation_id", "control_type")
        ):
            raise ActionRejected("The selected element changed.", code="control_changed")
        label = live["name"] or live["automation_id"] or "未命名控件"
        point = None
        hit = None
        if not live["native"]:
            if observation is not None:
                return self._click_observed_element(lease, window, runtime_id, observation)
            left, top, right, bottom = live["rect"]
            if left >= right or top >= bottom:
                raise ActionRejected("The selected element has no clickable bounds.", code="control_unavailable")
            point = ((left + right) // 2, (top + bottom) // 2)
            self._check_point(window, *point)
            hit = self.observer.elements_at_point(window["hwnd"], *point)
            if not any(item["runtime_id"] == runtime_id for item in hit) or any(item.get("password") for item in hit):
                raise ActionRejected("Another control covers the selected element.", code="point_obscured")
        grant.observation = None
        high_risk_scope = control_approval_scope(live["name"], live["automation_id"])
        covering = confirmation_control(hit or [])
        if covering is not None:
            covering_scope = control_approval_scope(covering.get("name"), covering.get("automation_id"))
            if high_risk_scope is not None and covering_scope is not None:
                self.require_scope(covering_scope)
            high_risk_scope = high_risk_scope or covering_scope
        safe_tab = live["native"] and live["control_type"] == "TabItem" and window["process"].casefold() == "notepad.exe"
        if high_risk_scope or not (safe_tab and self._auto_app(window, grant.application)):
            self._approve_window_action(lease, "click", window, "点击 UI 控件", label, high_risk_scope=high_risk_scope)
        check()
        if point is None:
            def check_delivery():
                self._same_geometry(window, self.current(lease))

            try:
                return request_background("foreground_click", {**request, "expected": live}, check_delivery)
            except BackgroundError as error:
                raise ActionRejected(str(error), code=error.code, outcome_unknown=error.code == "action_outcome_unknown") from error
        self._mouse(
            lease, window, *point, button_events("left", 1),
            lambda: self.observer.elements_at_point(window["hwnd"], *point) == hit,
        )
        return {"delivered": True, "method": "physical_click"}

    def _click_observed_element(self, lease: str, window: dict, runtime_id: list[int], observation: str) -> dict:
        _, saved = self._observation(lease, observation, window)
        matches = [item for item in saved.get("elements", ()) if item.get("runtime_id") == runtime_id]
        if len(matches) != 1:
            raise ActionRejected(
                "Choose one runtime ID from the latest combined foreground observe_window result.", code="stale_observation",
            )
        target = matches[0]
        rect = target.get("rect")
        if not target.get("enabled") or target.get("offscreen") or target.get("password") or not rect:
            raise ActionRejected("Choose a visible enabled non-password control from observe_window.", code="control_unavailable")
        left, top, right, bottom = rect
        if left >= right or top >= bottom:
            raise ActionRejected("The observed control has no clickable bounds.", code="control_unavailable")
        x, y = (left + right) // 2, (top + bottom) // 2
        self._check_point(window, x, y)
        hit = self.observer.elements_at_point(window["hwnd"], x, y)
        live = [item for item in hit if item.get("runtime_id") == runtime_id]
        if (
            len(live) != 1 or element_identity(live[0]) != element_identity(target)
            or not live[0].get("enabled") or live[0].get("offscreen") or any(item.get("password") for item in hit)
        ):
            raise ActionRejected(
                "The observed control changed or is obscured. Capture a new observe_window result.", code="control_changed",
            )
        label = target.get("name") or target.get("automation_id") or "未命名控件"
        covering = confirmation_control(hit)
        high_risk_scope = control_approval_scope(target.get("name"), target.get("automation_id"))
        if covering is not None:
            covering_scope = control_approval_scope(covering.get("name"), covering.get("automation_id"))
            if high_risk_scope is not None and covering_scope is not None:
                self.require_scope(covering_scope)
            high_risk_scope = high_risk_scope or covering_scope
            if covering is not live[0]:
                label += f" · {covering.get('name') or covering.get('automation_id')}"
        self._approve_pointer(
            lease, window, observation, [(x, y)], "click", "点击 UI 控件", label,
            high_risk_scope=high_risk_scope,
        )

        def same_point_target() -> bool:
            return self.observer.elements_at_point(window["hwnd"], x, y) == hit

        self._mouse(lease, window, x, y, button_events("left", 1), same_point_target)
        return {"delivered": True, "verification": "Inspect the result before continuing."}

    def _observation(self, lease: str, observation: str, window: dict) -> tuple[WindowGrant, dict]:
        grant = self._grant(lease)
        saved = grant.observation
        if not saved or saved["id"] != observation or time.monotonic() - saved["time"] > 20:
            raise WindowsObservationError("stale_observation", "Pointer input needs a fresh foreground screenshot.")
        self._same_geometry(saved["window"], window)
        if saved["window"]["title"] != window["title"]:
            raise ActionRejected("The window content changed. Capture a new observation.", code="stale_observation")
        return grant, saved

    def _approve_pointer(self, lease: str, window: dict, observation: str, points: list[tuple[int, int]],
                         capability: str, action: str, details: str, *, high_risk_scope: str | None = None) -> dict:
        grant, saved = self._observation(lease, observation, window)
        expected = [point_pixels(saved["image"], saved["rect"], x, y) for x, y in points]
        grant.observation = None
        self._approve_window_action(
            lease, capability, window, action, details, high_risk_scope=high_risk_scope,
        )
        self._same_target(lease, window)
        image, metadata = self.observer.screenshot(window["hwnd"])
        if metadata["rect"] != saved["rect"] or [
            point_pixels(image, metadata["rect"], x, y) for x, y in points
        ] != expected:
            raise ActionRejected("The observed content at the point changed. Capture a new screenshot.", code="stale_observation")
        return saved

    @staticmethod
    def _normalized_point(rect: list[int], x: int, y: int) -> tuple[int, int]:
        left, top, right, bottom = rect
        if not (0 <= x <= 1000 and 0 <= y <= 1000 and left < right and top < bottom):
            raise ActionRejected("Normalized coordinates must be in 0..1000.")
        return left + ((right - left - 1) * x + 500) // 1000, top + ((bottom - top - 1) * y + 500) // 1000

    def _client_observation_rect(self, lease: str, observation: str, window: dict) -> list[int]:
        _, saved = self._observation(lease, observation, window)
        if saved.get("scope") != "window_client":
            raise ActionRejected("Normalized coordinates need a foreground client-area capture.", code="stale_observation")
        return saved["rect"]

    def _capture_roi_baseline(
        self, window: dict, x: int, y: int,
    ) -> tuple[bytes, dict, tuple[int, int, int, int]] | None:
        """Capture a native-pixel screenshot to diff against after a pixel-coordinate
        click, in the same capture-pixel space point_pixels/screen_marks already use.

        Returns None when a usable baseline is unavailable (capture failure, or a
        fixture/backend that does not report width/height). The ROI check provides
        optional confirmation after the click is delivered.
        """
        try:
            image, metadata = self.observer.screenshot(window["hwnd"])
        except (WindowsObservationError, OSError):
            return None
        rect = metadata.get("rect")
        if not rect or not metadata.get("width") or not metadata.get("height"):
            return None
        column, row = _capture_point((metadata["width"], metadata["height"]), rect, x, y)
        roi = point_roi(column, row, (metadata["width"], metadata["height"]))
        return image, metadata, roi

    def _wait_for_repaint(self) -> bool:
        """Give a custom-drawn surface (Electron, Canvas, WebGL) a moment to repaint
        before the "after" ROI capture is taken. Polls in short increments so an
        emergency stop or cancellation during the wait is honored promptly instead of
        always running out the full delay.
        """
        deadline = time.monotonic() + _ROI_REPAINT_WAIT_SECONDS
        while time.monotonic() < deadline:
            if self.stopped.is_set() or self.cancelled.is_set():
                return False
            time.sleep(min(_ROI_REPAINT_POLL_SECONDS, max(0.0, deadline - time.monotonic())))
        return not (self.stopped.is_set() or self.cancelled.is_set())

    def _verify_roi_after_action(self, window: dict, baseline) -> bool | None:
        """Report visible change in the click region, or None if verification was unavailable."""
        if baseline is None or not self._wait_for_repaint():
            return None
        before_image, before_metadata, roi = baseline
        try:
            after_image, after_metadata = self.observer.screenshot(window["hwnd"])
        except (WindowsObservationError, OSError):
            return None
        if any(after_metadata.get(key) != before_metadata.get(key) for key in ("rect", "width", "height", "dpi")):
            # Geometry changed between the two captures -- a pixel diff would be
            # meaningless here, not evidence of "no change". Skip rather than risk
            # a false no_visual_change report.
            return None
        return not no_visual_change(before_image, after_image, roi)

    def click(
        self, lease: str, observation: str, x: int, y: int, button: str = "left", count: int = 1,
        coord_space: str = "pixel",
    ) -> dict:
        window = self.current(lease)
        self._require_foreground_input_lock(lease, window=window)
        if coord_space == "normalized_1000":
            x, y = self._normalized_point(self._client_observation_rect(lease, observation, window), x, y)
        events = button_events(button, count)
        self._check_point(window, x, y)
        target_path = self.observer.elements_at_point(window["hwnd"], x, y)
        sensitive_control = confirmation_control(target_path)
        buttons = {"left": "左键", "middle": "中键", "right": "右键"}
        details = f"{buttons[button]} · {count} 次 · 屏幕像素 X={x}，Y={y}"
        high_risk_scope = None
        if sensitive_control:
            high_risk_scope = control_approval_scope(sensitive_control.get("name"), sensitive_control.get("automation_id"))
            details += f" · {sensitive_control.get('name') or sensitive_control.get('automation_id')}"
        saved = self._approve_pointer(
            lease, window, observation, [(x, y)], "click", "按屏幕坐标点击", details,
            high_risk_scope=high_risk_scope,
        )
        expected_path = [focus_identity(item) for item in target_path]

        def same_point_target() -> bool:
            current_path = self.observer.elements_at_point(window["hwnd"], x, y)
            return [focus_identity(item) for item in current_path] == expected_path

        roi_baseline = self._capture_roi_baseline(window, x, y) if saved.get("weak_uia") is True else None
        self._mouse(lease, window, x, y, events, same_point_target)
        result = {"delivered": True, "verification": "Capture a new observation before continuing."}
        if roi_baseline is not None:
            visual_change = self._verify_roi_after_action(window, roi_baseline)
            if visual_change is not None:
                result["visual_change"] = visual_change
            if visual_change is False:
                result.update(warning_code="no_visual_change", **no_visual_change_recovery())
        return result

    def drag(
        self, lease: str, observation: str, points: list[tuple[int, int]], coord_space: str = "pixel",
    ) -> dict:
        window = self.current(lease)
        self._require_foreground_input_lock(lease, window=window)
        if coord_space == "normalized_1000":
            rect = self._client_observation_rect(lease, observation, window)
            points = [self._normalized_point(rect, x, y) for x, y in points]
        if points[0] == points[-1] and len(points) == 2:
            raise ActionRejected("Drag requires a non-zero movement.")
        for x, y in points:
            self._check_point(window, x, y)
        length = sum(math.dist(start, end) for start, end in zip(points, points[1:]))
        if length > 6000:
            raise ActionRejected("The drag path is too long.")
        first, last = points[0], points[-1]
        destination_path = self.observer.elements_at_point(window["hwnd"], *last)
        delete_intent = any(
            is_trash_target(item.get("name"), item.get("automation_id"))
            for item in destination_path
        )
        self._approve_pointer(
            lease, window, observation, [first, last], "drag", "拖拽",
            f"左键 · ({first[0]}, {first[1]}) → ({last[0]}, {last[1]}) · {len(points)} 个路径点",
            high_risk_scope="destructive_delete" if delete_intent else None,
        )
        for (x, y), (end_x, end_y) in zip(points, points[1:]):
            steps = max(1, math.ceil(math.hypot(end_x - x, end_y - y) / 16))
            for index in range(steps):
                self._check_point(window, round(x + (end_x - x) * index / steps), round(y + (end_y - y) * index / steps))
        self._check_point(window, *last)
        bounds = self.observer.screen_state()["virtual_rect"]
        current_path = self.observer.elements_at_point(window["hwnd"], *last)
        if [focus_identity(item) for item in current_path] != [focus_identity(item) for item in destination_path]:
            raise ActionRejected("The drag destination changed. Observe the window again.", code="control_changed")
        self._same_target(lease, window)
        def verify_drag() -> None:
            self._check_point(window, *last)
            destination = self.observer.elements_at_point(window["hwnd"], *last)
            if [focus_identity(item) for item in destination] != [focus_identity(item) for item in destination_path]:
                raise ActionRejected("The drag destination changed during input.", code="control_changed")

        self._send_foreground(lease, window, drag_events(points, bounds), chunk="drag", verify=verify_drag)
        return {"delivered": True, "verification": "Capture a new observation before continuing."}

    def scroll(self, lease: str, steps: int, horizontal: int = 0, x: int | None = None, y: int | None = None,
               observation: str | None = None, coord_space: str = "pixel") -> dict:
        window = self.current(lease)
        self._require_foreground_input_lock(lease, window=window)
        events = scroll_events(horizontal, steps)
        if coord_space == "normalized_1000":
            if x is None or y is None or observation is None:
                raise ActionRejected("Normalized scrolling requires coordinates and a fresh observation.")
            x, y = self._normalized_point(self._client_observation_rect(lease, observation, window), x, y)
            self._check_point(window, x, y)
            self._approve_pointer(lease, window, observation, [(x, y)], "scroll", "滚动窗口",
                                  f"横向 {horizontal} · 纵向 {steps}")
            self._mouse(lease, window, x, y, events)
            return {"delivered": True}
        if x is None and y is None and observation is None:
            left, top, right, bottom = window["rect"]
            x, y = (left + right) // 2, (top + bottom) // 2
        elif x is None or y is None or observation is None:
            raise ActionRejected("Provide both coordinates and a recent observation, or omit all three.")
        else:
            _, saved = self._observation(lease, observation, window)
            point_pixels(saved["image"], saved["rect"], x, y)
        self._approve_window_action(lease, "scroll", window, "滚动窗口", f"横向 {horizontal} · 纵向 {steps}")
        self._mouse(lease, window, x, y, events)
        return {"delivered": True}

    def _same_geometry(self, before: dict, after: dict) -> None:
        if any(before.get(key) != after.get(key) for key in ("rect", "window_visible_rect", "dpi")):
            raise ActionRejected("Window geometry or DPI changed. Observe the window again.", code="stale_observation")

    def _check_point(self, window: dict, x: int, y: int) -> None:
        left, top, right, bottom = window.get("window_visible_rect", window["rect"])
        target = self.observer.window_at(x, y)
        if not (left <= x < right and top <= y < bottom and target and window_identity(target) == window_identity(window)):
            raise ActionRejected("The screen point is outside or obscured in the authorized window.", code="point_obscured")
        if self.full_access is not None and any(
            item.get("password") for item in self.observer.elements_at_point(window["hwnd"], x, y)
        ):
            raise WindowsObservationError("sensitive_window", "The screen point targets a protected field.")

    def _send_foreground(self, lease: str, window: dict, events: list, *, chunk=None, verify=None, commit=None) -> None:
        self._require_foreground_input_lock(lease, window=window)

        def validate() -> None:
            self._same_target(lease, window)
            if verify is not None:
                verify()

        token = input_target.set(InputTarget(tuple(window["rect"]), validate, chunk, commit))
        try:
            send_input(events)
        finally:
            input_target.reset(token)

    def click_fixture_tab(self, lease, title, locate, still_authorized, commit, *, browser=None):
        """Deliver one companion click using the existing window input guard."""
        from .tab_leases import BROWSER_IMAGES

        self._require_foreground_input_lock(lease)

        def geometry():
            current = self.current(lease)
            if (current["process"].casefold() not in BROWSER_IMAGES or title not in current["title"]
                    or (browser is not None and self.observer.companion_browser(current) != browser)):
                raise ActionRejected("The paired browser tab is not foreground.", code="viewport_unverified")
            return current, self.observer.fixture_viewport(current["hwnd"], title, cancelled=self.cancelled.is_set)

        try:
            window, rect = geometry()
            point, document = locate(rect)
            expected_path = self.observer.elements_at_point(window["hwnd"], *point)
            if not any(item.get("control_type") == "Document" and item.get("name") == title
                       for item in expected_path):
                raise ActionRejected("The target is outside the fixture document.", code="viewport_unverified")
            if any(item.get("password") or confirmation_control([item]) for item in expected_path):
                raise ActionRejected("The target may be sensitive.", code="viewport_unverified")
            before = [focus_identity(item) for item in expected_path]

            def verify():
                current, bounds = geometry()
                self._same_geometry(window, current)
                if rect != bounds or locate(bounds) != (point, document):
                    raise ActionRejected("The fixture viewport changed.", code="viewport_unverified")
                if [focus_identity(item) for item in self.observer.elements_at_point(current["hwnd"], *point)] != before:
                    raise ActionRejected("The control under the target changed.", code="viewport_unverified")
                still_authorized()
                return True

            def guarded_commit(deliver):
                def checked_delivery():
                    current = self.observer.foreground_window()
                    if (not current or window_identity(current) != window_identity(window)
                            or current["title"] != window["title"]):
                        raise ActionRejected("The fixture lost foreground.", code="viewport_unverified")
                    self._same_geometry(window, current)
                    self._check_point(current, *point)
                    return deliver()
                return commit(checked_delivery)

            self._mouse(lease, window, *point, button_events("left", 1), verify, commit=guarded_commit)
        except (ActionRejected, WindowsObservationError) as error:
            if error.code not in {"window_changed", "foreground_changed", "point_obscured", "control_changed",
                                  "window_minimized", "window_unavailable", "uia_timeout", "uia_unavailable",
                                  "display_topology_changed"}:
                raise
            raise ActionRejected("The fixture viewport could not be verified.", code="viewport_unverified") from None
        return {"delivered": True}

    def _mouse(self, lease: str, window: dict, x: int, y: int, events: list, confirm_point=None, *, commit=None) -> None:
        self._require_foreground_input_lock(lease, window=window)
        self._check_point(self._same_target(lease, window), x, y)
        if confirm_point is not None and not confirm_point():
            raise ActionRejected("Another control is covering the selected UIA element.", code="point_obscured")
        batch = current_batch.get()
        if batch is not None:
            batch.check()
            if batch.monitor is not None:
                batch.monitor.takeover.origin = (x, y)
        if not user32.SetPhysicalCursorPos(x, y):
            raise ActionRejected("Windows rejected the mouse position.", code="input_not_delivered")
        if confirm_point is not None and not confirm_point():
            raise ActionRejected("The control under the pointer changed after moving to it.", code="control_changed")
        self._check_point(self._same_target(lease, window), x, y)
        def verify_pointer() -> None:
            from .foreground_guard import pointer_at

            if not pointer_at(x, y):
                raise ActionRejected("The local pointer moved before delivery.", code="user_takeover")
            self._check_point(window, x, y)
            if confirm_point is not None and not confirm_point():
                raise ActionRejected("The control under the pointer changed before delivery.", code="control_changed")

        self._send_foreground(lease, window, events, verify=verify_pointer, commit=commit)

    def type_text(self, lease: str, value: str) -> dict:
        window = self.current(lease)
        self._require_foreground_input_lock(lease, window=window)
        value = value.replace("\r\n", "\n")
        events = text_events(value)
        before = self.observer.focused_element(window["hwnd"])
        if not before or before.get("password") or not before.get("editable") or not before.get("runtime_id"):
            raise ActionRejected("Focus a verified, editable, non-password field first.", code="focus_changed")
        direct_editor = window["process"].lower() == "notepad.exe" and before.get("multiline") is True
        if "\n" in value and not direct_editor:
            raise ActionRejected("Multiline text requires a verified multiline Notepad editor.")
        capability = "notepad_text" if direct_editor else "type_text"
        self._approve_window_action(lease, capability, window, "输入以下文字", value)
        after = self.observer.focused_element(self._same_target(lease, window)["hwnd"])
        # Chrome's address bar changes bounds as the confirmation dialog closes.
        # Keyboard input checks the focused UIA element, while clicks also check its geometry.
        if (not after or after.get("password") or not after.get("editable")
                or focus_identity(before) != focus_identity(after)
                or (direct_editor and after.get("multiline") is not True)):
            raise ActionRejected("The editable field changed after confirmation.", code="focus_changed")
        self._same_target(lease, window)
        def verify_focus() -> None:
            latest = self.observer.focused_element(window["hwnd"])
            if (not latest or not latest.get("editable") or latest.get("password")
                    or focus_identity(latest) != focus_identity(after)):
                raise ActionRejected("The editable focus changed during input.", code="focus_changed")

        self._send_foreground(lease, window, events, chunk="text", verify=verify_focus)
        return {"delivered": True, "characters": len(value)}

    def fill_field(
        self, lease: str, name: str | None, automation_id: str | None, value: str,
        method: str, submit: bool, clipboard_enabled: bool,
    ) -> dict:
        from .clipboard import clipboard_text, confirm_paste_contents, verify_paste_sequence

        value = value.replace("\r\n", "\n")
        insertion = text_events(value) if method == "type" else key_sequence("ctrl+v", approved_paste=True)
        if method == "paste":
            self.require_scope("clipboard_write")
            if not clipboard_enabled:
                raise ActionRejected("Clipboard tools are disabled in the local V2 settings.")
        window = self.current(lease)
        self._require_foreground_input_lock(lease, window=window)
        target = self.match(lease, name, automation_id)
        direct_editor = window["process"].casefold() == "notepad.exe" and target.get("control_type") == "Document"
        if target.get("control_type") not in {"Edit", "Document"}:
            raise ActionRejected("Choose an exact editable text field.", code="control_unavailable")
        if "\n" in value and not direct_editor:
            raise ActionRejected("Multiline text requires a verified multiline Notepad editor.")

        def verify_target(*, include_value_state: bool = False) -> dict:
            current = self.observer.focused_element(
                self._same_target(lease, window)["hwnd"], include_value_state=include_value_state,
            )
            if (not current or current.get("password") or not current.get("editable")
                    or focus_identity(current) != focus_identity(target)
                    or ("\n" in value and not current.get("multiline"))):
                raise ActionRejected("The approved field is no longer the editable focus.", code="focus_changed")
            self._same_target(lease, window)
            return current

        self._approve_window_action(lease, "click", window, "聚焦输入控件", target.get("name") or "输入控件")
        if focus_identity(self.match(lease, name, automation_id)) != focus_identity(target):
            raise ActionRejected("The approved field changed before focus.", code="control_changed")
        self.focus_element(lease, target["runtime_id"])
        dispatched = False
        paste_sequence = None
        try:
            focused = verify_target(include_value_state=True)
            replacement_requires_approval = focused.get("has_value") is not False
            self._approve_window_action(lease, "navigation_keys", window, "选中输入框中的全部文字", "Ctrl+A")
            verify_target()
            self._approve_window_action(
                lease, "notepad_text" if direct_editor else "type_text", window, "替换输入框内容", value,
                high_risk_scope="destructive_delete" if replacement_requires_approval else None,
            )
            def verify_replacement() -> None:
                latest = verify_target(include_value_state=True)
                if not replacement_requires_approval and latest.get("has_value") is not False:
                    raise ActionRejected("The field is no longer confirmed empty.", code="control_changed")

            verify_replacement()
            if method == "paste":
                self._approve_window_action(lease, "other_keys", window, "粘贴已批准的文本", "Ctrl+V")
                clipboard_text(self, True, lease, value, verify_target=verify_replacement)
                dispatched = True
                verify_replacement()
                paste_sequence = confirm_paste_contents(window["hwnd"], value)
            verify_target()
            if paste_sequence is not None:
                verify_paste_sequence(paste_sequence)
            # Keep selection and replacement in one delivery. No intermediate
            # delete, approval dialog, or second attempt can affect the text.
            def verify_delivery() -> None:
                verify_replacement()
                if paste_sequence is not None:
                    verify_paste_sequence(paste_sequence)

            self._send_foreground(lease, window, key_sequence("ctrl+a") + insertion, verify=verify_delivery)
            dispatched = True
            if paste_sequence is not None:
                verify_paste_sequence(paste_sequence)
            if submit:
                verify_target()
                self.press(lease, "enter", expected_focus=focus_identity(target))
        except (ActionRejected, DesktopAuthorizationError, WindowsObservationError) as error:
            if dispatched:
                raise ActionRejected(
                    "Part of the fill may have taken effect. Inspect the field before taking another action.",
                    code="action_outcome_unknown", outcome_unknown=True,
                ) from error
            raise
        return {"delivered": True, "submitted": submit, "method": method}

    def paste_text(self, lease, value, submit, verify_readback, enabled) -> dict:
        from .clipboard import _target, private_paste_clipboard, verify_paste_sequence

        self.require_scope("clipboard_write")
        if not enabled:
            raise ActionRejected("Clipboard tools are disabled in the local V2 settings.")
        window = _target(self, lease)
        self._require_foreground_input_lock(lease, window=window)
        hwnd = window["hwnd"]
        value = value.replace("\r\n", "\n")
        focus = self.observer.focused_element(hwnd, readback=True)
        if not focus or not focus.get("editable") or focus.get("password") or not focus.get("runtime_id"):
            raise ActionRejected("Focus a verified non-password text field.", code="focus_changed")
        if "\n" in value and not (window["process"].casefold() == "notepad.exe" and focus.get("multiline")):
            raise ActionRejected("Multiline paste requires a verified Notepad editor.")
        capability = "notepad_text" if window["process"].casefold() == "notepad.exe" else "type_text"
        self._approve_window_action(lease, capability, window, "粘贴临时文本", f"{len(value)} 个字符")

        def read_focus(*, readback=False, delivered=False):
            if delivered:
                self._same_geometry(window, self.current(lease))
            else:
                self._same_target(lease, window)
            after = self.observer.focused_element(hwnd, readback=readback)
            if (not after or after.get("password") or not after.get("editable")
                    or focus_identity(after) != focus_identity(focus)):
                raise ActionRejected("The approved paste target changed.", code="focus_changed")
            return after

        def normalize(text):
            return text.replace("\r\n", "\n") if text is not None else None
        before = normalize(read_focus(readback=True).get("readback"))
        if before is None and (verify_readback or submit):
            raise ActionRejected("The focused field cannot verify paste text.", code="PASTE_UNVERIFIED")
        dispatched = False
        try:
            with private_paste_clipboard(hwnd, value) as sequence:
                def verify_delivery():
                    read_focus()
                    verify_paste_sequence(sequence)

                self._send_foreground(lease, window, key_sequence("ctrl+v", approved_paste=True), verify=verify_delivery)
                dispatched = True
                deadline = time.monotonic() + 0.6
                verified = False
                while time.monotonic() < deadline:
                    after = normalize(read_focus(readback=True, delivered=True).get("readback"))
                    if before is not None and after is not None and after.count(value) > before.count(value):
                        verified = True
                        break
                    time.sleep(0.04)
            if not verified and (verify_readback or submit):
                raise ActionRejected("Paste could not be verified. Enter was withheld.",
                                     code="PASTE_UNVERIFIED", outcome_unknown=True)
            if submit:
                self.press(lease, "enter", expected_focus=focus_identity(focus))
        except (ActionRejected, DesktopAuthorizationError, WindowsObservationError) as error:
            if dispatched and not getattr(error, "outcome_unknown", False):
                raise ActionRejected("The paste may have reached the field. Inspect before repeating it.",
                                     code="action_outcome_unknown", outcome_unknown=True) from error
            raise
        return {"delivered": True, "verified": verified, "submitted": submit}

    def navigate_browser(self, lease: str, url: str) -> dict:
        self.require_scope("browser")
        window = self.current(lease)
        self._require_foreground_input_lock(lease, window=window)
        if window["process"].lower() != "chrome.exe":
            raise ActionRejected("This operation requires an authorized Chrome window in the foreground.")
        try:
            url, homepage = chrome_destination(url)
        except ValueError:
            raise ActionRejected("Provide a valid HTTPS address.") from None
        if not self.observer.chrome_address_bar_available(window["hwnd"]):
            raise ActionRejected(
                "Chrome's address bar is unavailable. If Chrome is showing its first-run profile chooser, "
                "choose a profile or Guest locally, then retry.",
                code="chrome_profile_required",
            )
        capability = "chrome_home" if homepage else "chrome_url"
        self._approve_window_action(lease, capability, window, "在 Chrome 打开此网址", url)

        hwnd = self._same_target(lease, window)["hwnd"]
        if not self.observer.chrome_address_bar_available(hwnd):
            raise ActionRejected(
                "Chrome's address bar disappeared. Finish profile selection locally, then retry.",
                code="chrome_profile_required",
            )
        focused = self.observer.focused_element(hwnd)
        if not focused or focused.get("password") or not focused.get("runtime_id"):
            raise ActionRejected("Chrome navigation requires verified, non-password keyboard focus.", code="focus_changed")
        self._same_target(lease, window)
        self._send_foreground(lease, window, key_sequence("ctrl+l", browser=True))
        try:
            address, _ = self._wait_for_address(lease, window)
            self._same_target(lease, window)
            self._send_foreground(lease, window, text_events(url))
            self._wait_for_address(lease, window, identity=focus_identity(address), value=url)
            self._same_target(lease, window)
            self._send_foreground(lease, window, key_sequence("enter", browser=True))
        except (ActionRejected, DesktopAuthorizationError, WindowsObservationError) as error:
            raise ActionRejected(
                "Chrome may have received part of the navigation input. Its final state could not be verified.",
                code="input_outcome_unknown", outcome_unknown=True,
            ) from error
        return {"delivered": True, "url": url}

    def _wait_for_address(self, lease: str, window: dict, *, identity=None, value=None) -> tuple[dict, str]:
        deadline = time.monotonic() + 0.5
        while True:
            hwnd = self._same_target(lease, window)["hwnd"]
            address = self.observer.focused_chrome_address(hwnd)
            if address is not None:
                if identity is not None and focus_identity(address[0]) != identity:
                    break
                if value is None or address[1] == value:
                    return address
            elif identity is not None:
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(0.025)
        raise ActionRejected("Chrome's address bar or the exact typed address could not be verified.")

    def press(self, lease: str, key: str, *, expected_focus: tuple | None = None) -> dict:
        window = self.current(lease)
        self._require_foreground_input_lock(lease, window=window)
        process = window["process"].lower()
        chord = parse_key(key)
        events = key_sequence(chord, browser=process in BROWSERS)
        focused = self.observer.focused_element(window["hwnd"])
        if not focused or focused.get("password") or not focused.get("runtime_id"):
            raise ActionRejected(
                "Keyboard input requires a verified non-password focus in the authorized window.", code="focus_changed",
            )
        if expected_focus is not None and (focus_identity(focused) != expected_focus or not focused.get("editable")):
            raise ActionRejected("The approved field changed before submitting.", code="focus_changed")
        calculator_entry = chord.main in NUMPAD_KEYS and process in {"calc.exe", "calculatorapp.exe"}
        needs_editable = chord.needs_entry_target and not calculator_entry
        if needs_editable and not focused.get("editable"):
            raise ActionRejected("Numpad and punctuation input require verified editable focus.", code="focus_changed")
        key_name = chord.name
        capability = "navigation_keys" if key_name in ROUTINE_KEYS else "other_keys"
        sensitive_activation = activation_key_targets_user_data(
            focused, "enter" if chord.main == "numpad_enter" else key_name,
        )
        if expected_focus is not None and chord.main in {"enter", "return", "numpad_enter"}:
            sensitive_activation = sensitive_activation or process != "notepad.exe"
        high_risk_scope = "destructive_delete" if delete_key_targets_user_data(window, focused, key_name) else None
        details = key_name
        if sensitive_activation:
            high_risk_scope = control_approval_scope(focused.get("name"), focused.get("automation_id")) or "sensitive_actions"
            details += f" · {focused.get('name') or focused.get('automation_id')}"
        self._approve_window_action(
            lease, capability, window, "按下按键或组合键", details,
            high_risk_scope=high_risk_scope,
        )
        self._same_target(lease, window)
        after = self.observer.focused_element(window["hwnd"])
        if (
            not after or after.get("password") or focus_identity(focused) != focus_identity(after)
                or ((needs_editable or expected_focus is not None) and not after.get("editable"))
        ):
            raise ActionRejected("Keyboard focus changed before input. Inspect the window again.", code="focus_changed")
        self._same_target(lease, window)
        def verify_focus() -> None:
            latest = self.observer.focused_element(window["hwnd"])
            if not latest or latest.get("password") or focus_identity(latest) != focus_identity(after):
                raise ActionRejected("Keyboard focus changed before guarded input.", code="focus_changed")

        self._send_foreground(lease, window, events, verify=verify_focus)
        return {"delivered": True}

    def launch_app(self, app: str, desktop_session: str | None = None) -> dict:
        self.require_running()
        self.require_scope("app_launch")
        if not unelevated_operator():
            raise ActionRejected("Launch apps from an unelevated Windows MCP service.")
        try:
            installed = resolve_installed_app(app)
        except (OSError, ValueError) as error:
            raise ActionRejected(str(error) if isinstance(error, ValueError) else "The installed application is unavailable.") from None
        application = (str(installed.path), installed.fingerprint)
        revision = self.application_revision
        remembered = self._app_remembered(application)
        decision = "once"

        def approve(action, target, details, risk="L2"):
            nonlocal decision
            decision = self._approve_application(action, target, details, risk, scope="app_launch")

        session = self.authorize_mcp_action(
            desktop_session, "app_launch", "打开应用", installed.name,
            f"{installed.path} · 启动已核验的图形程序",
            always_confirm=not remembered, approval=None if remembered else approve,
        )
        self.require_running()
        if self.application_revision != revision:
            raise ActionRejected("The remembered application list changed before launch. Request approval again.")
        try:
            with pin_launch_executable(installed.path):
                validate_installed_app(installed)
                if decision == "remember":
                    self._remember_app(application, revision)
                task = self.authorizations.valid_session(session, self.transport)
                existing = {
                    window_identity(window) for window in self.observer.list_windows()
                    if window["process"].casefold() == "chrome.exe"
                } if installed.path.name.casefold() == "chrome.exe" else None
                self.require_running()
                self.authorizations.valid_session(session, self.transport)
                subprocess.Popen([str(installed.path)], executable=str(installed.path), cwd=installed.path.parent,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, shell=False)
        except (OSError, ValueError):
            raise ActionRejected("Windows could not start the approved application.") from None
        if len(task.application_approvals) < 24:
            task.application_approvals.add(application)
        result = {"launched": app, "process": installed.path.name, "desktop_session": session}
        if existing is not None:
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                self.require_running()
                self.authorizations.valid_session(session, self.transport)
                for window in self.observer.list_windows():
                    if (window["process"].casefold() == "chrome.exe" and window_identity(window) not in existing
                            and self._window_app(window) == application):
                        return {**result, "window": self._reference(window)}
                time.sleep(.1)
        return result

    def set_window_state(self, lease: str, state: str) -> dict:
        window = self.current(lease)
        self._require_foreground_input_lock(lease, window=window)
        command = {"maximize": 3, "minimize": 6, "restore": 9}[state]
        self._approve_window_action(lease, "window_state", window, "更改窗口状态", state)
        if not user32.ShowWindowAsync(self._same_target(lease, window)["hwnd"], command):
            raise ActionRejected("Windows did not queue the requested window state.")
        return {"requested": state, "verification": "Observe the window before continuing."}
