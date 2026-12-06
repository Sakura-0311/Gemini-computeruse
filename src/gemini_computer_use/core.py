"""Local policy, execution, auditing and cancellation, independent of MCP transport."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
import logging
import os
from pathlib import Path
import re
import secrets
import subprocess
import threading
import time
from typing import Any, Literal
from urllib.parse import urlsplit

from .approval_settings import ApprovalSettings
from .background_worker import BackgroundError
from .browser import BrowserError, IsolatedBrowser
from .browser_host_client import HostedBrowser, select_browser
from .browser_executor import BrowserExecutors, IsolatedLease
from .browser_routing import BrowserRoutes
from .cli_dispatcher import CliDispatcher
from .coordination import CoordinationHub
from .oauth import default_user_data_dir
from .tab_leases import TabError
from .desktop import ActionRejected, Desktop, action_delta
from .desktop_auth import ClientScope, DesktopAuthorizationError, DesktopTransport
from .full_access import FullAccess, SHELL_LIMITS, protected_paths
from .full_access_files import FullAccessFiles, fixed_path
from .full_access_shell import ShellPool
from .image_encoding import DEFAULT_IMAGE_MAX_EDGE, ScreenshotFormat, encode_capture, encode_capture_auto
from .local_tools import WorkspaceFiles
from .phase_timing import PhaseTiming, current_timing
from .recovery import recovery_text
from .risk import is_high_risk_delete_action, is_sensitive_web_action
from .state import LocalState
from .updater import UpdateMonitor
from .worker_job import WorkerJob, current_job
from .windows import WindowsObservationError, WindowsObserver


BrowserProfile = Literal["ephemeral", "persistent_isolated"]
ToolOutcome = Literal["success", "denied", "failed", "not_executed", "unknown"]
_CONTROL_TARGET = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,59}\.exe", re.IGNORECASE | re.ASCII)
BROWSER_PROFILE_NAME = re.compile(r"[a-z0-9_-]{1,32}")
logger = logging.getLogger(__name__)


class ExecutionError(RuntimeError):
    """A sanitized local execution failure with an optional recovery hint."""


@dataclass(slots=True)
class ExecutionReceipt:
    name: str | None = None
    outcome: ToolOutcome | None = None


class Cancellation:
    """Broadcast local stop/pause while binding transport cancellation to one request."""

    def __init__(self) -> None:
        self.global_event = threading.Event()
        self.request = threading.local()

    def is_set(self) -> bool:
        local = getattr(self.request, "event", None)
        return self.global_event.is_set() or bool(local and local.is_set())


def client_generation(token: str) -> str:
    return sha256(token.encode("ascii")).hexdigest()


class Controls:
    def __init__(self, state: LocalState, *, headless_browser: bool | None = None,
                 full_access: FullAccess | None = None,
                 enable_update_monitor: bool = False,
                 update_state_path: Path | None = None,
                 coordination_db_path: Path | None = None):
        self.state = state
        self.full_access = full_access
        if coordination_db_path is None:
            env_db = os.environ.get("GEMINI_MCP_COORDINATION_DB", "").strip()
            if env_db:
                coordination_db_path = Path(env_db).expanduser().resolve()
            else:
                resolved_state = state.folder.resolve()
                prod_user = default_user_data_dir().resolve()
                repo_state = (Path(__file__).resolve().parents[2] / ".state").resolve()
                if resolved_state in {prod_user, repo_state} or resolved_state.parent.name == "GeminiComputerUse-FullAccess":
                    coordination_db_path = prod_user / "coordination.db"
                else:
                    coordination_db_path = state.folder / "coordination.db"
        self.hub = CoordinationHub(db_path=coordination_db_path)
        self.dispatcher = CliDispatcher(self.hub)
        self._session_aliases: dict[str, str] = {}
        approval_settings = ApprovalSettings.from_config(state.config)
        self.observer = WindowsObserver(state.optional_path("tesseract_path"))
        self.observer.full_access = full_access is not None
        self._close_ocr = self.observer.close_ocr
        self._close_template_worker = self.observer.close_template_worker
        self.stopped = threading.Event()
        self.paused = threading.Event()
        self.cancelled = Cancellation()
        self._capture_worker = self.observer.capture_worker
        self._capture_worker.cancelled = lambda: self.stopped.is_set() or self.paused.is_set() or self.cancelled.is_set()
        self.desktop = Desktop(
            self.observer, self.stopped, self.cancelled, state.folder / "desktop-authorization.json",
            paused=self.paused, control_target=self._set_control_target, verify_client=self.verify_client,
            full_access=full_access, approval_settings=approval_settings,
        )
        self.desktop.hub = self.hub
        self.files = WorkspaceFiles(
            state.folder / "workspace", self.desktop, scoped_approval=state.config.get("enable_scoped_approvals") is True,
            mounts=state.config.get("workspace_mounts"),
        )
        self.shell = None
        self.full_files = None
        if full_access is not None:
            protected = protected_paths(full_access, state.folder.absolute())
            try:
                self.full_files = FullAccessFiles(state.list_setting("data_roots"), protected)
            except (ActionRejected, OSError) as error:
                raise ValueError("A full-access data root is protected or unavailable.") from error
            limits = {key: state.config.get(key, spec[0]) for key, spec in SHELL_LIMITS.items()}
            self.shell = ShellPool(protected, memory_mib=limits["shell_job_memory_mib"],
                                   process_limit=limits["shell_process_limit"],
                                   default_timeout=limits["shell_default_timeout_s"],
                                   max_timeout=limits["shell_max_timeout_s"])
        self.browser_hosts = state.list_setting("browser_allowed_hosts")
        self.browser_routes = BrowserRoutes(state.config.get("browser_domain_routes", {}), self.browser_hosts)
        if headless_browser is None:
            headless_browser = state.config.get("browser_headless") is True
        browser_channel = state.config.get("browser_channel", "bundled")
        if self.browser_hosts and browser_channel not in ("bundled", "chrome", "msedge"):
            raise ValueError("Set browser_channel to bundled, chrome, or msedge in local settings.")
        self.browser_mode = state.config.get("browser_host_mode", "subprocess")
        self.browser = select_browser(
            state.config,
            self.browser_hosts,
            download_root=state.optional_path("download_directory"),
            download_boundary=state.folder.parent / "downloads",
            headless=headless_browser,
            channel=None if browser_channel == "bundled" else browser_channel,
            upstream_proxy=state.config.get("browser_upstream_proxy"),
        ) if self.browser_hosts else None
        self.browser_grant: str | None = None
        self.browser_session: str | None = None
        self.browser_transport: DesktopTransport = None
        self.tab_bridge = None
        self.hotkey_registered = False
        self._worker_job = WorkerJob()
        self.desktop.private_worker_window = self._private_worker_window
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="windows-control")
        self.background_worker = ThreadPoolExecutor(max_workers=4, thread_name_prefix="windows-background")
        self.shell_worker = (ThreadPoolExecutor(max_workers=1, thread_name_prefix="full-access-shell")
                             if self.shell is not None else None)
        self._shell_running = self._front_running = False
        self._background_windows: set[int] = set()
        self.active: asyncio.Future | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self._control_changed = threading.Condition()
        self._shutting_down = False
        self._browser_cleanup_scheduled = False
        self._working = False
        self._control_target = ""
        self._discard_observations = False
        if isinstance(self.browser, HostedBrowser):
            self.browser.on_disconnect = self._schedule_browser_disconnect
        self.update_monitor = UpdateMonitor(
            enabled=enable_update_monitor,
            state_config=state.config,
            state_path=update_state_path,
        )
        self.update_monitor.start()

    def update_status(self) -> dict:
        return self.update_monitor.status_snapshot()

    def _private_worker_window(self, pid: int) -> bool:
        return self._worker_job.contains(pid) or bool(self.shell and self.shell.contains(pid))

    def verify_client(self, client: ClientScope) -> None:
        if self.full_access is not None:
            if client != self.full_access.principal():
                raise DesktopAuthorizationError("The client does not belong to the full-access instance.")
            return
        value = self.state.client_token(client.label)
        if value is None or not secrets.compare_digest(client.generation, client_generation(value)):
            raise DesktopAuthorizationError("The local credential for this MCP client was revoked.")

    def _discard_revoked_authorizations(self, *, close_browser: bool = True) -> None:
        grants = self.desktop.authorizations
        with grants.lock:
            candidates = {grant.transport for grant in grants.task_grants.values() if isinstance(grant.transport, ClientScope)}
        if isinstance(self.browser_transport, ClientScope):
            candidates.add(self.browser_transport)
        for client in candidates:
            try:
                self.verify_client(client)
            except DesktopAuthorizationError:
                grants.discard_client(client)
                if close_browser and self.browser and client == self.browser_transport:
                    self._release_browser()

    def _activity(self) -> str:
        if self.stopped.is_set():
            return "emergency"
        if self.paused.is_set():
            return "pausing" if self._working else "paused"
        return "active" if self._working else "idle"

    def activity(self) -> str:
        with self._control_changed:
            return self._activity()

    def _set_control_target(self, process: str) -> None:
        target = process.lower() if _CONTROL_TARGET.fullmatch(process) else ""
        with self._control_changed:
            if self._working and target != self._control_target:
                self._control_target = target
                self._control_changed.notify_all()

    def wait_for_control_display(self, previous: tuple[str, str] | None) -> tuple[str, str]:
        def display():
            activity = self._activity()
            return activity, self._control_target if activity in {"active", "pausing"} else ""

        with self._control_changed:
            self._control_changed.wait_for(lambda: display() != previous)
            return display()

    def set_paused(self, pause: bool) -> bool:
        """Handle pause and resume commands from the local launcher only."""
        with self._control_changed:
            if self.stopped.is_set():
                return False
            if pause:
                self.paused.set()
                self.cancelled.global_event.set()
                self._discard_observations = True
            elif self._working:
                # A dispatched Windows or browser input can still complete.
                return False
            else:
                self.paused.clear()
            self._control_changed.notify_all()
            return True

    def _confirm_worker_job_cleanup(self) -> None:
        """Try to confirm the global worker Job's tree actually cleared before
        closing its handle, instead of only ever sending the kill-on-close signal.

        The Job handle is always closed by the end of this call -- an emergency
        stop requires a local restart regardless, matching the existing recovery
        hint -- but attempting terminate()+wait_for_exit() first lets a stuck
        descendant be identified in the log rather than silently assumed gone.
        """
        confirmed = False
        try:
            self._worker_job.terminate()
            confirmed = self._worker_job.wait_for_exit(1.0)
        except OSError:
            confirmed = False
        finally:
            self._worker_job.stop()
        if not confirmed:
            logger.warning("Emergency stop: the worker job tree did not confirm exit before its Job was closed.")

    def _confirm_idle_worker_cleanup(self) -> None:
        """Best-effort: release the capture/OCR workers' own python-side state
        (pipes, idle timers) once the lock they need is free, after an emergency
        stop. The OS-level process tree was already reaped by the worker Job
        above; this only clears this process's own bookkeeping so a later local
        restart starts from a clean state instead of stale handles.
        """
        try:
            self._capture_worker.close()
        except Exception:
            logger.warning("Emergency stop: capture worker cleanup did not confirm.")
        try:
            self._close_ocr()
        except Exception:
            logger.warning("Emergency stop: OCR worker cleanup did not confirm.")
        try:
            self._close_template_worker()
        except Exception:
            logger.warning("Emergency stop: template worker cleanup did not confirm.")

    def stop(self) -> None:
        with self._control_changed:
            first_stop = not self.stopped.is_set()
            self.stopped.set()
            self.cancelled.global_event.set()
            if first_stop:
                if self.tab_bridge is not None:
                    self.tab_bridge.leases.revoke(stop=True)
                if self.shell is not None:
                    self.shell.stop()
                # Emergency stop is a confirmed termination of every desktop grant,
                # not only under full access: require_running() already rejects any
                # new action once stopped is set, and this Controls instance never
                # un-stops, so releasing the dict slots here is pure cleanup -- no
                # future call in this instance's lifetime can observe or need them.
                with self.desktop.authorizations.lock:
                    self.desktop.authorizations.task_grants.clear()
                    self.desktop.authorizations.grants.clear()
                self.hub.set_emergency_stopped(True)
                self._confirm_worker_job_cleanup()
            loop = self.loop
            self._control_changed.notify_all()
        if first_stop:
            killed = self.dispatcher.stop_all(reason="emergency_stop")
            if killed:
                with suppress(OSError):
                    self.state.audit("hub_dispatch_emergency_stop", "L0", "success", 0, detail=f"killed={killed}")
            if self.browser and loop:
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(self._close_browser_when_idle)
            with suppress(RuntimeError):
                self.worker.submit(self._confirm_idle_worker_cleanup)

    def warm_capture(self) -> None:
        token = current_job.set(self._worker_job)
        try:
            self._capture_worker.warm()
        finally:
            current_job.reset(token)

    def warm_ocr(self) -> None:
        from .winrt_ocr import _engine

        self.worker.submit(_engine)

    def _close_browser_when_idle(self) -> None:
        with self._control_changed:
            if self._shutting_down or self._browser_cleanup_scheduled:
                return
            if self.active and not self.active.done():
                self.active.add_done_callback(lambda _: self._close_browser_when_idle())
            else:
                self.active = self.loop.run_in_executor(self.worker, self._release_browser)
                self._browser_cleanup_scheduled = True

    def bind_session_alias(self, mcp_session_id: str, session_key: str) -> None:
        if mcp_session_id and session_key and mcp_session_id != session_key:
            with self._control_changed:
                if len(self._session_aliases) >= 256:
                    self._session_aliases.pop(next(iter(self._session_aliases)))
                self._session_aliases[mcp_session_id] = session_key

    def close_desktop_transport(self, transport: str) -> None:
        """Revoke a confirmed closed transport and serialize its browser teardown."""
        self.desktop.authorizations.close_transport(transport)
        alias = None
        with self._control_changed:
            alias = self._session_aliases.pop(transport, None)
        for key in (f"mcp:{transport}", alias):
            if key:
                self.hub.unbind_session(key)
        if self.tab_bridge is not None:
            self.tab_bridge.leases.revoke(transport=transport)
            self.tab_bridge.leases.revoke(mcp_session=transport)
        with self._control_changed:
            if not self._shutting_down and self.browser is not None:
                self.worker.submit(self._close_transport_browser, transport)

    def _close_transport_browser(self, transport: str) -> None:
        if transport == self.browser_transport:
            self._release_browser()

    def _schedule_browser_disconnect(self) -> None:
        with self._control_changed:
            if not self._shutting_down:
                self.worker.submit(self._discard_disconnected_browser)

    def _discard_disconnected_browser(self) -> None:
        if self.browser_grant is not None and not self.browser.running:
            self._release_browser()

    def shutdown(self) -> None:
        with self._control_changed:
            if self._shutting_down:
                return
            self._shutting_down = True
            self.stopped.set()
            self.cancelled.global_event.set()
            if self.tab_bridge is not None:
                self.tab_bridge.leases.revoke(stop=True)
            if self.shell is not None:
                self.shell.stop()
            if self._working:
                self._worker_job.stop()
            if self.browser and not self._browser_cleanup_scheduled:
                self.worker.submit(self._release_browser)
            self._control_changed.notify_all()
        self.update_monitor.stop()
        try:
            if self.shell_worker is not None:
                self.shell_worker.shutdown(wait=True, cancel_futures=False)
            self.background_worker.shutdown(wait=True, cancel_futures=False)
            self.worker.shutdown(wait=True, cancel_futures=False)
        finally:
            try:
                self._capture_worker.close()
            finally:
                try:
                    self._close_ocr()
                finally:
                    try:
                        self._close_template_worker()
                    finally:
                        try:
                            self._worker_job.stop()
                        finally:
                            try:
                                self.dispatcher.stop_all(reason="shutdown")
                            finally:
                                try:
                                    self.hub.set_emergency_stopped(True)
                                finally:
                                    self.hub.close()

    async def run(self, name: str, risk: str, function, *args, transport: DesktopTransport = None,
                  connector_tool: ExecutionReceipt | None = None, background: bool = False,
                  session_key: str | None = None, agent_id: str | None = None):
        if connector_tool is not None:
            connector_tool.name = name  # The caller is a registered server tool, not request data.
        with self._control_changed:
            if self.stopped.is_set():
                raise ExecutionError(recovery_text("emergency_stop", "Emergency stop is active. Restart V2 locally to resume.", tool=name))
            if self.paused.is_set():
                raise ExecutionError(recovery_text(
                    "control_paused", "Computer control is paused. Resume it in the local Gemini MCP console.", tool=name,
                ))
            hwnd = self._background_hwnd(args, transport, name) if background else None
            front_busy = self.active is not None and not self.active.done()
            shell_lane = name == "shell_run" and self.shell_worker is not None
            ordinary_busy = front_busy or (
                not background and (self._front_running or self._background_windows)
            ) or (background and (hwnd in self._background_windows or len(self._background_windows) >= 4))
            lane_busy = self._shell_running if shell_lane else ordinary_busy
            if lane_busy:
                raise ExecutionError(recovery_text(
                    "operation_busy", "An operation already owns this window or the required control lane.", tool=name,
                ))
            self.loop = asyncio.get_running_loop()
            if not self._working:
                self.cancelled.global_event.clear()
            if self._discard_observations:
                self.desktop.invalidate_observations()
                self._discard_observations = False
            request_cancel = threading.Event()
            operation = partial(
                self._run, name, risk, function, args, transport, connector_tool, hwnd, request_cancel, shell_lane,
                session_key, agent_id,
            )
            executor = self.shell_worker if shell_lane else self.background_worker if background else self.worker
            operation_future = self.loop.run_in_executor(executor, operation)
            if shell_lane:
                self._shell_running = True
            elif hwnd is None:
                self.active = operation_future
                self._front_running = True
            else:
                self._background_windows.add(hwnd)
            self._working = True
            self._control_changed.notify_all()
        self.update_monitor.stop()
        try:
            return await asyncio.shield(operation_future)
        except asyncio.CancelledError:
            request_cancel.set()
            operation_future.add_done_callback(lambda result: None if result.cancelled() else result.exception())
            raise

    def _background_hwnd(self, args: tuple, transport: DesktopTransport, name: str) -> int:
        try:
            if isinstance(transport, ClientScope):
                self.verify_client(transport)
            grant = self.desktop.authorizations.valid(args[0], transport)
            if not grant.background:
                raise ExecutionError(recovery_text(
                    "background_authorization_required", "Select the window with background=true.", tool=name,
                ))
            return grant.window["hwnd"]
        except DesktopAuthorizationError as error:
            if getattr(error, "code", None) == "LEASE_EXPIRED":
                raise ExecutionError(recovery_text(error.code, str(error), tool=name)) from None
            raise ExecutionError(str(error)) from None

    def _run(self, name: str, risk: str, function, args, transport,
             connector_tool: ExecutionReceipt | None, hwnd: int | None, request_cancel: threading.Event,
             shell_lane: bool = False, session_key: str | None = None, agent_id: str | None = None):
        started = time.monotonic()
        result: ToolOutcome = "failed"
        dispatched = False
        client_id = transport.label if isinstance(transport, ClientScope) else None
        self.desktop.transport = transport
        self.desktop.session_key = session_key or "local"
        self.desktop.agent_id = agent_id
        self.cancelled.request.event = request_cancel
        job_token = current_job.set(self._worker_job)
        timing = PhaseTiming()
        timing_token = current_timing.set(timing)
        self.desktop.used_high_risk_approval = False
        try:
            if isinstance(transport, ClientScope):
                self.verify_client(transport)
                self._discard_revoked_authorizations(close_browser=hwnd is None and not shell_lane)
            if risk in {"L2", "L3"}:
                self.state.audit(name, risk, "requested", 0, client_id=client_id)
            if self.stopped.is_set():
                raise ActionRejected("Emergency stop is active. Restart V2 locally to resume.", code="emergency_stop")
            if self.paused.is_set():
                raise ActionRejected("Computer control is paused.", code="control_paused")
            if self.cancelled.is_set():
                raise ActionRejected("The operation was cancelled before execution.", code="operation_cancelled")
            dispatched = True
            if connector_tool is not None:
                connector_tool.outcome = "unknown"
            value = function(*args)
            if isinstance(transport, ClientScope):
                try:
                    self.verify_client(transport)
                except DesktopAuthorizationError as error:
                    if risk == "L0":
                        raise
                    raise ActionRejected(
                        "The client credential was revoked during execution. Verify the result before retrying.",
                        code="action_outcome_unknown", outcome_unknown=True,
                    ) from error
            if name == "batch_actions" and value["failed_index"] is not None:
                result = "unknown" if value["failure"]["outcome"] == "unknown" or value["completed_steps"] else "denied"
                return value
            if self.stopped.is_set() or self.paused.is_set() or self.cancelled.is_set():
                raise ActionRejected(
                    "Computer control was interrupted. An action already dispatched to the app may have taken "
                    "effect. Inspect the app before retrying.",
                    code="action_outcome_unknown", outcome_unknown=True,
                )
            result = ("unknown" if (name.startswith("browser_isolated_") or name in {"browser_run", "shell_run"})
                      and isinstance(value, dict)
                      and value.get("outcome") == "unknown" else "success")
            return value
        except (ActionRejected, DesktopAuthorizationError) as error:
            result = "denied"
            if isinstance(error, ActionRejected) and error.code:
                if error.outcome_unknown:
                    result = "unknown"
                    self.desktop.invalidate_observations()
                raise ExecutionError(recovery_text(
                    error.code, str(error), tool=name, outcome_unknown=error.outcome_unknown,
                )) from None
            if getattr(error, "code", None) == "LEASE_EXPIRED":
                raise ExecutionError(recovery_text(error.code, str(error), tool=name)) from None
            raise ExecutionError(str(error)) from None
        except WindowsObservationError as error:
            raise ExecutionError(recovery_text(error.code, str(error), tool=name)) from None
        except BackgroundError as error:
            unknown = error.code in {"background_action_unknown", "background_action_failed"}
            if unknown:
                result = "unknown"
                self.desktop.invalidate_observations()
            raise ExecutionError(recovery_text(error.code, str(error), tool=name, outcome_unknown=unknown)) from None
        except TabError as error:
            result = "denied"
            raise ExecutionError(recovery_text(error.code, str(error), tool=name)) from None
        except BrowserError as error:
            if error.code == "browser_disconnected":
                self._discard_disconnected_browser()
            if error.code:
                if error.outcome_unknown:
                    result = "unknown"
                raise ExecutionError(recovery_text(
                    error.code, str(error), tool=name, outcome_unknown=error.outcome_unknown,
                )) from None
            raise ExecutionError(str(error)) from None
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            logger.warning("%s failed with %s", name, type(error).__name__)
            raise ExecutionError("The local V2 operation failed. Check the audit and local prerequisites.") from None
        finally:
            if dispatched and (self.stopped.is_set() or self.cancelled.is_set()):
                result = "unknown"
            rollback_start = getattr(self.cancelled.request, "rollback_browser_start", None)
            if rollback_start is not None:
                del self.cancelled.request.rollback_browser_start
                if result != "success":
                    rollback_start()
            self.desktop.transport = None
            self.desktop.session_key = "local"
            self.desktop.agent_id = None
            if connector_tool is not None and dispatched:
                connector_tool.outcome = result
            try:
                effective_risk = "L3" if self.desktop.used_high_risk_approval else risk
                self.state.audit(name, effective_risk, result, round((time.monotonic() - started) * 1000),
                                 client_id=client_id, phases=timing.milliseconds())
            except OSError:
                logger.error("Unable to append the local audit event")
                self.stop()
            finally:
                del self.cancelled.request.event
                current_timing.reset(timing_token)
                current_job.reset(job_token)
                with self._control_changed:
                    if shell_lane:
                        self._shell_running = False
                    elif hwnd is not None:
                        self._background_windows.remove(hwnd)
                    else:
                        self._front_running = False
                    self._working = bool(self._front_running or self._background_windows or self._shell_running)
                    if not self._working:
                        self._control_target = ""
                    self._control_changed.notify_all()

    def start_browser(
        self, desktop_session: str | None = None, profile: BrowserProfile = "ephemeral", visible: bool | None = None,
        profile_name: str | None = None, url: str | None = None, include_snapshot: bool = False,
    ) -> dict[str, Any]:
        self.desktop.require_scope("browser")
        if include_snapshot and not url:
            raise BrowserError("Supply url to include the initial snapshot.", code="browser_start_url_required")
        if not self.browser:
            raise ActionRejected("Configure browser_allowed_hosts locally to enable the isolated browser.")
        running = self.browser.check_running() if isinstance(self.browser, HostedBrowser) else self.browser.running
        if running:
            raise ActionRejected("An isolated browser session is already active.")
        self._discard_disconnected_browser()
        if url is not None:
            self.browser.validate_navigation(url)
            route = self.browser_routes.get(url)
            if route == "real_tab":
                raise BrowserError("The local route recommends an explicit Chrome tab handoff.",
                                   code="browser_real_tab_route")
            if route is not None and profile_name is None:
                profile, profile_name = "persistent_isolated", route
        if profile_name is not None and profile != "persistent_isolated":
            raise ActionRejected("Name a persistent profile only with the persistent_isolated profile.",
                                 code="profile_name_requires_persistent")
        if profile_name is not None and not BROWSER_PROFILE_NAME.fullmatch(profile_name):
            raise ActionRejected("Use 1-32 lowercase letters, digits, dashes or underscores for the profile name.",
                                 code="invalid_profile_name")
        headless = self.browser.default_headless if visible is None else not visible
        override = headless != self.browser.default_headless
        if override and self.state.config.get("allow_browser_visibility_override") is not True:
            raise ActionRejected("The requested visibility conflicts with the local browser_headless setting.")
        profile_path = None
        target = "独立 Chromium（临时资料）"
        if profile == "persistent_isolated":
            transport = self.desktop.transport
            if self.state.config.get("enable_persistent_browser_profiles") is not True or not isinstance(transport, ClientScope):
                raise ActionRejected("Persistent browser profiles require local opt-in and an independent MCP credential.")
            base = self.state.folder.absolute() / "browser-profiles"
            key = sha256("\n".join([transport.label, transport.generation, *sorted(self.browser_hosts)]).encode()).hexdigest()
            profile_path = base / key if profile_name is None else base / key / f"named-{profile_name}"
            target = ("独立 Chromium（保留此工作流的独立登录资料：" + profile_name + "）" if profile_name
                      else "独立 Chromium（保留此客户端的独立登录资料）")
        hosts = ", ".join(self.browser_hosts)
        details = ("无界面运行" if headless else "显示隔离窗口") + " · 允许域名 " + hosts
        if self.browser.upstream_proxy is not None:
            # The upstream resolves and connects, so record that the egress decision moved.
            self.state.audit("browser_upstream_proxy", "L2", "configured", 0,
                             detail="upstream " + self.browser.upstream_proxy[0])
        policy = self.desktop.local_policy()
        created_task = None
        start_attempted = False
        complete = False

        def remember_task(session: str) -> None:
            nonlocal created_task
            created_task = session

        def rollback() -> None:
            if start_attempted:
                try:
                    self._release_browser()
                except Exception as error:
                    logger.warning("Failed to clean up an isolated browser start (%s)", type(error).__name__)
            if created_task is not None:
                try:
                    self.desktop.end_session(created_task)
                except Exception as error:
                    logger.warning("Failed to release an isolated browser start task (%s)", type(error).__name__)

        tracking = {"on_task_created": remember_task} if url is not None else {}
        try:
            if (not self.desktop.approval_settings.scope_only
                    and policy.auto_approves_browser_start(self.browser_hosts)):
                desktop_session = self.desktop.auto_authorize_mcp_action(desktop_session, "browser_start", **tracking)
                self.state.audit("auto_approved_browser_start", "L2", "no_prompt", 0, detail=hosts)
            else:
                desktop_session = self.desktop.authorize_mcp_action(
                    desktop_session, "browser_start", "启动隔离浏览器", target, details, **tracking,
                )
            if profile_path is not None:
                self.verify_client(transport)
                if profile_path.resolve(strict=False) != profile_path:
                    raise ActionRejected("The isolated profile directory has been redirected.")
                profile_path.mkdir(parents=True, exist_ok=True)
            start_attempted = True
            result = self.browser.start(profile_path, headless=headless) if override else self.browser.start(profile_path)
            self.browser_grant = lease = secrets.token_urlsafe(24)
            self.browser_session = desktop_session
            self.browser_transport = self.desktop.transport
            response = {"lease": lease, "desktop_session": desktop_session, "profile": profile,
                        "profile_name": profile_name, "visible": not headless, **result}
            if url is not None:
                navigation = self.browser_action(lease, self.browser_url, (url,), False)
                if navigation.get("outcome") == "unknown":
                    return {"outcome": "unknown", "navigation": navigation}
                response["navigation"] = navigation
                if include_snapshot:
                    snapshot = self._browser_navigation_snapshot(lease)
                    response["snapshot"] = {"snapshot_id": snapshot["snapshot_id"], "elements": snapshot["elements"]}
                self.desktop.require_running()
                self.scoped_browser(lease)
                if hasattr(self.cancelled.request, "event"):
                    # The dispatcher rechecks cancellation and credentials before returning.
                    self.cancelled.request.rollback_browser_start = rollback
            complete = True
            return response
        finally:
            if url is not None and not complete:
                rollback()

    def scoped_browser(self, lease: str, *, allow_expired_task: bool = False, allow_closed: bool = False) -> IsolatedBrowser:
        self.desktop.require_scope("browser")
        record = (IsolatedLease(self.browser_grant, self.browser_session, self.browser_transport)
                  if self.browser_grant and self.browser_session else None)
        browser = BrowserExecutors(self.browser, self.tab_bridge).resolve(record, lease, self.desktop.transport)
        if browser is None:
            raise ActionRejected("There is no active isolated browser session for this authorization.")
        if not allow_expired_task:
            self.desktop.authorizations.valid_session(self.browser_session, self.desktop.transport)
        if not allow_closed and not browser.running:
            raise BrowserError.disconnected()
        return browser

    def end_session(self, desktop_session: str) -> dict:
        result = self.desktop.end_session(desktop_session)
        skey = self.desktop.session_key
        aid = self.desktop.agent_id or self.hub.resolve_agent_id(skey)
        if aid:
            self.hub.release_implicit_locks(aid, resource="foreground_input")
        if self.tab_bridge is not None:
            self.tab_bridge.leases.revoke(task=desktop_session, transport=self.desktop.transport)
        if self.shell is not None:
            self.shell.end_task(desktop_session)
        if self.browser and desktop_session == self.browser_session and self.desktop.transport == self.browser_transport:
            self._release_browser()
        return result

    def offer_fixture_tab(self, task, window_lease):
        bridge = self.tab_bridge
        if bridge is None or not isinstance(self.desktop.transport, str):
            raise ActionRejected("A private stateful MCP task is required.", code="tab_pairing_denied")
        self.desktop.require_scope("browser")
        grant = self.desktop._grant(window_lease)
        browser = self.observer.companion_browser(self.observer.window_info(grant.window["hwnd"]))
        if (grant.desktop_session != task or grant.background or browser is None
                or browser.family != bridge.fixture_browser):
            raise ActionRejected("Authorize the fixture window first.", code="tab_pairing_denied")
        owner = self.desktop.authorizations.valid_session(task, self.desktop.transport)
        return bridge.leases.offer(task, self.desktop.transport, window_lease, bridge.origin,
                                   owner.expires_at, browser=browser)

    def bind_real_tab(self, task, window_lease, origin, mcp_session):
        bridge = self.tab_bridge
        self.desktop.require_scope("browser")
        if (bridge is None or not mcp_session or self.desktop.transport is None
                or origin not in getattr(bridge, "origins", ())):
            raise TabError("tab_pairing_denied")
        grant = self.desktop._grant(window_lease)
        owner = self.desktop.authorizations.valid_session(task, self.desktop.transport)
        window = self.observer.window_info(grant.window["hwnd"])
        browser = self.observer.companion_browser(window)
        if (grant.desktop_session != task or grant.background or browser is None
                or not bridge.accepts_browser(browser)):
            raise TabError("tab_pairing_denied")
        foreground = self.observer.foreground_window()
        if not foreground or foreground.get("hwnd") != window["hwnd"]:
            raise TabError("foreground_changed")
        expires = min(owner.expires_at, grant.expires_at or owner.expires_at)
        if self.desktop.approval_settings.scope_only:
            token = bridge.request_bind(task, self.desktop.transport, window_lease, origin, expires,
                                        mcp_session, browser=browser)
            return {"state": "bound", "lease": token, "origin": origin, "browser": browser.family}
        with bridge.leases.lock:
            pairing = bridge.leases.offer(task, self.desktop.transport, window_lease, origin,
                                          expires, mcp_session, browser=browser)
            return {"state": "waiting_for_user", "lease": bridge.leases.lease.token,
                    "pairing_code": pairing, "expires_in": 60}

    def real_tab_action(self, operation, token, mcp_session, snapshot_id=None, ref=None, resume=False):
        bridge = self.tab_bridge
        if bridge is None or not mcp_session:
            raise TabError("tab_lease_revoked")
        record = bridge.leases.owned(token, self.desktop.transport, mcp_session)
        if BrowserExecutors(self.browser, bridge).resolve(record, token, self.desktop.transport) is None:
            raise TabError("tab_lease_revoked")
        if operation == "revoke":
            bridge.leases.revoke(mcp_session=mcp_session, task=record.task)
            return {"revoked": True}
        if record.connection is None:
            return {"state": "waiting_for_user", "reason": "pairing_required"}
        window = self.desktop._grant(record.window_lease).window
        def in_native_dialog(foreground):
            if not foreground or foreground.get("owner_hwnd") != window["hwnd"]:
                return False
            if foreground["class_name"] == "#32770":
                return True
            return record.browser is not None and self.observer.companion_browser(foreground) == record.browser

        foreground = self.observer.foreground_window()
        waiting = {"state": "waiting_for_user", "reason": "native_dialog", "resume_with": "snapshot"}
        if in_native_dialog(foreground):
            bridge.waiting_token = token
            bridge.snapshot_id = None
        if bridge.waiting_token == token:
            if not resume or operation != "snapshot" or not foreground or foreground["hwnd"] != window["hwnd"]:
                return waiting
            if record.browser is not None and self.observer.companion_browser(foreground) != record.browser:
                raise TabError("viewport_unverified")
            value = self.fixture_tab_action("snapshot")
            self.observer.fixture_viewport(window["hwnd"], bridge.snapshot_title, cancelled=self.cancelled.is_set)
            bridge.waiting_token = None
            return value
        result = self.fixture_tab_action(operation, snapshot_id, ref)
        if operation == "click" and in_native_dialog(self.observer.foreground_window()):
            bridge.waiting_token = token
            bridge.snapshot_id = None
            return {**result, **waiting}
        return result

    def fixture_tab_action(self, operation, snapshot_id=None, element_ref=None):
        bridge = self.tab_bridge
        if bridge is None:
            raise TabError("tab_lease_revoked")
        lease = bridge.leases.current()

        def check():
            self.desktop.require_running()
            self.desktop.require_scope("browser")
            if self.desktop.transport != lease.transport or bridge.leases.current() != lease:
                raise TabError("tab_lease_revoked")
            self.desktop.authorizations.valid_session(lease.task, lease.transport)
            window_grant = self.desktop._grant(lease.window_lease)
            if lease.browser is not None:
                current = self.observer.window_info(window_grant.window["hwnd"])
                if self.observer.companion_browser(current) != lease.browser:
                    raise TabError("viewport_unverified")

        check()
        if operation == "snapshot":
            result = bridge.snapshot(lease)
            check()
            return result
        if operation == "revoke":
            bridge.leases.revoke(transport=lease.transport, task=lease.task)
            return {"revoked": True}
        if operation != "click":
            raise TabError("tab_protocol_error")
        bridge.check_snapshot(lease, snapshot_id, element_ref)
        if bridge.title is None:
            # Button scripts can have side effects even without an HTML form.
            self.desktop.approve("确认 Chrome 标签页操作", lease.origin, "单击已绑定的页面元素",
                                 risk="L3", scope="sensitive_actions")
            check()

        def commit(deliver):
            with bridge.leases.lock:
                self.desktop.require_running()
                if bridge.leases.current() != lease:
                    raise TabError("tab_lease_revoked")
                return deliver()

        return self.desktop.click_fixture_tab(
            lease.window_lease, bridge.snapshot_title if bridge.title is None else bridge.title,
            lambda rect: bridge.target(lease, snapshot_id, element_ref, rect), check, commit,
            browser=lease.browser,
        )

    def _check_full_task(self, task: str) -> None:
        self.desktop.require_running()
        self.desktop._full_task(task)
        if self.cancelled.is_set():
            raise ActionRejected("The operation was cancelled.", code="operation_cancelled")

    def shell_run(self, task: str, engine: str, command: str, cwd: str | None, timeout_s: int | None) -> dict:
        self.desktop.require_scope("shell")
        if self.full_access is None or self.shell is None:
            raise ActionRejected("Shell requires the locally activated full-access instance.", code="full_access_required")
        self._check_full_task(task)
        folder = (fixed_path(cwd).resolve(strict=True) if cwd is not None else
                  next(iter(self.full_files.roots), Path.home()))
        if not folder.is_dir() or any(folder.is_relative_to(path) for path in self.shell.protected):
            raise ActionRejected("The Shell working directory is protected or unavailable.", code="shell_cwd_denied")

        def live():
            try:
                self._check_full_task(task)
                return True
            except (ActionRejected, DesktopAuthorizationError):
                return False

        return self.shell.run(task, engine, command, folder, timeout_s, live)

    def filesystem(self, task: str, operation: str, path: str, destination: str | None, text: str | None) -> dict:
        self.desktop.require_scope("filesystem")
        if operation == "delete":
            self.desktop.require_scope("destructive_delete")
        if self.full_access is None or self.full_files is None:
            raise ActionRejected("File access requires the locally activated full-access instance.",
                                 code="full_access_required")
        if not self.full_files.roots:
            raise ActionRejected("Configure data_roots locally before using file tools.", code="data_roots_not_configured")

        def confirm_delete(target, category):
            started = time.monotonic()
            self.desktop.approve("一次性批准永久删除", str(target), f"{category} · 此操作不可撤销", risk="L3",
                                 scope="destructive_delete")
            return time.monotonic() - started < 25

        return self.full_files.run(operation, path, destination, text, lambda: self._check_full_task(task), confirm_delete)

    def browser_url(self, lease: str, url: str) -> dict[str, Any]:
        browser = self.scoped_browser(lease)
        browser.validate_navigation(url)
        self.desktop.authorize_mcp_action(
            self.browser_session, "browser_navigation", "打开网页",
            urlsplit(url).hostname or "无效目标", url,
        )
        self.desktop.require_running()
        return self.scoped_browser(lease).navigate(url)

    def _browser_navigation_snapshot(self, lease: str) -> dict:
        snapshot = self.browser_snapshot(lease, False, None)
        self.desktop.require_running()
        self.scoped_browser(lease)
        if not snapshot.get("snapshot_id"):
            raise BrowserError("The page snapshot could not bind element references.", code="browser_snapshot_failed")
        return snapshot

    def browser_navigate(self, lease: str, url: str, return_delta: bool, include_snapshot: bool) -> dict:
        navigation = self.browser_action(lease, self.browser_url, (url,), return_delta)
        if not include_snapshot or navigation.get("outcome") == "unknown":
            return navigation
        try:
            return {**navigation, "snapshot": self._browser_navigation_snapshot(lease)}
        except BrowserError as error:
            return {
                **navigation,
                "snapshot_error": {"code": error.code or "browser_snapshot_failed", "message": str(error)[:240]},
            }

    def browser_action(self, lease: str, action, args: tuple, return_delta: bool) -> dict:
        browser = self.scoped_browser(lease)
        mark = browser.watchdog_mark()
        before = browser.delta_state() if return_delta else None
        try:
            result = action(lease, *args)
        except BrowserError as error:
            if error.outcome_unknown:
                raise
            try:
                events = browser.watchdog_result(mark, action_started=True)
            except BrowserError as watchdog_error:
                if watchdog_error.outcome_unknown:
                    raise
                raise error from watchdog_error
            if any(event["event"] == "download" for event in events):
                raise BrowserError("A page-triggered download was blocked. Inspect the page before continuing.",
                                   code="browser_page_download_blocked", outcome_unknown=True) from error
            if events:
                raise BrowserError("A page dialog was dismissed. Inspect the page before continuing.",
                                   code="browser_dialog_dismissed", outcome_unknown=True) from error
            raise
        if return_delta:
            time.sleep(0.15)
            try:
                after = self.scoped_browser(lease).delta_state()
            except (ActionRejected, DesktopAuthorizationError, BrowserError):
                after = {}
            result = {**result, "delta": action_delta(before, after)}
        try:
            events = browser.watchdog_result(mark, action_started=True)
        except BrowserError as error:
            raise BrowserError(str(error), code=error.code or "browser_watchdog_unavailable",
                               outcome_unknown=True) from error
        return {**result, "watchdog": events, "outcome": "unknown"} if events else result

    def browser_snapshot(
        self, lease: str, include_console_errors: bool, network_idle_timeout_ms: int | None,
        selector: tuple[str, str] | None = None,
    ) -> dict:
        def check():
            self.desktop.require_running()
            return self.scoped_browser(lease)

        browser = check()
        mark = browser.watchdog_mark()
        try:
            return browser.snapshot(include_console_errors, network_idle_timeout_ms, check=check, selector=selector)
        finally:
            browser.watchdog_result(mark)

    def browser_run(self, url: str, desktop_session: str, selector: tuple[str, str] | None) -> dict:
        self.desktop.require_scope("browser")
        if self.browser is None:
            raise ActionRejected("Configure browser_allowed_hosts locally to enable the isolated browser.")
        route = self.browser_routes.get(url)
        if route == "real_tab":
            self.browser.validate_navigation(url)
            raise BrowserError("The local route recommends an explicit Chrome tab handoff.",
                               code="browser_real_tab_route")
        if route:
            self.browser.validate_navigation(url)
        started = self.start_browser(desktop_session, "persistent_isolated", profile_name=route) if route else (
            self.start_browser(desktop_session))
        lease = started["lease"]
        try:
            navigation = self.browser_action(lease, self.browser_url, (url,), False)
            if navigation.get("outcome") == "unknown":
                return navigation
            return {"navigation": navigation, "snapshot": self.browser_snapshot(lease, False, None, selector)}
        finally:
            self._release_browser()

    def browser_download(self, lease: str, url: str) -> dict[str, Any]:
        browser = self.scoped_browser(lease)
        browser.validate_download(url)
        session = self.desktop.authorize_mcp_action(
            self.browser_session, "browser_download", "下载 HTTPS 文件",
            urlsplit(url).hostname or "无效目标", url,
            scoped_to=(sha256(url.encode("utf-8")).hexdigest(),)
            if self.state.config.get("enable_scoped_approvals") is True else None,
        )
        def check():
            self.desktop.require_running()
            self.scoped_browser(lease)

        check()
        return {**self.scoped_browser(lease).download(url, check=check), "desktop_session": session}

    def close_browser(self, lease: str) -> dict[str, Any]:
        self.scoped_browser(lease, allow_expired_task=True, allow_closed=True)
        try:
            self.scoped_browser(lease, allow_closed=True)
        except DesktopAuthorizationError:
            # Only the original transport can request cleanup. Its next task must
            # not implicitly authorize closing a browser from a revoked task.
            self.desktop.approve(
                "关闭已失效任务的隔离浏览器", "独立 Chromium", "结束会话并停止浏览器", scope="browser",
            )
            self.scoped_browser(lease, allow_expired_task=True, allow_closed=True)
        else:
            self.desktop.authorize_mcp_action(
                self.browser_session, "browser_close", "关闭隔离浏览器", "独立 Chromium", "结束会话并停止浏览器",
            )
            self.scoped_browser(lease, allow_closed=True)
        self.desktop.require_running()
        return self._release_browser()

    def _release_browser(self) -> dict[str, Any]:
        self.browser_grant = self.browser_session = self.browser_transport = None
        return self.browser.close()

    def browser_write(self, lease: str, method: str, action: str, details: str, *args):
        browser = self.scoped_browser(lease)
        observed = browser.snapshot()
        url = observed.get("url", "")
        target = urlsplit(url).hostname or "独立 Chromium"
        if method == "scroll" and (not args or not args[0]):
            raise BrowserError("Scroll distance must be nonzero.")
        binding = None
        high_risk_delete = False
        sensitive_web_action = False
        if method == "click_role":
            binding = browser.bind_role(*args)
            high_risk_delete = is_high_risk_delete_action(args[0], args[1])
            sensitive_web_action = is_sensitive_web_action(args[1])
        elif method == "type_label":
            binding = browser.bind_label(args[0])
        elif method in {"click_ref", "type_ref"}:
            snapshot_id, element_ref = args[0], args[1]
            binding = browser.bind_ref(snapshot_id, element_ref, "click" if method == "click_ref" else "type")
            name = browser.ref_name(snapshot_id, element_ref)
            high_risk_delete = is_high_risk_delete_action(name, name)
            sensitive_web_action = is_sensitive_web_action(name)
        try:
            capability = {
                "scroll": "browser_scroll",
                "click_role": "browser_click",
                "type_label": "browser_type",
                "click_ref": "browser_click",
                "type_ref": "browser_type",
            }.get(method)
            if high_risk_delete:
                self.desktop.approve("确认删除用户数据", target, f"{action} · {details}", risk="L3",
                                     scope="destructive_delete")
            elif sensitive_web_action:
                self.desktop.approve("确认敏感网页操作", target, f"{action} · {details}", risk="L3",
                                     scope="sensitive_actions")
            elif capability is not None:
                self.desktop.authorize_mcp_action(
                    self.browser_session, capability, action, target, details,
                )
            else:
                raise ActionRejected("The isolated browser action is unsupported.")
            if browser.snapshot().get("url", "") != url:
                raise ActionRejected("The isolated page changed after confirmation.")
            self.scoped_browser(lease)
            self.desktop.require_running()
            if binding is not None:
                return getattr(browser, method)(*args, binding=binding)
            return getattr(browser, method)(*args)
        finally:
            if binding is not None:
                try:
                    browser.release_target(binding)
                except BrowserError as error:
                    logger.warning("Failed to release an isolated browser target (%s)", error.code or "browser_failed")


    def _browser_batch_gate(self, browser: IsolatedBrowser, snapshot_id: str, element_ref: str) -> None:
        name = browser.ref_name(snapshot_id, element_ref)
        if is_high_risk_delete_action(name, name) or is_sensitive_web_action(name):
            raise BrowserError("A high-risk or sensitive web action stopped this batch.",
                               code="browser_batch_blocked")

    def _browser_wait(self, lease: str, step: dict, snapshot_id: str | None) -> dict:
        browser = self.scoped_browser(lease)
        element_ref = step.get("element_ref")
        target = step.get("text")
        if element_ref:
            target = browser.ref_name(snapshot_id, element_ref)
        if not target:
            raise BrowserError("wait_for needs text or element_ref.", code="browser_batch_invalid")
        want_appear = step.get("state", "appear") == "appear"
        deadline = time.monotonic() + step.get("timeout_ms", 3000) / 1000

        def check():
            self.desktop.require_running()
            return self.scoped_browser(lease)

        while (remaining_ms := int((deadline - time.monotonic()) * 1000)) > 0:
            browser = check()
            if element_ref:
                matched = (target in browser.snapshot(check=check)["accessibility_tree"]) == want_appear
            else:
                matched = browser.text_matches(target, want_appear, min(100, remaining_ms), check=check)
            check()
            if matched:
                return {"matched": True, "text": target}
            time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        raise BrowserError("The wait condition timed out.", code="browser_batch_timeout")

    def browser_batch(self, lease: str, snapshot_id: str | None, steps: list[dict]) -> dict:
        """Run deterministic isolated-browser steps with a fail-closed circuit breaker."""
        browser = self.scoped_browser(lease)
        if not 1 <= len(steps) <= 8:
            raise BrowserError("A browser batch needs between one and eight steps.", code="browser_batch_invalid")
        if snapshot_id is None and any(step.get("element_ref") for step in steps):
            raise BrowserError("Supply snapshot_id with referenced batch steps.", code="browser_batch_invalid")
        completed: list[dict] = []
        failed_index: int | None = None
        reason: dict | None = None
        for index, step in enumerate(steps):
            action = step["action"]
            try:
                self.desktop.require_running()
                if step.get("element_ref") and snapshot_id is None:
                    raise BrowserError("Read a fresh snapshot and use its references in a new call.",
                                       code="browser_ref_stale")
                if action == "navigate":
                    if not step.get("url"):
                        raise BrowserError("A navigate step needs url.", code="browser_batch_invalid")
                    result = self.browser_action(lease, self.browser_url, (step["url"],), False)
                    snapshot_id = None
                elif action == "wait_for":
                    result = self._browser_wait(lease, step, snapshot_id)
                elif action == "click":
                    if not step.get("element_ref"):
                        raise BrowserError("A click step needs element_ref.", code="browser_batch_invalid")
                    self._browser_batch_gate(browser, snapshot_id, step["element_ref"])
                    result = self.browser_action(
                        lease, self.browser_write,
                        ("click_ref", "点击网页控件", f"ref {step['element_ref']}", snapshot_id, step["element_ref"]),
                        False,
                    )
                elif action == "type":
                    if not step.get("element_ref") or "text" not in step:
                        raise BrowserError("A type step needs element_ref and text.", code="browser_batch_invalid")
                    self._browser_batch_gate(browser, snapshot_id, step["element_ref"])
                    result = self.browser_action(
                        lease, self.browser_write,
                        ("type_ref", "填写网页输入框", f"ref {step['element_ref']}",
                         snapshot_id, step["element_ref"], step["text"]), False,
                    )
                elif action == "scroll":
                    if not step.get("delta_y"):
                        raise BrowserError("A scroll step needs a nonzero delta_y.", code="browser_batch_invalid")
                    result = self.browser_action(
                        lease, self.browser_write,
                        ("scroll", "滚动网页", str(step["delta_y"]), step["delta_y"]), False,
                    )
                elif action == "snapshot":
                    result = self.browser_snapshot(lease, False, None)
                else:
                    raise BrowserError("Unsupported batch action.", code="browser_batch_invalid")
                if result.get("outcome") == "unknown":
                    return {"completed_steps": completed, "failed_index": index, "snapshot": {},
                            "reason": {"code": "action_outcome_unknown",
                                       "message": "Inspect the page before continuing."},
                            "outcome": "unknown", "watchdog": result.get("watchdog", [])}
                completed.append({"action": action, **result})
            except (BrowserError, ActionRejected, DesktopAuthorizationError) as error:
                failed_index = index
                reason = {"code": getattr(error, "code", None) or "browser_batch_failed",
                          "message": str(error)[:240]}
                if reason["code"] == "scope_not_granted":
                    reason.update(outcome="not_executed", retryable=False, next="local_restart")
                if getattr(error, "outcome_unknown", False):
                    return {"completed_steps": completed, "failed_index": index, "reason": reason,
                            "snapshot": {}, "outcome": "unknown"}
                break
        try:
            fresh = self.browser_snapshot(lease, False, None)
        except (BrowserError, ActionRejected, DesktopAuthorizationError):
            fresh = {}
        return {"completed_steps": completed, "failed_index": failed_index,
                "reason": reason, "snapshot": fresh}

    def browser_handoff(self, lease: str, resume: bool = False, reason: str = "human_takeover") -> dict[str, Any]:
        browser = self.scoped_browser(lease)
        if not resume:
            request = browser.begin_handoff(reason)
            return {**request, "paused": True}
        result = browser.finish_handoff()
        try:
            fresh = self.browser_snapshot(lease, False, None)
        except (BrowserError, ActionRejected) as error:
            fresh = {"error": getattr(error, "code", None) or "browser_snapshot_failed", "message": str(error)[:240]}
        return {**result, "paused": False, "snapshot": fresh}


def prepare_desktop_screenshot(
    data: bytes, metadata: dict, image_format: ScreenshotFormat | None, quality: int, max_edge: int | None,
) -> tuple[bytes, dict]:
    """Encode only the outbound raster and retain the capture coordinate space for OCR."""
    edge = DEFAULT_IMAGE_MAX_EDGE if max_edge is None and image_format != "png" else max_edge
    try:
        if image_format is None:
            encoded, (width, height), image_format = encode_capture_auto(data, quality, edge)
        else:
            encoded, (width, height) = encode_capture(data, image_format, quality, edge)
    except (OSError, ValueError) as error:
        raise WindowsObservationError("capture_failed", "The approved screenshot could not be encoded.") from error
    source_width = metadata.get("width", width)
    source_height = metadata.get("height", height)
    result = {**metadata, "width": width, "height": height, "capture_size": [source_width, source_height],
              "image_format": image_format}
    if scale := metadata.get("pixel_to_screen_scale"):
        result["pixel_to_screen_scale"] = [scale[0] * source_width / width, scale[1] * source_height / height]
    return encoded, result
