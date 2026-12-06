"""MCP transport and authorized control tools."""

from contextlib import asynccontextmanager, nullcontext
from contextvars import ContextVar
from functools import partial
import json
import logging
import os
from pathlib import Path
import re
import secrets
import time
from typing import Annotated, Any, Literal

from mcp.server import MCPServer
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import TextContent, ToolAnnotations
from mcp.server.mcpserver.utilities.types import Image
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import BaseModel, ConfigDict, Field
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.responses import JSONResponse, Response

from . import SERVER_NAME, VERSION
from .adapter_registry import ADAPTER_KEY
from .approval import FULL_ACCESS_STOP_HOTKEY_LABEL, STOP_HOTKEY_LABEL
from .batch_control import BatchStep, require_visible, run_batch, wait_for
from .browser import SNAPSHOT_TEXT_ROLES
from .capture_worker import wgc_available
from .clipboard import clipboard_text
from .core import BrowserProfile, Controls, ExecutionError, ExecutionReceipt, client_generation, prepare_desktop_screenshot
from .desktop_auth import CapabilityScope, ClientScope, DesktopAuthorizationError, DesktopTransport, MCP_SESSION_TIMEOUT_SECONDS

MCP_TRANSPORT_IDLE_SECONDS = 300
"""Idle lifetime for both stateful MCP pools, independent of task authorization."""
from .gemini_compat import google_compatibility, is_google_client
from .full_access import FullAccess
from .full_access_files import TEXT_BYTES
from .endpoint import ENDPOINT
from .image_encoding import DEFAULT_IMAGE_QUALITY, ScreenshotFormat
from .input_devices import ActionRejected
from .local_tools import PS_READ_OPERATIONS, powershell
from .oauth import OAuthEndpoints, OAuthServer, resolve_public_mcp_url
from .screen_marks import annotate_capture, ocr_marks, uia_marks
from .state import CLIENT_CREDENTIALS, LocalState
from .tool_profiles import REAL_TAB_PROFILE, ToolProfile
from .transport_trace import TRACE_PROTOCOLS, IdleSessionWatcher, TransportTrace


Token = Annotated[str, Field(min_length=12, max_length=100)]
Selector = Annotated[str, Field(min_length=1, max_length=240)]
AutomationId = Annotated[str, Field(min_length=1, max_length=128)]
CoordinateSpace = Literal["pixel", "normalized_1000"]
ElementReference = Annotated[str, Field(pattern=r"^e(?:_[A-Za-z0-9_-]{16}|[1-9]|[1-3][0-9]|4[0-8])$")]
BrowserElementReference = Annotated[str, Field(pattern=r"^e(?:[1-9]|[1-5][0-9]|6[0-4])$")]


class UIASelector(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Selector | None = None
    automation_id: AutomationId | None = None
    control_type: Annotated[str, Field(min_length=1, max_length=32)] | None = None

    def criteria(self) -> tuple[str | None, str | None, str | None]:
        if not (self.name or self.automation_id or self.control_type):
            raise ToolError("Provide at least one UIA selector criterion.")
        return self.name, self.automation_id, self.control_type


class BrowserTextSelector(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Annotated[str, Field(min_length=1, max_length=30)]
    name: Selector


ShortText = Annotated[str, Field(min_length=1, max_length=512)]
DesktopText = Annotated[str, Field(min_length=1, max_length=2048)]
FillText = Annotated[str, Field(min_length=1, max_length=1500)]
BrowserProfileName = Annotated[str, Field(pattern=r"^[a-z0-9_-]{1,32}$")]


class BrowserBatchStep(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["navigate", "wait_for", "type", "click", "scroll", "snapshot"]
    url: Annotated[str, Field(max_length=1500)] | None = None
    text: ShortText | None = None
    element_ref: BrowserElementReference | None = None
    delta_y: Annotated[int, Field(ge=-1200, le=1200)] | None = None
    state: Literal["appear", "disappear"] = "appear"
    timeout_ms: Annotated[int, Field(ge=100, le=5000)] = 3000


class BatchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


RuntimeId = Annotated[list[Annotated[int, Field(ge=-2147483648, le=2147483647)]], Field(min_length=1, max_length=32)]
OcrRegion = Annotated[list[Annotated[int, Field(strict=True, ge=0, le=1536)]], Field(min_length=4, max_length=4)]


class BatchClick(BatchInput):
    action: Literal["click_element"]
    name: Selector | None = None
    automation_id: AutomationId | None = None
    element_ref: ElementReference | None = None
    observation: Token | None = None
    runtime_id: RuntimeId | None = None
    selector: UIASelector | None = None


class BatchFill(BatchInput):
    action: Literal["fill_field"]
    text: FillText
    name: Selector | None = None
    automation_id: AutomationId | None = None


class BatchKey(BatchInput):
    action: Literal["press_keys"]
    key: Annotated[str, Field(min_length=1, max_length=64)]


class BatchWait(BatchInput):
    action: Literal["wait_until"]
    selector: UIASelector
    seconds: Annotated[int, Field(ge=1, le=8)] = 4
    expected: Literal["appear", "disappear"] = "appear"


class BatchVerify(BatchInput):
    action: Literal["verify_action"]
    selector: UIASelector
    expected: Literal["appear", "disappear"] = "appear"


class BatchWaitFor(BatchInput):
    action: Literal["wait_for"]
    title_contains: ShortText | None = None
    selector: UIASelector | None = None
    timeout_ms: Annotated[int, Field(ge=50, le=8000)] = 2000
    settle_ms: Annotated[int, Field(ge=0, le=500)] = 100


class BatchOcr(BatchInput):
    action: Literal["read_window_ocr"]
    ocr_region: OcrRegion | None = None


class BatchPaste(BatchInput):
    action: Literal["paste_text"]
    text: DesktopText
    submit: bool = False
    verify_readback: bool = True


class PostObservation(BatchInput):
    mode: Literal["summary", "uia_delta", "ocr_region", "none"] = "summary"
    settle_ms: Annotated[int, Field(ge=0, le=500)] = 100
    ocr_region: OcrRegion | None = None

    def options(self):
        if (self.ocr_region is not None) != (self.mode == "ocr_region"):
            raise ToolError("Supply ocr_region exactly when post_observation mode is ocr_region.")
        return self.mode, self.settle_ms, self.ocr_region


BatchAction = Annotated[
    BatchClick | BatchFill | BatchKey | BatchWait | BatchVerify | BatchWaitFor | BatchOcr | BatchPaste,
    Field(discriminator="action"),
]


WheelSteps = Annotated[int, Field(ge=-8, le=8)]
DragPath = Annotated[list[tuple[int, int]], Field(min_length=2, max_length=24)]
ScreenshotQuality = Annotated[int, Field(strict=True, ge=1, le=100)]
ScreenshotEdge = Annotated[int, Field(strict=True, ge=256, le=1536)]
UIADepth = Annotated[int, Field(strict=True, ge=0, le=18)]
Filename = Annotated[str, Field(min_length=1, max_length=80)]
MountLabel = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$")]
logger = logging.getLogger(__name__)
_TRACE_METHODS = {b"server/discover", b"tools/list", b"tools/call", b"ping"}
_TRACE_STATE_KEY = "_gemini_connector_tool"
_CLIENT_STATE_KEY = "_gemini_authenticated_client"
_DIRECT_CONNECTOR_TOOLS = frozenset({
    "get_status", "get_audit_log", "emergency_stop",
    "agent_register", "hub_lock", "hub_mail", "hub_task", "hub_dispatch",
})


_CONNECTOR_TOOL: ContextVar[ExecutionReceipt | None] = ContextVar("connector_tool", default=None)
_CLIENT_SCOPE: ContextVar[ClientScope | None] = ContextVar("client_scope", default=None)


async def _bind_authenticated_client(ctx: ServerRequestContext, call_next: CallNext) -> HandlerResult:
    scope = getattr(ctx.request, "scope", None) or {}
    client = (scope.get("state") or {}).get(_CLIENT_STATE_KEY)
    saved = _CLIENT_SCOPE.set(client if isinstance(client, ClientScope) else None)
    try:
        return await call_next(ctx)
    finally:
        _CLIENT_SCOPE.reset(saved)


async def _record_connector_tool(ctx: ServerRequestContext, call_next: CallNext) -> HandlerResult:
    if ctx.method != "tools/call":
        return await call_next(ctx)
    # Each legacy transport can dispatch requests from a long-lived session task.
    # Bind the trace from this request's HTTP metadata, never from that task's context.
    scope = getattr(ctx.request, "scope", None) or {}
    attempt = (scope.get("state") or {}).get(_TRACE_STATE_KEY)
    if not isinstance(attempt, ExecutionReceipt):
        return await call_next(ctx)
    name = (ctx.params or {}).get("name")
    direct_tool = isinstance(name, str) and name in _DIRECT_CONNECTOR_TOOLS
    # Direct tools do not enter Controls.run. A handler error on those paths
    # does not prove whether the function ran before returning the error.
    attempt.name = name if direct_tool else None
    attempt.outcome = "unknown" if direct_tool else "not_executed"
    trace_token = _CONNECTOR_TOOL.set(attempt)
    try:
        result = await call_next(ctx)
        if direct_tool and isinstance(result, dict) and not result.get("isError"):
            attempt.outcome = "success"
        return result
    finally:
        _CONNECTOR_TOOL.reset(trace_token)


class BearerGate:
    def __init__(self, app, google_app, token: str, hosts: list[str], origins: list[str],
                 close_desktop_transport, trace=None, connector_status=None, client_credentials=None,
                 trace_tools=(), full_access: FullAccess | None = None, tab_bridge=None,
                 oauth: OAuthServer | None = None, hub_local_token: str | None = None,
                 admin_status_handler=None, admin_release_locks_handler=None,
                 admin_cancel_dispatches_handler=None):
        self.app = app
        self.google_app = google_app
        self.oauth = oauth
        self.mcp_paths = oauth.endpoints.mcp_paths if oauth is not None else frozenset({"/mcp"})
        # The SDK's own idle expiry is a confirmed session termination, the same as an
        # explicit DELETE -- so this listener must release leases whether or not
        # trace_mcp_transport (off by default in production) is enabled. It is kept
        # as its own always-on filter, independent of self.trace below.
        self.idle_watcher = IdleSessionWatcher(close_desktop_transport)

        @asynccontextmanager
        async def lifespan(_):
            # The trace consumes fixed SDK lifecycle messages before the
            # full-access filter removes raw SDK details from stderr.
            with (self.idle_watcher.session_logging(),
                  tab_bridge.listen() if tab_bridge is not None else nullcontext(),
                  self.trace.session_logging() if self.trace is not None else nullcontext(),
                  full_access.redact_sdk_logs() if full_access is not None else nullcontext()):
                async with app.router.lifespan_context(app), google_app.router.lifespan_context(google_app):
                    yield

        self.lifecycle = Starlette(lifespan=lifespan)
        self.expected = b"Bearer " + token.encode("ascii")
        self.hub_expected = b"Bearer " + hub_local_token.encode("ascii") if hub_local_token else None
        self.admin_status_handler = admin_status_handler
        self.admin_release_locks_handler = admin_release_locks_handler
        self.admin_cancel_dispatches_handler = admin_cancel_dispatches_handler
        self.full_access = full_access
        self.client_credentials = client_credentials
        self.client_sessions: dict[str, ClientScope] = {}
        self.hosts = {host.encode("ascii") for host in hosts}
        oauth_hosts = set(self.hosts)
        if oauth is not None:
            public_netloc = oauth.endpoints.origin.split("://", 1)[-1]
            if public_netloc:
                oauth_hosts.add(public_netloc.encode("ascii"))
        self.oauth_hosts = frozenset(oauth_hosts)
        self.origins = {origin.encode("ascii") for origin in origins}
        self.close_desktop_transport = close_desktop_transport
        self.trace = TransportTrace(trace, trace_tools) if trace is not None else None
        self.connector_status = connector_status
        self._report(self.connector_status, {"stage": "waiting"})

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.lifecycle(scope, receive, send)
            return
        if self.full_access is not None:
            with self.full_access.scope_logs():
                await self._http(scope, receive, send)
            return
        await self._http(scope, receive, send)

    async def _http(self, scope, receive, send):
        headers = Headers(scope=scope)
        if self.oauth is not None and self.oauth.handles_path(scope["path"]):
            hosts = headers.getlist("host")
            if len(hosts) > 1:
                await Response(status_code=400)(scope, receive, send)
                return
            if not hosts or hosts[0].encode("latin-1") not in self.oauth_hosts:
                await Response(status_code=421)(scope, receive, send)
                return
            await self.oauth.handle_http(scope, receive, send)
            return

        values = headers.getlist("authorization")
        presented = values[0].encode("latin-1") if len(values) == 1 else b""
        is_hub_local = bool(self.hub_expected is not None and secrets.compare_digest(presented, self.hub_expected))
        if scope["path"] in {"/_hub/admin/status", "/_hub/admin/release-all-locks", "/_hub/admin/cancel-all-dispatches"}:
            hosts = headers.getlist("host")
            origins = headers.getlist("origin")
            if len(hosts) > 1 or len(origins) > 1:
                await Response(status_code=400)(scope, receive, send)
                return
            if not hosts or hosts[0].encode("latin-1") not in self.hosts:
                await Response(status_code=421)(scope, receive, send)
                return
            if origins and origins[0].encode("latin-1") not in self.origins:
                await Response(status_code=403)(scope, receive, send)
                return
            if not is_hub_local:
                await Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
                return
            method = scope["method"]
            if scope["path"] == "/_hub/admin/status":
                if method != "GET":
                    await Response(status_code=405)(scope, receive, send)
                    return
                payload = self.admin_status_handler() if self.admin_status_handler else {"ok": True}
                await JSONResponse(payload)(scope, receive, send)
                return
            if method != "POST":
                await Response(status_code=405)(scope, receive, send)
                return
            if scope["path"] == "/_hub/admin/release-all-locks":
                payload = self.admin_release_locks_handler() if self.admin_release_locks_handler else {"ok": True, "released": 0}
                await JSONResponse(payload)(scope, receive, send)
                return
            payload = self.admin_cancel_dispatches_handler() if self.admin_cancel_dispatches_handler else {"ok": True, "canceled": 0}
            await JSONResponse(payload)(scope, receive, send)
            return

        if self.full_access is not None:
            client = self.full_access.authenticate(presented)
            bearer_valid = client is not None
        else:
            client = self._named_client(presented) if self.client_credentials else None
            bearer_valid = client is not None if self.client_credentials else secrets.compare_digest(presented, self.expected)
        if not bearer_valid and is_hub_local and self.full_access is None and not self.client_credentials:
            bearer_valid = True
        if not bearer_valid and self.oauth is not None:
            oauth_record = self.oauth.authenticate_bearer(presented)
            if oauth_record is not None:
                bearer_valid = True
                client = self.full_access.principal() if self.full_access is not None else None
        google_client = is_google_client(headers)
        response, rejection = self._gate(scope["path"], headers, bearer_valid)
        if response is None and scope["path"] != "/mcp" and scope["path"] in self.mcp_paths:
            scope = {**scope, "path": "/mcp"}
        if response is None and client is not None:
            sessions = headers.getlist("mcp-session-id")
            if sessions and (len(sessions) != 1
                             or (self.full_access is not None and not re.fullmatch(r"[a-f0-9]{32}", sessions[0]))
                             or self.client_sessions.get(sessions[0]) != client):
                response, rejection = Response(status_code=404), "client_session_unavailable"
            else:
                scope = {**scope, "state": {**scope.get("state", {}), _CLIENT_STATE_KEY: client}}
                send = self._client_session_sender(send, client, scope["method"], sessions[0] if sessions else None)
        app = response if response is not None else self.google_app if google_client else self.app
        connector_status = self.connector_status if google_client and bearer_valid else None
        if self.trace is not None:
            await self.trace.request(
                partial(self._dispatch, app, client, rejection, connector_status),
                scope, receive, send, pool="google" if google_client else "ordinary",
                authorized=bearer_valid, rejection=rejection,
            )
            return
        await self._dispatch(app, client, rejection, connector_status, scope, receive, send)

    async def _dispatch(self, app, client, rejection, connector_status, scope, receive, send, *, request_id=None):
        if scope["method"] == "POST" and connector_status is not None:
            await self._report_connector_post(app, scope, receive, send, rejection, connector_status, request_id)
            return
        if rejection is None and client is None and scope["method"] == "DELETE":
            session = next((value for name, value in scope["headers"] if name.lower() == b"mcp-session-id"), None)
            if session is not None:
                async def send_and_close(message):
                    if message["type"] == "http.response.start" and message["status"] in {200, 204}:
                        self.close_desktop_transport(session.decode("ascii"))
                    await send(message)

                await app(scope, receive, send_and_close)
                return
        await app(scope, receive, send)

    def _named_client(self, presented: bytes) -> ClientScope | None:
        if len(presented) != 50 or not presented.startswith(b"Bearer "):
            return None
        matches = []
        for label in CLIENT_CREDENTIALS:
            value = self.client_credentials(label)
            if value is not None and secrets.compare_digest(presented, b"Bearer " + value.encode("ascii")):
                matches.append(ClientScope(label, client_generation(value)))
        return matches[0] if len(matches) == 1 else None

    def _client_session_sender(self, send, client: ClientScope, method: str, current: str | None):
        async def wrapped(message):
            if message["type"] == "http.response.start" and message["status"] in {200, 204}:
                if method == "DELETE" and current:
                    self.client_sessions.pop(current, None)
                elif method == "POST" and current is None:
                    session = next((value.decode("ascii") for key, value in message.get("headers", ())
                                    if key.lower() == b"mcp-session-id"), None)
                    if session:
                        if len(self.client_sessions) >= 128:
                            self.client_sessions.pop(next(iter(self.client_sessions)))
                        self.client_sessions[session] = client
            await send(message)
        return wrapped

    def _gate(self, path: str, headers: Headers, bearer_valid: bool) -> tuple[Response | None, str | None]:
        if path not in self.mcp_paths:
            return Response(status_code=404), "path"
        if not bearer_valid:
            challenge = self.oauth.www_authenticate_header() if self.oauth is not None else "Bearer"
            return Response(status_code=401, headers={"WWW-Authenticate": challenge}), "bearer"
        hosts = headers.getlist("host")
        origins = headers.getlist("origin")
        if len(hosts) > 1 or len(origins) > 1:
            return Response(status_code=400), "duplicate_headers"
        if not hosts or hosts[0].encode("latin-1") not in self.hosts:
            return Response(status_code=421), "host"
        if origins and origins[0].encode("latin-1") not in self.origins:
            return Response(status_code=403), "origin"
        return None, None

    @staticmethod
    def _report(callback, event: dict) -> None:
        if callback is None:
            return
        try:
            callback(event.copy())
        except OSError:
            logger.warning("Unable to write local connector diagnostics")

    async def _report_connector_post(self, app, scope, receive, send, rejection, connector_status, request_id):
        headers = dict(scope["headers"])
        protocol = headers.get(b"mcp-protocol-version")
        method = headers.get(b"mcp-method")
        send_request_id = request_id is None
        if request_id is None:
            request_id = secrets.token_hex(8)
        session_header_present = b"mcp-session-id" in headers
        event = {
            "request_id": request_id,
            "stage": "ingress",
            "reason": None,
            "path_matches": scope["path"] == "/mcp",
            "bearer_valid": True,
            "session_header_present": session_header_present,
            "protocol": protocol.decode("ascii") if protocol in TRACE_PROTOCOLS else None,
            "mcp_method": method.decode("ascii") if method in _TRACE_METHODS else None,
            "google_client": True,
            "http_status": None,
            "response_format": None,
            "response_bytes": 0,
            "complete": False,
            "disconnected": False,
            "duration_ms": None,
        }
        started = time.monotonic()
        self._report(connector_status, event)
        attempt = ExecutionReceipt() if rejection is None else None
        if attempt is not None:
            scope = {**scope, "state": {**scope.get("state", {}), _TRACE_STATE_KEY: attempt}}
        final_reported = False

        def report_final():
            nonlocal final_reported
            if final_reported:
                return
            final_reported = True
            status = event["http_status"]
            if rejection is not None:
                stage, reason = "rejected", rejection
            elif event["disconnected"] and not event["complete"]:
                stage, reason = "disconnected", "client_disconnect"
            elif not event["complete"] or status is None:
                stage, reason = "failed", "response_incomplete"
            elif status == 404 and session_header_present:
                stage, reason = "rejected", "mcp_session_unavailable"
            elif status >= 500:
                stage, reason = "failed", "mcp_error"
            elif status >= 400:
                stage, reason = "rejected", "mcp_rejected"
            else:
                stage, reason = "mcp_response", None
            event.update(stage=stage, reason=reason)
            if attempt is not None and attempt.outcome is not None:
                event.update(mcp_method="tools/call", tool_name=attempt.name, tool_outcome=attempt.outcome)
            event["duration_ms"] = round((time.monotonic() - started) * 1000)
            self._report(connector_status, event)

        async def traced_send(message):
            if message["type"] == "http.response.start" and send_request_id:
                message = {
                    **message,
                    "headers": [*message.get("headers", ()), (b"x-gemini-mcp-request-id", request_id.encode("ascii"))],
                }
            await send(message)
            if message["type"] == "http.response.start":
                event["http_status"] = message["status"]
                for name, value in message.get("headers", ()):
                    if name.lower() == b"content-type":
                        media_type = value.partition(b";")[0]
                        if media_type in {b"application/json", b"text/event-stream"}:
                            event["response_format"] = media_type.decode("ascii")
            elif message["type"] == "http.response.body":
                event["response_bytes"] += len(message.get("body", b""))
                event["complete"] = not message.get("more_body", False)
                if event["complete"]:
                    report_final()

        async def traced_receive():
            message = await receive()
            if message["type"] == "http.disconnect" and not event["complete"]:
                event["disconnected"] = True
            return message

        try:
            await app(scope, traced_receive, traced_send)
        finally:
            report_final()



def image_result(data: bytes, metadata: dict, image_format: ScreenshotFormat = "png") -> list:
    return [TextContent(type="text", text=json.dumps(metadata, ensure_ascii=False)), Image(data=data, format=image_format)]



def _build_mcp_server(
    state: LocalState,
    controls: Controls,
    *,
    port: int | None = None,
    private_tab_bridge=None,
    is_stdio: bool = False,
):
    if private_tab_bridge is not None:
        from .__main__ import default_state_dir

        production = default_state_dir().resolve()
        folder = state.folder.resolve()
        if port == ENDPOINT.bind_port or folder == production or folder.is_relative_to(production):
            raise ValueError("The tab fixture requires a private listener and independent state.")
        controls.tab_bridge = private_tab_bridge
    full_access = controls.full_access
    if not is_stdio and full_access is not None and (not controls.hotkey_registered or port is None or not 1024 <= port <= 65535):
        raise ValueError("Full access requires an active emergency hotkey and a valid MCP port.")
    profile = ToolProfile.load(state)
    if profile.name == REAL_TAB_PROFILE:
        from .tab_bridge import RealTabBridge

        if full_access is not None:
            raise ValueError("The Chrome tab profile is only available to the ordinary MCP instance.")
        if private_tab_bridge is None:
            controls.tab_bridge = RealTabBridge(state.config.get("real_tab_allowed_origins"), state.folder / "tab-native")
    phase_one_excluded = {"launch_app", "navigate_browser", "browser_run", "browser_isolated_download",
                          "batch_actions", "paste_text", "workspace_read", "workspace_write"}

    def enabled(name: str) -> bool:
        if not profile.enabled(name):
            return False
        if full_access is None:
            return True
        group = profile.catalog[name]["group"]
        if group == "system_power":
            return name in {"get_audit_log", "emergency_stop"}
        if group == "browser_isolated" and controls.browser is None:
            return False
        return name not in phase_one_excluded

    desktop_guidance = (
        " Use click_element with an exact selector or element reference. Use click with a fresh screenshot observation."
        " Use batch_actions to combine approved steps in the same leased foreground window."
    )
    if profile.name != "gemini_v1_compact":
        desktop_guidance += (
            " To open HTTPS pages in Chrome, use navigate_browser."
            " For background UIA, select with background=true and use the registered background tools."
        )
    instructions = (
        "Start a bounded task with begin_desktop_session, then select a window using its desktop_session. "
        "Ordinary unelevated desktop windows and configured isolated browser tools are available in this phase. "
        "Use shell_run for bounded unelevated commands and filesystem for configured data roots. "
        "Pass each window's own lease and end the task when finished."
    ) if full_access is not None else (
        "Obtain local approval for the first task and desktop window. In full mode, that approval covers all supported"
        " windows and configured MCP actions for the task. Delete and recycle-bin actions still require local approval."
        " List allowed windows, select a window, then retain its lease"
        " and desktop_session token for the shared MCP task scope. The first approved action also authorizes configured"
        " app, isolated-browser and workspace capabilities. Pass desktop_session to continue the scope across tools,"
        " especially for stateless MCP clients. Focus a leased window before observing or acting."
        f"{desktop_guidance}"
        " Call end_desktop_session at the end of the task. Task grants have a bounded lifetime."
    )
    approval_settings = controls.desktop.approval_settings
    if approval_settings.scope_only:
        task_guidance = (
            "Start a bounded task with begin_desktop_session. " if full_access is not None else
            "Select a window or start another permitted tool to obtain a task token. "
        )
        instructions = (
            "This service uses the permission scopes selected at startup. "
            "Select any additional scopes in the local Gemini MCP console and restart the service. "
            f"{task_guidance}Use the task token and the window's own lease for subsequent tools. "
            f"{desktop_guidance} Call end_desktop_session when finished."
        )
    mcp = MCPServer(
        name=SERVER_NAME,
        title=SERVER_NAME,
        version=VERSION,
        middleware=[_bind_authenticated_client, _record_connector_tool, google_compatibility],
        instructions=instructions,
    )
    readonly = ToolAnnotations(readOnlyHint=True)

    def register(**settings):
        def bind(function):
            entry = profile.entry(function.__name__)
            if enabled(function.__name__):
                mcp.tool(description=entry["description"], **settings)(function)
            return function
        return bind

    def register_tab(**settings):
        return register(**settings) if profile.name == REAL_TAB_PROFILE else lambda fn: fn

    def transport_for(ctx: Context) -> DesktopTransport:
        if is_stdio:
            return "stdio"
        if full_access is not None or state.config.get("require_distinct_client_credentials") is True:
            client = _CLIENT_SCOPE.get()
            if client is None:
                raise ToolError("A separately authenticated MCP client is required.")
            return client
        # The SDK validates stateful Streamable HTTP session IDs before dispatching tools.
        # Google's proxy can reconnect between calls. Its explicit task and window
        # capabilities use a scope separate from both ordinary transport modes.
        transport: DesktopTransport = None
        if ctx.protocol_version not in MODERN_PROTOCOL_VERSIONS:
            headers = ctx.headers or {}
            mcp_session = headers.get("mcp-session-id")
            if not mcp_session:
                raise ToolError("Desktop control requires a valid MCP transport session.")
            transport = CapabilityScope.GOOGLE if is_google_client(headers) else mcp_session
        return transport

    async def execute(name, risk, function, *args, transport=None, session_key: str | None = None, agent_id: str | None = None):
        try:
            return await controls.run(
                name, risk, function, *args, transport=transport,
                connector_tool=_CONNECTOR_TOOL.get(),
                background=profile.catalog.get(name, {}).get("group") == "background_uia",
                session_key=session_key, agent_id=agent_id,
            )
        except ExecutionError as error:
            raise ToolError(str(error)) from None

    def session_key_for(ctx: Context) -> str:
        if is_stdio:
            return "stdio:local"
        headers = ctx.headers or {}
        bridge_id = (headers.get("x-gemini-bridge-id") or "").strip()
        if bridge_id and re.fullmatch(r"[A-Za-z0-9_.:-]{6,96}", bridge_id):
            mcp_session = (headers.get("mcp-session-id") or "").strip()
            skey = f"bridge:{bridge_id}"
            if mcp_session:
                controls.bind_session_alias(mcp_session, skey)
            return skey
        mcp_session = (headers.get("mcp-session-id") or "").strip()
        if mcp_session:
            return f"mcp:{mcp_session}"
        client = _CLIENT_SCOPE.get()
        if isinstance(client, ClientScope):
            return f"client:{client.label}"
        if is_google_client(headers):
            return "google:connector"
        return "http:anonymous"

    async def desktop_call(ctx: Context, name: str, risk: str, function, *args):
        transport = transport_for(ctx)
        skey = session_key_for(ctx)
        return await execute(name, risk, function, *args, transport=transport, session_key=skey)

    async def desktop_action(ctx: Context, name: str, risk: str, function, lease: str, *args, return_delta=False,
                             post_observation=None, default_receipt=False):
        if default_receipt or post_observation is not None:
            receipt = post_observation or PostObservation()
            options = receipt.options()
            if return_delta:
                def send(window_lease, *values):
                    return controls.desktop.with_delta(window_lease, function, *values)
            else:
                send = function
            return await desktop_call(ctx, name, risk, controls.desktop.with_receipt, lease, send, args, *options)
        if return_delta:
            return await desktop_call(ctx, name, risk, controls.desktop.with_delta, lease, function, *args)
        return await desktop_call(ctx, name, risk, function, lease, *args)

    @register(annotations=readonly)
    async def get_status() -> dict[str, Any]:
        activity = controls.activity()
        interactive = controls.observer.is_interactive()
        available = interactive and activity not in {"emergency", "paused", "pausing"}

        def capability(scope: str, reason: str | None = None) -> dict:
            return {"enabled": reason is None, "scope": scope, "reason": reason}

        def approval_reason(scope: str, reason: str | None) -> str | None:
            if approval_settings.scope_only and scope not in approval_settings.scopes:
                return reason or "scope_not_granted"
            return reason

        unavailable = ("emergency_stop" if activity == "emergency" else
                       "control_paused" if activity in {"paused", "pausing"} else
                       "desktop_unavailable" if not interactive else None)
        if full_access is not None:
            active_reason = unavailable if activity in {"emergency", "paused", "pausing"} else None
            file_reason = active_reason or (None if controls.full_files.roots else "data_roots_not_configured")
            reserved = {
                "shell": capability("unelevated_job", approval_reason("shell", active_reason)),
                "filesystem": capability("data_roots", approval_reason("filesystem", file_reason)),
            }
        else:
            diagnostics = enabled("run_powershell") and state.config.get("enable_powershell_diagnostics") is True
            files = enabled("read_workspace_file") or enabled("workspace_read")
            reserved = {
                "shell": capability("fixed_diagnostics", approval_reason(
                    "shell", unavailable if diagnostics else "diagnostics_disabled",
                )),
                "filesystem": capability("workspace", approval_reason(
                    "filesystem", unavailable if files else "tool_profile_restricted",
                )),
            }
        update_info = controls.update_status()
        return {
            "version": VERSION, "tool_profile": profile.name, "tool_description_template": profile.template,
            "latest_version": update_info["latest_version"],
            "update_available": update_info["update_available"],
            "release_url": update_info["release_url"],
            "policy_mode": controls.desktop.local_policy().mode,
            "approval_mode": approval_settings.mode,
            **({"approval_scopes": sorted(approval_settings.scopes)}
               if approval_settings.scope_only else {}),
            "mode": "local", "stopped": activity == "emergency",
            "paused": activity in {"paused", "pausing"}, "control_activity": activity,
            "background_window_control": True,
            "background_capture_available": wgc_available(),
            "interactive_desktop": interactive,
            "browser_configured": bool(controls.browser and controls.browser.verified),
            "browser_enabled": controls.browser is not None,
            "browser_headless": controls.browser.headless if controls.browser else None,
            "browser_channel": (controls.browser.channel or "bundled") if controls.browser else None,
            "emergency_key": (
                FULL_ACCESS_STOP_HOTKEY_LABEL if full_access is not None else STOP_HOTKEY_LABEL
            ) if controls.hotkey_registered else None,
            "coordination": controls.hub.summary(),
            "effective_capabilities": {
                "desktop": capability("ordinary_user_windows" if full_access is not None else "window_scoped",
                                      approval_reason("window_grants", None if available else unavailable)),
                **reserved,
                "browser": capability("isolated_https", approval_reason("browser", unavailable if (
                    controls.browser is not None and (enabled("browser_isolated_start") or enabled("browser_run"))
                ) else "isolated_browser_unavailable")),
            },
        }

    if full_access is not None:
        @mcp.tool(description="Begin a bounded task for this locally confirmed full-access instance.")
        async def begin_desktop_session(ctx: Context) -> dict[str, Any]:
            return await desktop_call(ctx, "begin_desktop_session", "L2", controls.desktop.begin_session)

        @mcp.tool(description="Run a bounded PowerShell or CMD command under the local unelevated Windows token.")
        async def shell_run(
            ctx: Context, desktop_session: Token, engine: Literal["powershell", "cmd"],
            command: Annotated[str, Field(min_length=1, max_length=131072)],
            cwd: Annotated[str, Field(max_length=768)] | None = None,
            timeout_s: Annotated[int, Field(ge=1, le=180)] | None = None,
        ) -> dict[str, Any]:
            return await desktop_call(ctx, "shell_run", "L2", controls.shell_run, desktop_session, engine, command,
                                      cwd, timeout_s)

        @mcp.tool(description="List, read, write, create a directory, move, or locally confirm deletion inside data roots.")
        async def filesystem(
            ctx: Context, desktop_session: Token, operation: Literal["list", "read", "write", "mkdir", "move", "delete"],
            path: Annotated[str, Field(min_length=1, max_length=768)],
            destination: Annotated[str, Field(max_length=768)] | None = None,
            text: Annotated[str, Field(max_length=TEXT_BYTES)] | None = None,
        ) -> dict[str, Any]:
            risk = "L0" if operation in {"list", "read"} else "L3" if operation == "delete" else "L2"
            return await desktop_call(ctx, "filesystem", risk, controls.filesystem, desktop_session, operation,
                                      path, destination, text)

    @register()
    async def select_foreground(
        ctx: Context, desktop_session: Token | None = None, background: bool = False,
        lease_mode: Literal["exclusive", "shared_read"] = "exclusive",
    ) -> dict[str, Any]:
        return await desktop_call(
            ctx, "select_foreground", "L2", controls.desktop.select, desktop_session, background, lease_mode,
        )

    @register(annotations=readonly)
    async def list_windows(ctx: Context, desktop_session: Token | None = None) -> dict[str, Any]:
        return await desktop_call(ctx, "list_windows", "L0", controls.desktop.list_windows, desktop_session)

    @register()
    async def select_window(
        ctx: Context, window: Token, desktop_session: Token | None = None,
        focus: bool | None = None, background: bool = False,
        lease_mode: Literal["exclusive", "shared_read"] = "exclusive",
    ) -> dict[str, Any]:
        return await desktop_call(
            ctx, "select_window", "L2", controls.desktop.select_window, window, desktop_session, focus, background, lease_mode,
        )

    @register()
    async def focus_window(ctx: Context, lease: Token, return_delta: bool = False) -> dict[str, Any]:
        return await desktop_action(ctx, "focus_window", "L1", controls.desktop.focus, lease, return_delta=return_delta)

    @register()
    async def end_desktop_session(ctx: Context, desktop_session: Token) -> dict[str, Any]:
        return await desktop_call(ctx, "end_desktop_session", "L0", controls.end_session, desktop_session)

    @register(annotations=readonly)
    async def get_screen_state(ctx: Context, lease: Token) -> dict[str, Any]:
        def screen_state():
            current = controls.desktop.current(lease)
            displays = (controls.observer.screen_state(include_dpi=True) if full_access is not None
                        else controls.observer.screen_state())
            if full_access is not None:
                current = controls.desktop.current(lease)
            return {**displays, "window": current}
        return await desktop_call(ctx, "get_screen_state", "L0", screen_state)

    @register(annotations=readonly, structured_output=False)
    async def observe_screen(
        ctx: Context, lease: Token, allow_background: bool = False, include_ocr: bool = False,
        ocr_region: OcrRegion | None = None, image_format: ScreenshotFormat | None = None,
        quality: ScreenshotQuality = DEFAULT_IMAGE_QUALITY, max_edge: ScreenshotEdge | None = None,
    ) -> list:
        if ocr_region is not None and not include_ocr:
            raise ToolError("An OCR region requires OCR to be enabled.")

        def capture():
            image, metadata = controls.desktop.screenshot(lease, allow_background)
            if include_ocr:
                metadata["ocr"] = controls.desktop.ocr_capture(lease, image, metadata, ocr_region)
            return prepare_desktop_screenshot(image, metadata, image_format, quality, max_edge)

        data, metadata = await desktop_call(ctx, "observe_screen", "L0", capture)
        return image_result(data, metadata, metadata["image_format"])

    @register(annotations=readonly)
    async def inspect_ui(
        ctx: Context, lease: Token, max_depth: UIADepth = 8, include_offscreen: bool = False,
    ) -> dict[str, Any]:
        return await desktop_call(ctx, "inspect_ui", "L0", controls.desktop.inspect, lease, 100, max_depth, include_offscreen)

    @register(annotations=readonly)
    async def inspect_window_state(
        ctx: Context, lease: Token, max_nodes: Annotated[int, Field(ge=10, le=300)] = 120,
        max_depth: UIADepth = 12, include_offscreen: bool = False,
        include_app_context: bool = False, app_context_mount: MountLabel | None = None,
    ) -> dict[str, Any]:
        if app_context_mount is not None and not include_app_context:
            raise ToolError("The mount requires include_app_context=true.")
        if include_app_context:
            def inspect_with_context():
                ordinary = controls.desktop.inspect_state(lease, max_nodes, max_depth, include_offscreen)
                if state.config.get("enable_explorer_context") is not True:
                    return {**ordinary, "app_context": {"status": "disabled"}}
                return {**ordinary, "app_context": controls.files.explorer_context(lease, app_context_mount)}

            return await desktop_call(ctx, "inspect_window_state", "L1", inspect_with_context)
        return await desktop_call(ctx, "inspect_window_state", "L0", controls.desktop.inspect_state,
                                  lease, max_nodes, max_depth, include_offscreen)

    @register(annotations=readonly, structured_output=False)
    async def observe_window(
        ctx: Context, lease: Token, include_screenshot: bool = True, include_text: bool = True,
        allow_background: bool = False, include_ocr: bool | None = None, ocr_region: OcrRegion | None = None,
        image_format: ScreenshotFormat | None = None, quality: ScreenshotQuality = DEFAULT_IMAGE_QUALITY,
        max_edge: ScreenshotEdge | None = None, max_depth: UIADepth | None = None, include_offscreen: bool = False,
        annotate: bool = False, delta_base: Token | None = None,
        max_elements: Annotated[int, Field(ge=10, le=300)] | None = None,
        template_path: Annotated[str, Field(min_length=1, max_length=768)] | None = None,
        template_threshold: Annotated[float, Field(ge=0.5, le=0.99)] = 0.80,
        template_scales: Annotated[list[Annotated[float, Field(ge=0.5, le=2.0)]], Field(min_length=1, max_length=5)] | None = None,
    ) -> list:
        if annotate and not include_screenshot:
            raise ToolError("Set-of-Mark requires a screenshot.")
        if template_path is not None and not include_screenshot:
            raise ToolError("Template matching requires a screenshot.")
        if (include_ocr and not include_screenshot) or (ocr_region is not None and not include_ocr):
            raise ToolError("An OCR region requires a screenshot and OCR to be enabled.")

        def capture():
            image, metadata = controls.desktop.observe_window(
                lease, include_screenshot, include_text or annotate, allow_background, max_depth, include_offscreen,
                max_nodes=max_elements,
            )
            controls.desktop.uia_snapshot(lease, metadata, delta_base)
            if image is None:
                return None, metadata
            if template_path is not None:
                metadata["template_match"] = controls.desktop.match_template(
                    lease, image, metadata, template_path, template_threshold, template_scales,
                )
            marks = uia_marks(metadata) if annotate else []
            auto_ocr = False
            if include_ocr is None and state.config.get("enable_adapter_ocr") is True:
                try:
                    auto_ocr = controls.desktop.adapter_uses_ocr(lease)
                except ActionRejected as error:
                    metadata["adapter_error"] = error.code
            if include_ocr or auto_ocr or (annotate and not marks):
                ocr = controls.desktop.ocr_capture(lease, image, metadata, ocr_region)
                if include_ocr or auto_ocr:
                    metadata["ocr"] = ocr
            else:
                ocr = {}
            if annotate:
                source = "uia" if marks else "ocr"
                image, metadata["marks"] = annotate_capture(image, metadata, marks or ocr_marks(metadata, ocr), source)
                if not include_text:
                    metadata.pop("accessibility", None)
                    metadata.pop("accessibility_error", None)
            return prepare_desktop_screenshot(image, metadata, image_format, quality, max_edge)

        data, metadata = await desktop_call(ctx, "observe_window", "L0", capture)
        return image_result(data, metadata, metadata["image_format"]) if data is not None else [TextContent(
            type="text", text=json.dumps(metadata, ensure_ascii=False),
        )]

    @register(annotations=readonly)
    async def inspect_background_window(
        ctx: Context, lease: Token, max_nodes: Annotated[int, Field(ge=10, le=200)] = 100,
        max_depth: UIADepth = 10, include_offscreen: bool = False,
    ) -> dict[str, Any]:
        return await desktop_call(ctx, "inspect_background_window", "L0", controls.desktop.inspect_background,
                                  lease, max_nodes, max_depth, include_offscreen)

    @register(annotations=readonly, structured_output=False)
    async def observe_compact(
        ctx: Context, lease: Token, allow_background: bool = False,
        max_nodes: Annotated[int, Field(ge=5, le=120)] = 48, max_depth: UIADepth = 6,
        max_edge: ScreenshotEdge = 960, include_screenshot: bool = True,
    ) -> list:
        def capture():
            image, metadata = controls.desktop.observe_window(lease, include_screenshot, True, allow_background,
                                                               max_depth, False, max_nodes)
            if image is None:
                return None, metadata
            return prepare_desktop_screenshot(image, metadata, None, DEFAULT_IMAGE_QUALITY, max_edge)
        data, metadata = await desktop_call(ctx, "observe_compact", "L0", capture)
        if data is None:
            return [TextContent(type="text", text=json.dumps(metadata, ensure_ascii=False))]
        return image_result(data, metadata, metadata["image_format"])

    @register()
    async def fill_field(
        ctx: Context, lease: Token, text: FillText, name: Selector | None = None,
        automation_id: Selector | None = None, method: Literal["type", "paste"] = "type",
        submit: bool = False, return_delta: bool = False,
    ) -> dict[str, Any]:
        return await desktop_action(ctx, "fill_field", "L2", controls.desktop.fill_field, lease,
                                    name, automation_id, text, method, submit,
                                    state.config.get("enable_clipboard_tools") is True, return_delta=return_delta)

    @register()
    async def batch_actions(
        ctx: Context, lease: Token, steps: Annotated[list[BatchAction], Field(min_length=1, max_length=8)],
        post_observation: PostObservation | None = None,
    ) -> dict[str, Any]:
        desktop = controls.desktop
        prepared = []
        used_observations = set()
        for index, step in enumerate(steps):
            if isinstance(step, BatchClick):
                name, automation_id, control_type = step.name, step.automation_id, None
                if sum((bool(name or automation_id), step.selector is not None, step.runtime_id is not None,
                        step.element_ref is not None)) != 1:
                    raise ToolError("A batch click requires exactly one target.")
                if step.selector is not None:
                    name, automation_id, control_type = step.selector.criteria()
                if step.observation is not None:
                    if step.element_ref is None and step.runtime_id is None:
                        raise ToolError("A batch observation requires an element_ref or runtime_id.")
                    if step.observation in used_observations:
                        raise ToolError("An observation can only be used once per batch.")
                    used_observations.add(step.observation)
                operation = partial(desktop.click_element, name=name, automation_id=automation_id,
                                    observation=step.observation, element_ref=step.element_ref,
                                    runtime_id=step.runtime_id, control_type=control_type)
            elif isinstance(step, BatchFill):
                if not (step.name or step.automation_id):
                    raise ToolError("A batch fill requires an exact name or automation ID.")
                operation = partial(desktop.fill_field, name=step.name, automation_id=step.automation_id,
                                    value=step.text, method="type", submit=False, clipboard_enabled=False)
            elif isinstance(step, BatchKey):
                operation = partial(desktop.press, key=step.key)
            elif isinstance(step, BatchPaste):
                operation = partial(desktop.paste_text, value=step.text, submit=step.submit,
                                    verify_readback=step.verify_readback,
                                    enabled=state.config.get("enable_clipboard_tools") is True)
            elif isinstance(step, BatchWaitFor):
                if step.title_contains is None and step.selector is None:
                    raise ToolError("wait_for requires title_contains or an exact selector.")
                criteria = step.selector.criteria() if step.selector else None
                operation = partial(wait_for, desktop, title=step.title_contains, selector=criteria,
                                    timeout_ms=step.timeout_ms, settle_ms=step.settle_ms)
            elif isinstance(step, BatchOcr):
                if index != len(steps) - 1:
                    raise ToolError("read_window_ocr must be the last batch step.")
                operation = partial(desktop.ocr, region=step.ocr_region)
            else:
                name, automation_id, control_type = step.selector.criteria()
                operation = partial(require_visible, desktop, name=name, automation_id=automation_id,
                                    control_type=control_type, seconds=step.seconds if isinstance(step, BatchWait) else 0,
                                    expected=step.expected == "appear")
            prepared.append(BatchStep(step.action, operation,
                                      not isinstance(step, (BatchWait, BatchVerify, BatchWaitFor, BatchOcr))))
        options = (post_observation or PostObservation()).options()
        return await desktop_call(ctx, "batch_actions", "L2", desktop.with_receipt, lease,
                                  partial(run_batch, desktop), (prepared,), *options)

    @register()
    async def interact_and_wait(
        ctx: Context, lease: Token, action: Literal["click_element", "press_keys"],
        wait_name: Selector | None = None, wait_for: Literal["appear", "disappear"] = "appear",
        seconds: Annotated[int, Field(ge=1, le=8)] = 4, name: Selector | None = None,
        automation_id: Selector | None = None, key: Annotated[str, Field(min_length=1, max_length=64)] | None = None,
        return_delta: bool = False,
        wait_automation_id: AutomationId | None = None, wait_selector: UIASelector | None = None,
    ) -> dict[str, Any]:
        wait_type = None
        if wait_selector is not None:
            if wait_name is not None or wait_automation_id is not None:
                raise ToolError("Use either wait_selector or the existing wait parameters.")
            wait_name, wait_automation_id, wait_type = wait_selector.criteria()
        if not wait_name and not wait_automation_id and wait_type is None:
            raise ToolError("Supply an exact UIA name or automation ID to wait for.")
        if action == "click_element" and (name or automation_id) and key is None:
            operation, args = controls.desktop.click_element, (name, automation_id)
        elif action == "press_keys" and key and name is None and automation_id is None:
            operation, args = controls.desktop.press, (key,)
        else:
            raise ToolError("Supply the selector for a click or the key for a keyboard action.")
        return await desktop_action(ctx, "interact_and_wait", "L2", controls.desktop.interact_wait, lease,
                                    operation, args, wait_name, seconds, wait_for == "appear", wait_automation_id, wait_type,
                                    return_delta=return_delta)

    @register()
    async def background_invoke(ctx: Context, lease: Token, runtime_id: RuntimeId, return_delta: bool = False) -> dict[str, Any]:
        return await desktop_action(ctx, "background_invoke", "L2", controls.desktop.control_background,
                                    lease, runtime_id, "invoke", {}, return_delta=return_delta)

    @register()
    async def background_toggle(ctx: Context, lease: Token, runtime_id: RuntimeId, return_delta: bool = False) -> dict[str, Any]:
        return await desktop_action(ctx, "background_toggle", "L2", controls.desktop.control_background,
                                    lease, runtime_id, "toggle", {}, return_delta=return_delta)

    @register()
    async def background_expand_collapse(
        ctx: Context, lease: Token, runtime_id: RuntimeId, state: Literal["expanded", "collapsed"], return_delta: bool = False,
    ) -> dict[str, Any]:
        return await desktop_action(
            ctx, "background_expand_collapse", "L2", controls.desktop.control_background,
            lease, runtime_id, "expand_collapse", {"state": state}, return_delta=return_delta,
        )

    @register()
    async def background_set_value(
        ctx: Context, lease: Token, runtime_id: RuntimeId, text: Annotated[str, Field(max_length=1024)],
        return_delta: bool = False,
    ) -> dict[str, Any]:
        return await desktop_action(
            ctx, "background_set_value", "L2", controls.desktop.control_background,
            lease, runtime_id, "set_value", {"text": text}, return_delta=return_delta,
        )

    @register()
    async def background_scroll(
        ctx: Context, lease: Token, runtime_id: RuntimeId,
        direction: Literal["up", "down", "left", "right"], amount: Literal["small", "page"] = "small",
        return_delta: bool = False,
    ) -> dict[str, Any]:
        return await desktop_action(
            ctx, "background_scroll", "L1", controls.desktop.control_background,
            lease, runtime_id, "scroll", {"direction": direction, "amount": amount}, return_delta=return_delta,
        )

    @register()
    async def focus_element(ctx: Context, lease: Token, runtime_id: RuntimeId, return_delta: bool = False) -> dict[str, Any]:
        return await desktop_action(ctx, "focus_element", "L1", controls.desktop.focus_element,
                                    lease, runtime_id, return_delta=return_delta)

    @register(annotations=readonly)
    async def find_element(ctx: Context, lease: Token, name: Selector | None = None,
                           automation_id: Selector | None = None, selector: UIASelector | None = None,
                           adapter_key: Annotated[str, Field(pattern=ADAPTER_KEY)] | None = None) -> dict[str, Any]:
        if adapter_key is not None:
            if any(value is not None for value in (name, automation_id, selector)):
                raise ToolError("Use adapter_key without another selector.")
            return await desktop_call(ctx, "find_element", "L0", controls.desktop.match_adapter, lease, adapter_key)
        control_type = None
        if selector is not None:
            if name is not None or automation_id is not None:
                raise ToolError("Use either selector or the existing name and automation_id arguments.")
            name, automation_id, control_type = selector.criteria()
        return await desktop_call(ctx, "find_element", "L0", controls.desktop.match, lease, name,
                                  automation_id, control_type, selector is not None)

    @register(annotations=readonly)
    async def read_window_ocr(ctx: Context, lease: Token, ocr_region: OcrRegion | None = None,
                              observation: Token | None = None) -> dict[str, Any]:
        return await desktop_call(ctx, "read_window_ocr", "L0", controls.desktop.ocr, lease, ocr_region, observation)

    @register()
    async def click_element(
        ctx: Context, lease: Token, name: Selector | None = None, automation_id: Selector | None = None,
        runtime_id: RuntimeId | None = None, observation: Token | None = None, return_delta: bool = False,
        element_ref: ElementReference | None = None,
        selector: UIASelector | None = None,
        post_observation: PostObservation | None = None,
    ) -> dict[str, Any]:
        control_type = None
        if selector is not None:
            if name is not None or automation_id is not None:
                raise ToolError("Use selector or the legacy name and automation ID fields.")
            name, automation_id, control_type = selector.criteria()
        return await desktop_action(
            ctx, "click_element", "L2", controls.desktop.click_element, lease, name, automation_id, runtime_id, observation,
            element_ref, control_type,
            return_delta=return_delta, post_observation=post_observation, default_receipt=True,
        )

    @register()
    async def click(ctx: Context, lease: Token, observation: Token, x: int, y: int,
                    button: Literal["left", "right", "middle"] = "left", count: Literal[1, 2] = 1,
                    return_delta: bool = False, coord_space: CoordinateSpace = "pixel",
                    post_observation: PostObservation | None = None) -> dict[str, Any]:
        return await desktop_action(ctx, "click", "L2", controls.desktop.click, lease, observation, x, y, button, count, coord_space,
                                    return_delta=return_delta, post_observation=post_observation, default_receipt=True)

    @register()
    async def drag(ctx: Context, lease: Token, observation: Token, points: DragPath, return_delta: bool = False,
                   coord_space: CoordinateSpace = "pixel") -> dict[str, Any]:
        return await desktop_action(ctx, "drag", "L2", controls.desktop.drag, lease, observation, points, coord_space,
                                    return_delta=return_delta)

    @register()
    async def scroll(
        ctx: Context, lease: Token, steps: WheelSteps = 0, horizontal: WheelSteps = 0,
        x: int | None = None, y: int | None = None, observation: Token | None = None, return_delta: bool = False,
        coord_space: CoordinateSpace = "pixel",
    ) -> dict[str, Any]:
        return await desktop_action(ctx, "scroll", "L1", controls.desktop.scroll, lease, steps, horizontal, x, y,
                                    observation, coord_space, return_delta=return_delta)

    @register()
    async def type_text(ctx: Context, lease: Token, text: DesktopText, return_delta: bool = False) -> dict[str, Any]:
        return await desktop_action(ctx, "type_text", "L2", controls.desktop.type_text, lease, text, return_delta=return_delta)

    @register(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True))
    async def navigate_browser(ctx: Context, lease: Token,
                               url: Annotated[str, Field(min_length=10, max_length=1500)],
                               return_delta: bool = False) -> dict[str, Any]:
        return await desktop_action(ctx, "navigate_browser", "L2", controls.desktop.navigate_browser,
                                    lease, url, return_delta=return_delta)

    @register()
    async def press_keys(
        ctx: Context, lease: Token, key: Annotated[str, Field(min_length=1, max_length=64)], return_delta: bool = False,
        post_observation: PostObservation | None = None,
    ) -> dict[str, Any]:
        return await desktop_action(ctx, "press_keys", "L2", controls.desktop.press, lease, key,
                                    return_delta=return_delta, post_observation=post_observation, default_receipt=True)

    @register()
    async def paste_text(ctx: Context, lease: Token, text: DesktopText, submit: bool = False,
                         verify_readback: bool = True, post_observation: PostObservation | None = None) -> dict[str, Any]:
        return await desktop_action(ctx, "paste_text", "L2", controls.desktop.paste_text, lease, text, submit,
                                    verify_readback, state.config.get("enable_clipboard_tools") is True,
                                    post_observation=post_observation, default_receipt=True)

    @register(annotations=readonly)
    async def verify_action(ctx: Context, lease: Token, name: Selector) -> dict[str, Any]:
        return await desktop_call(ctx, "verify_action", "L0", controls.desktop.verify_visible, lease, name)

    @register(annotations=readonly)
    async def wait_until(ctx: Context, lease: Token, name: Selector,
                         seconds: Annotated[int, Field(ge=1, le=8)] = 4) -> dict[str, Any]:
        return await desktop_call(ctx, "wait_until", "L0", controls.desktop.verify_visible, lease, name, seconds)

    @register()
    async def launch_app(
        ctx: Context, app: Annotated[str, Field(min_length=1, max_length=80)] = "notepad",
        desktop_session: Token | None = None,
    ) -> dict[str, Any]:
        return await desktop_call(ctx, "launch_app", "L2", controls.desktop.launch_app, app, desktop_session)

    @register()
    async def set_window_state(ctx: Context, lease: Token,
                               state: Literal["maximize", "minimize", "restore"], return_delta: bool = False) -> dict[str, Any]:
        return await desktop_action(ctx, "set_window_state", "L2", controls.desktop.set_window_state,
                                    lease, state, return_delta=return_delta)


    @register()
    async def browser_isolated_start(
        ctx: Context, desktop_session: Token | None = None, profile: BrowserProfile = "ephemeral",
        visible: bool | None = None, profile_name: BrowserProfileName | None = None,
        url: Annotated[str, Field(min_length=1, max_length=1500)] | None = None, include_snapshot: bool = False,
    ) -> dict[str, Any]:
        return await execute(
            "browser_isolated_start", "L2", controls.start_browser, desktop_session, profile, visible, profile_name,
            url, include_snapshot,
            transport=transport_for(ctx),
        )

    def tab_session(ctx: Context) -> str:
        headers = ctx.headers or {}
        session = headers.get("mcp-session-id")
        if (ctx.protocol_version in MODERN_PROTOCOL_VERSIONS or not session
                or re.fullmatch(r"[0-9a-f]{32}", session) is None):
            raise ToolError("Real-tab tools require an authenticated stateful MCP session.")
        return session

    @register_tab()
    async def browser_real_tab_bind(
        ctx: Context, desktop_session: Token, window_lease: Token,
        origin: Annotated[str, Field(min_length=9, max_length=270)],
    ) -> dict[str, Any]:
        return await desktop_call(ctx, "browser_real_tab_bind", "L2", controls.bind_real_tab,
                                  desktop_session, window_lease, origin, tab_session(ctx))

    @register_tab(annotations=readonly)
    async def browser_real_tab_snapshot(ctx: Context, lease: Token, resume: bool = False) -> dict[str, Any]:
        return await desktop_call(ctx, "browser_real_tab_snapshot", "L0", controls.real_tab_action,
                                  "snapshot", lease, tab_session(ctx), None, None, resume)

    @register_tab()
    async def browser_real_tab_click(
        ctx: Context, lease: Token, snapshot_id: Token, element_ref: BrowserElementReference,
    ) -> dict[str, Any]:
        return await desktop_call(ctx, "browser_real_tab_click", "L2", controls.real_tab_action,
                                  "click", lease, tab_session(ctx), snapshot_id, element_ref)

    @register_tab()
    async def browser_real_tab_release(ctx: Context, lease: Token) -> dict[str, Any]:
        return await desktop_call(ctx, "browser_real_tab_release", "L2", controls.real_tab_action,
                                  "revoke", lease, tab_session(ctx))

    @register(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True))
    async def browser_run(ctx: Context, url: Annotated[str, Field(min_length=10, max_length=1500)],
                          desktop_session: Token, selector: BrowserTextSelector | None = None) -> dict[str, Any]:
        if selector is not None and selector.role not in SNAPSHOT_TEXT_ROLES:
            raise ToolError("Use a supported text role for a targeted browser snapshot.")
        return await desktop_call(ctx, "browser_run", "L2", controls.browser_run, url, desktop_session,
                                  (selector.role, selector.name) if selector else None)

    @register()
    async def browser_isolated_navigate(
        ctx: Context, lease: Token, url: Annotated[str, Field(max_length=1500)], return_delta: bool = False,
        include_snapshot: bool = False,
    ) -> dict[str, Any]:
        return await execute(
            "browser_isolated_navigate", "L2", controls.browser_navigate, lease, url, return_delta, include_snapshot,
            transport=transport_for(ctx),
        )

    @register(annotations=readonly)
    async def browser_isolated_snapshot(
        ctx: Context, lease: Token, include_console_errors: bool = False,
        network_idle_timeout_ms: Annotated[int, Field(ge=500, le=5000)] | None = None,
        selector: BrowserTextSelector | None = None,
    ) -> dict[str, Any]:
        if selector is not None and (selector.role not in SNAPSHOT_TEXT_ROLES or include_console_errors):
            raise ToolError("Use a supported text role without console errors for a targeted snapshot.")
        return await execute(
            "browser_isolated_snapshot", "L0", controls.browser_snapshot, lease,
            include_console_errors, network_idle_timeout_ms, (selector.role, selector.name) if selector else None,
            transport=transport_for(ctx),
        )

    @register(annotations=readonly, structured_output=False)
    async def browser_isolated_screenshot(ctx: Context, lease: Token) -> list:
        data = await execute(
            "browser_isolated_screenshot", "L0", lambda: controls.scoped_browser(lease).screenshot(),
            transport=transport_for(ctx),
        )
        return image_result(data, {"source": "isolated_browser"})

    @register()
    async def browser_isolated_click(
        ctx: Context, lease: Token, role: Selector | None = None, name: Selector | None = None,
        element_ref: BrowserElementReference | None = None, snapshot_id: Token | None = None,
        return_delta: bool = False,
    ) -> dict[str, Any]:
        if (element_ref is None) != (snapshot_id is None):
            raise ToolError("Supply element_ref and snapshot_id together, or use the legacy role and name.")
        if element_ref is not None:
            return await execute(
                "browser_isolated_click", "L2", controls.browser_action, lease, controls.browser_write,
                ("click_ref", "点击网页控件", f"ref {element_ref}", snapshot_id, element_ref), return_delta,
                transport=transport_for(ctx),
            )
        if not role or not name:
            raise ToolError("Supply an exact role and name, or a snapshot_id with element_ref.")
        return await execute(
            "browser_isolated_click", "L2", controls.browser_action, lease, controls.browser_write,
            ("click_role", "点击网页控件", f"{role} · {name}", role, name), return_delta,
            transport=transport_for(ctx),
        )

    @register()
    async def browser_isolated_type(
        ctx: Context, lease: Token, label: Selector | None = None, text: ShortText | None = None,
        element_ref: BrowserElementReference | None = None, snapshot_id: Token | None = None,
        return_delta: bool = False,
    ) -> dict[str, Any]:
        if (element_ref is None) != (snapshot_id is None):
            raise ToolError("Supply element_ref and snapshot_id together, or use the legacy label and text.")
        if element_ref is not None:
            if text is None:
                raise ToolError("Text is required for a referenced text field.")
            return await execute(
                "browser_isolated_type", "L2", controls.browser_action, lease, controls.browser_write,
                ("type_ref", "填写网页输入框", f"ref {element_ref}", snapshot_id, element_ref, text), return_delta,
                transport=transport_for(ctx),
            )
        if not label or text is None:
            raise ToolError("Supply an exact label and text, or a snapshot_id with element_ref.")
        return await execute(
            "browser_isolated_type", "L2", controls.browser_action, lease, controls.browser_write,
            ("type_label", "填写网页输入框", f"{label} · {text}", label, text), return_delta,
            transport=transport_for(ctx),
        )

    @register()
    async def browser_isolated_batch_actions(
        ctx: Context, lease: Token, steps: Annotated[list[BrowserBatchStep], Field(min_length=1, max_length=8)],
        snapshot_id: Token | None = None,
    ) -> dict[str, Any]:
        payload = [step.model_dump(exclude_none=True) for step in steps]
        return await execute(
            "browser_isolated_batch_actions", "L2", controls.browser_batch, lease, snapshot_id, payload,
            transport=transport_for(ctx),
        )

    @register()
    async def browser_isolated_request_handoff(
        ctx: Context, lease: Token, resume: bool = False,
        reason: Annotated[str, Field(min_length=1, max_length=120)] = "human_takeover",
    ) -> dict[str, Any]:
        return await execute(
            "browser_isolated_request_handoff", "L2", controls.browser_handoff, lease, resume, reason,
            transport=transport_for(ctx),
        )

    @register()
    async def browser_isolated_scroll(
        ctx: Context, lease: Token, delta_y: Annotated[int, Field(ge=-1200, le=1200)], return_delta: bool = False,
    ) -> dict[str, Any]:
        return await execute(
            "browser_isolated_scroll", "L2", controls.browser_action, lease, controls.browser_write,
            ("scroll", "滚动网页", str(delta_y), delta_y), return_delta,
            transport=transport_for(ctx),
        )

    @register()
    async def browser_isolated_download(
        ctx: Context, lease: Token, url: Annotated[str, Field(max_length=1500)],
    ) -> dict[str, Any]:
        return await execute(
            "browser_isolated_download", "L2", controls.browser_download, lease, url,
            transport=transport_for(ctx),
        )

    @register()
    async def browser_isolated_close(ctx: Context, lease: Token) -> dict[str, Any]:
        return await execute(
            "browser_isolated_close", "L2", controls.close_browser, lease,
            transport=transport_for(ctx),
        )

    @register(annotations=readonly)
    async def list_workspace_files(ctx: Context, mount: MountLabel | None = None,
                                   desktop_session: Token | None = None) -> dict[str, Any]:
        return await desktop_call(ctx, "list_workspace_files", "L0" if mount is None else "L2",
                                  controls.files.list, mount, desktop_session)

    @register()
    async def read_workspace_file(
        ctx: Context, name: Filename, desktop_session: Token | None = None, mount: MountLabel | None = None,
    ) -> dict[str, Any]:
        return await execute(
            "read_workspace_file", "L2", controls.files.read, name, desktop_session, mount,
            transport=transport_for(ctx),
        )

    @register()
    async def create_workspace_file(
        ctx: Context, name: Filename, text: Annotated[str, Field(max_length=8192)],
        desktop_session: Token | None = None, mount: MountLabel | None = None,
    ) -> dict[str, Any]:
        return await execute(
            "create_workspace_file", "L2", controls.files.create, name, text, desktop_session, mount,
            transport=transport_for(ctx),
        )

    @register(annotations=readonly)
    async def workspace_read(ctx: Context, mount: MountLabel, name: Filename,
                             desktop_session: Token | None = None) -> dict[str, Any]:
        return await desktop_call(ctx, "workspace_read", "L2", controls.files.read, name, desktop_session, mount)

    @register()
    async def workspace_write(ctx: Context, mount: MountLabel, name: Filename,
                              text: Annotated[str, Field(max_length=8192)],
                              mode: Literal["create", "overwrite", "append"],
                              desktop_session: Token) -> dict[str, Any]:
        return await desktop_call(ctx, "workspace_write", "L2", controls.files.write,
                                  mount, name, text, mode, desktop_session)

    @register()
    async def move_workspace_file(
        ctx: Context, name: Filename, destination: Filename, desktop_session: Token | None = None,
        mount: MountLabel | None = None,
    ) -> dict[str, Any]:
        return await execute(
            "move_workspace_file", "L2", controls.files.move, name, destination, desktop_session, mount,
            transport=transport_for(ctx),
        )

    @register()
    async def run_powershell(
        ctx: Context, operation: Literal["version", "utc_time", "process_status", "service_status", "remove_workspace_file"],
        desktop_session: Token | None = None, pid: Annotated[int, Field(strict=True, ge=1, le=2147483647)] | None = None,
        service: Annotated[str, Field(min_length=1, max_length=40)] | None = None,
        name: Filename | None = None, mount: MountLabel | None = None,
    ) -> dict[str, Any]:
        if operation == "remove_workspace_file":
            if name is None or pid is not None or service is not None:
                raise ToolError("Workspace deletion requires exactly one approved filename.")
            return await desktop_call(ctx, "run_powershell", "L3", controls.files.remove,
                                      state.config.get("enable_workspace_deletion") is True, name, desktop_session, mount)
        if name is not None or mount is not None:
            raise ToolError("Filename and mount parameters apply only to workspace deletion.")
        enabled = state.config.get("enable_powershell_diagnostics") is True
        scoped = state.config.get("enable_scoped_approvals") is True
        risk = "L1" if operation in PS_READ_OPERATIONS else ("L2" if scoped else "L3")
        return await execute(
            "run_powershell", risk, partial(powershell, scoped_approval=scoped),
            controls.desktop, operation, enabled, desktop_session, pid, service,
            transport=transport_for(ctx),
        )

    @register()
    async def read_clipboard(ctx: Context, lease: Token) -> dict[str, Any]:
        return await desktop_call(ctx, "read_clipboard", "L3", clipboard_text, controls.desktop, state.config.get("enable_clipboard_tools") is True, lease)

    @register()
    async def write_clipboard(
        ctx: Context, lease: Token, text: Annotated[str, Field(min_length=1, max_length=4096)],
    ) -> dict[str, Any]:
        return await desktop_call(ctx, "write_clipboard", "L3", clipboard_text, controls.desktop, state.config.get("enable_clipboard_tools") is True, lease, text)

    @register(annotations=readonly)
    async def get_audit_log(ctx: Context, limit: Annotated[int, Field(ge=1, le=50)] = 20) -> dict[str, Any]:
        client = (transport_for(ctx) if full_access is not None or
                  state.config.get("require_distinct_client_credentials") is True else None)
        if isinstance(client, ClientScope):
            try:
                controls.verify_client(client)
            except DesktopAuthorizationError as error:
                raise ToolError(str(error)) from None
        return {"events": state.recent_audit(limit, client_id=client.label if isinstance(client, ClientScope) else None)}

    @register()
    async def emergency_stop() -> dict[str, Any]:
        controls.stop()
        state.audit("emergency_stop", "L0", "success", 0)
        return {"stopped": True, "coordination": controls.hub.summary()}

    @register()
    async def agent_register(
        ctx: Context,
        action: Literal["register", "heartbeat", "unregister", "list"],
        agent_id: Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")] | None = None,
        client_type: Literal["codex", "claude", "antigravity", "gemini", "gemini_web", "cursor", "other"] = "other",
        workspace: Annotated[str, Field(max_length=512)] | None = None,
        capabilities: list[Annotated[str, Field(min_length=1, max_length=64)]] | None = None,
        ttl_s: Annotated[int, Field(ge=10, le=3600)] = 120,
    ) -> dict[str, Any]:
        skey = session_key_for(ctx)
        try:
            result = controls.hub.register_agent(
                action=action,
                session_key=skey,
                agent_id=agent_id,
                client_type=client_type,
                workspace=workspace,
                capabilities=capabilities,
                ttl_s=ttl_s,
            )
        except ValueError as error:
            raise ToolError(str(error)) from None
        client = transport_for(ctx) if (
            full_access is not None or state.config.get("require_distinct_client_credentials") is True
        ) else None
        state.audit(
            "agent_register", "L0", "success", 0,
            client_id=client.label if isinstance(client, ClientScope) else None,
            detail=f"{action}:{result.get('agent_id', '*')}",
        )
        return result

    @register()
    async def hub_lock(
        ctx: Context,
        action: Literal["acquire", "renew", "release", "status"],
        resource: Annotated[str, Field(min_length=1, max_length=512)] | None = None,
        agent_id: Annotated[str, Field(min_length=1, max_length=64)] | None = None,
        ttl_s: Annotated[int, Field(ge=1, le=600)] = 60,
        wait_timeout_s: Annotated[float, Field(ge=0.0, le=30.0)] = 0.0,
    ) -> dict[str, Any]:
        skey = session_key_for(ctx)
        caller_id = controls.hub.resolve_agent_id(skey, agent_id)
        try:
            if action == "status":
                result = controls.hub.lock_status(resource=resource)
            else:
                if not resource:
                    raise ToolError("resource is required for acquire, renew, and release.")
                if action == "acquire":
                    result = await controls.hub.acquire_lock_async(
                        resource=resource,
                        agent_id=caller_id,
                        session_key=skey,
                        ttl_s=ttl_s,
                        wait_timeout_s=wait_timeout_s,
                    )
                elif action == "renew":
                    result = controls.hub.renew_lock(resource=resource, agent_id=caller_id, ttl_s=ttl_s)
                elif action == "release":
                    result = controls.hub.release_lock(resource=resource, agent_id=caller_id)
                else:
                    raise ToolError(f"Unsupported hub_lock action: {action}")
        except ValueError as error:
            raise ToolError(str(error)) from None
        client = transport_for(ctx) if (
            full_access is not None or state.config.get("require_distinct_client_credentials") is True
        ) else None
        state.audit(
            "hub_lock", "L0", "success" if result.get("ok") else "denied", 0,
            client_id=client.label if isinstance(client, ClientScope) else None,
            detail=f"{action}:{resource or '*'}",
        )
        return result

    @register()
    async def hub_mail(
        ctx: Context,
        action: Literal["send", "inbox", "ack", "wait"],
        to_agent: Annotated[str, Field(min_length=1, max_length=64)] | None = None,
        subject: Annotated[str, Field(max_length=240)] = "",
        body: Annotated[str, Field(max_length=16384)] | None = None,
        artifacts: list[Annotated[str, Field(max_length=512)]] | None = None,
        reply_to: Annotated[str, Field(max_length=64)] | None = None,
        message_ids: list[Annotated[str, Field(min_length=1, max_length=64)]] | None = None,
        include_acked: bool = False,
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
        timeout_s: Annotated[float, Field(ge=0.1, le=60.0)] = 20.0,
        agent_id: Annotated[str, Field(min_length=1, max_length=64)] | None = None,
    ) -> dict[str, Any]:
        skey = session_key_for(ctx)
        caller_id = controls.hub.resolve_agent_id(skey, agent_id)
        try:
            if action == "send":
                if not to_agent or body is None:
                    raise ToolError("to_agent and body are required for hub_mail send.")
                result = controls.hub.send_mail(
                    from_agent=caller_id,
                    to_agent=to_agent,
                    subject=subject,
                    body=body,
                    artifacts=artifacts,
                    reply_to=reply_to,
                )
            elif action == "inbox":
                msgs = controls.hub.list_inbox(agent_id=caller_id, include_acked=include_acked, limit=limit)
                result = {"ok": True, "agent_id": caller_id, "messages": msgs, "count": len(msgs)}
            elif action == "ack":
                if not message_ids:
                    raise ToolError("message_ids is required for hub_mail ack.")
                result = controls.hub.ack_mail(agent_id=caller_id, message_ids=message_ids)
            elif action == "wait":
                result = await controls.hub.wait_mail_async(agent_id=caller_id, timeout_s=timeout_s, limit=limit)
            else:
                raise ToolError(f"Unsupported hub_mail action: {action}")
        except ValueError as error:
            raise ToolError(str(error)) from None
        client = transport_for(ctx) if (
            full_access is not None or state.config.get("require_distinct_client_credentials") is True
        ) else None
        state.audit(
            "hub_mail", "L0", "success", 0,
            client_id=client.label if isinstance(client, ClientScope) else None,
            detail=f"{action}:{to_agent or caller_id}",
        )
        return result

    @register()
    async def hub_task(
        ctx: Context,
        action: Literal["create", "list", "get", "claim", "update", "complete", "cancel", "wait", "cleanup_worktree"],
        task_id: Annotated[str, Field(min_length=1, max_length=64)] | None = None,
        task_ids: list[Annotated[str, Field(min_length=1, max_length=64)]] | None = None,
        title: Annotated[str, Field(min_length=1, max_length=240)] | None = None,
        description: Annotated[str, Field(max_length=8192)] = "",
        assigned_to: Annotated[str, Field(max_length=64)] | None = None,
        claimed_by: Annotated[str, Field(max_length=64)] | None = None,
        created_by: Annotated[str, Field(max_length=64)] | None = None,
        depends_on: list[Annotated[str, Field(min_length=1, max_length=64)]] | None = None,
        repo_path: Annotated[str, Field(max_length=512)] | None = None,
        worktree_mode: Literal["none", "auto"] = "none",
        base_ref: Annotated[str, Field(max_length=128)] | None = None,
        status: Literal["pending", "claimed", "in_progress", "in_review", "done", "failed", "canceled"] | None = None,
        summary: Annotated[str, Field(max_length=4096)] | None = None,
        artifacts: list[Annotated[str, Field(max_length=512)]] | None = None,
        result: dict[str, Any] | None = None,
        prefix: Annotated[str, Field(max_length=64)] | None = None,
        mode: Literal["any", "all"] = "all",
        force: bool = False,
        timeout_s: Annotated[float, Field(ge=0.1, le=30.0)] = 20.0,
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
        agent_id: Annotated[str, Field(min_length=1, max_length=64)] | None = None,
    ) -> dict[str, Any]:
        skey = session_key_for(ctx)
        caller_id = controls.hub.resolve_agent_id(skey, agent_id)
        try:
            if action == "create":
                if not title:
                    raise ToolError("title is required for hub_task create.")
                res = controls.hub.create_task(
                    title=title,
                    created_by=(created_by.strip() if created_by and created_by.strip() else caller_id),
                    description=description,
                    assigned_to=assigned_to,
                    depends_on=depends_on,
                    repo_path=repo_path,
                    worktree_mode=worktree_mode,
                    base_ref=base_ref,
                )
            elif action == "list":
                res = controls.hub.list_tasks(
                    status=status, assigned_to=assigned_to, claimed_by=claimed_by, prefix=prefix, limit=limit,
                )
            elif action == "get":
                if not task_id:
                    raise ToolError("task_id is required for hub_task get.")
                res = controls.hub.get_task(task_id=task_id)
            elif action == "claim":
                if not task_id:
                    raise ToolError("task_id is required for hub_task claim.")
                res = await controls.hub.claim_task_async(task_id=task_id, agent_id=caller_id, session_key=skey)
            elif action == "update":
                if not task_id:
                    raise ToolError("task_id is required for hub_task update.")
                res = controls.hub.update_task(
                    task_id=task_id,
                    agent_id=caller_id,
                    status=status,
                    summary=summary,
                    artifacts=artifacts,
                    assigned_to=assigned_to,
                    result=result,
                )
            elif action == "complete":
                if not task_id:
                    raise ToolError("task_id is required for hub_task complete.")
                res = controls.hub.complete_task(
                    task_id=task_id,
                    agent_id=caller_id,
                    status=status or "done",
                    summary=summary,
                    artifacts=artifacts,
                    result=result,
                )
            elif action == "cancel":
                if not task_id:
                    raise ToolError("task_id is required for hub_task cancel.")
                res = controls.hub.cancel_task(task_id=task_id, agent_id=caller_id, summary=summary)
            elif action == "wait":
                if not task_ids:
                    raise ToolError("task_ids is required for hub_task wait.")
                res = await controls.hub.wait_tasks_async(task_ids=task_ids, mode=mode, timeout_s=timeout_s)
            elif action == "cleanup_worktree":
                if not task_id:
                    raise ToolError("task_id is required for hub_task cleanup_worktree.")
                res = await controls.hub.cleanup_task_worktree_async(task_id=task_id, force=force)
            else:
                raise ToolError(f"Unsupported hub_task action: {action}")
        except ValueError as error:
            raise ToolError(str(error)) from None
        client = transport_for(ctx) if (
            full_access is not None or state.config.get("require_distinct_client_credentials") is True
        ) else None
        target_label = task_id or (res.get("task", {}).get("task_id") if isinstance(res, dict) else None) or "*"
        state.audit(
            "hub_task", "L0", "success" if res.get("ok") else "denied", 0,
            client_id=client.label if isinstance(client, ClientScope) else None,
            detail=f"{action}:{target_label}",
        )
        return res

    @register()
    async def hub_dispatch(
        ctx: Context,
        action: Literal["spawn", "status", "list", "logs", "cancel"],
        adapter: Literal["codex", "claude", "agy", "gemini"] | None = None,
        prompt: Annotated[str, Field(min_length=1, max_length=16384)] | None = None,
        task_id: Annotated[str, Field(min_length=1, max_length=64)] | None = None,
        run_id: Annotated[str, Field(min_length=1, max_length=64)] | None = None,
        cwd: Annotated[str, Field(max_length=512)] | None = None,
        timeout_s: Annotated[int, Field(ge=5, le=3600)] = 300,
        offset: Annotated[int, Field(ge=0)] = 0,
        max_bytes: Annotated[int, Field(ge=1, le=131072)] = 16384,
        status: Literal["running", "done", "failed", "canceled", "timed_out"] | None = None,
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
        agent_id: Annotated[str, Field(min_length=1, max_length=64)] | None = None,
        worker_agent_id: Annotated[str, Field(min_length=1, max_length=64)] | None = None,
    ) -> dict[str, Any]:
        skey = session_key_for(ctx)
        caller_id = controls.hub.resolve_agent_id(skey, agent_id)
        try:
            if action == "spawn":
                if not adapter or not prompt:
                    raise ToolError("adapter and prompt are required for hub_dispatch spawn.")
                res = controls.dispatcher.spawn(
                    adapter=adapter,
                    prompt=prompt,
                    caller_agent_id=caller_id,
                    task_id=task_id,
                    cwd=cwd,
                    timeout_s=timeout_s,
                    worker_agent_id=worker_agent_id,
                )
            elif action == "status":
                if not run_id:
                    raise ToolError("run_id is required for hub_dispatch status.")
                res = controls.dispatcher.run_status(run_id=run_id)
            elif action == "list":
                res = controls.dispatcher.list_runs(status=status, task_id=task_id, limit=limit)
            elif action == "logs":
                if not run_id:
                    raise ToolError("run_id is required for hub_dispatch logs.")
                res = controls.dispatcher.read_logs(run_id=run_id, offset=offset, max_bytes=max_bytes)
            elif action == "cancel":
                if not run_id:
                    raise ToolError("run_id is required for hub_dispatch cancel.")
                res = controls.dispatcher.cancel_run(run_id=run_id)
            else:
                raise ToolError(f"Unsupported hub_dispatch action: {action}")
        except ValueError as error:
            raise ToolError(str(error)) from None
        client = transport_for(ctx) if (
            full_access is not None or state.config.get("require_distinct_client_credentials") is True
        ) else None
        target_label = run_id or (res.get("run_id") if isinstance(res, dict) else None) or adapter or "*"
        state.audit(
            "hub_dispatch", "L2" if action == "spawn" else "L0", "success" if res.get("ok") else "denied", 0,
            client_id=client.label if isinstance(client, ClientScope) else None,
            detail=f"{action}:{target_label}",
        )
        return res

    profile.verify_registration()
    return mcp, profile, enabled


def create_stdio_server(state: LocalState, controls: Controls) -> MCPServer:
    """Build an MCPServer configured for local stdio transport."""
    mcp, _, _ = _build_mcp_server(state, controls, is_stdio=True)
    return mcp


def create_app(
    state: LocalState,
    controls: Controls,
    *,
    port: int,
    private_tab_bridge=None,
    public_url: str | None = None,
    oauth_on_pending_code=None,
    oauth_cimd_fetcher=None,
    oauth_clients_path: Path | None = None,
    hub_local_token: str | None = None,
):
    mcp, profile, enabled = _build_mcp_server(
        state,
        controls,
        port=port,
        private_tab_bridge=private_tab_bridge,
        is_stdio=False,
    )
    full_access = controls.full_access
    hosts = [f"{ENDPOINT.bind_host}:{port}"]
    origins = [f"http://{host}" for host in hosts] + state.list_setting("allowed_origins")
    if any("*" in origin or not origin.startswith(("https://", "http://")) for origin in origins):
        raise ValueError("allowed_origins requires exact HTTP or HTTPS origins")
    security = TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=origins)
    # The Google proxy opens multiple HTTP sessions during one desktop task.
    # Keep their connections in a separate pool with the same idle lifetime.
    body_limit = 6 * TEXT_BYTES + 16384 if full_access is not None else 65536
    google_transport = mcp.streamable_http_app(
        transport_security=security, max_sessions=32, session_idle_timeout=MCP_TRANSPORT_IDLE_SECONDS,
        max_request_body_size=body_limit,
    )
    transport = mcp.streamable_http_app(
        transport_security=security, max_sessions=8, session_idle_timeout=MCP_TRANSPORT_IDLE_SECONDS,
        max_request_body_size=body_limit,
    )
    trace = state.trace_transport if state.config.get("trace_mcp_transport") is True else None
    traced_tools = {name for name in profile.catalog if enabled(name)} if trace is not None else set()
    if full_access is not None and trace is not None:
        traced_tools.update(("begin_desktop_session", "shell_run", "filesystem"))
    resolved_public_url = resolve_public_mcp_url(explicit_url=public_url, state=state, port=port)
    oauth = OAuthServer(
        OAuthEndpoints.from_public_url(resolved_public_url),
        state=state,
        access_mode="full" if full_access is not None else "safe",
        persist_tokens=(full_access is None),
        clients_path=oauth_clients_path,
        cimd_fetcher=oauth_cimd_fetcher,
        on_pending_code=oauth_on_pending_code,
    )
    def admin_status() -> dict[str, Any]:
        return {
            "ok": True,
            "pid": os.getpid(),
            "version": VERSION,
            "access_mode": "full" if full_access is not None else "safe",
            "control_activity": controls.activity(),
            "coordination": controls.hub.summary(),
        }

    def admin_release_locks() -> dict[str, Any]:
        released = controls.hub.release_all_locks()
        state.audit("hub_release_all_locks", "L0", "success", 0, detail=f"released={released}")
        return {"ok": True, "released": released, "coordination": controls.hub.summary()}

    def admin_cancel_dispatches() -> dict[str, Any]:
        canceled = controls.dispatcher.stop_all(reason="admin_cancel_all")
        state.audit("hub_cancel_all_dispatches", "L0", "success", 0, detail=f"canceled={canceled}")
        return {"ok": True, "canceled": canceled, "coordination": controls.hub.summary()}

    return BearerGate(
        transport, google_transport, state.token() if full_access is None else "", hosts, origins,
        controls.close_desktop_transport,
        trace=trace, connector_status=state.update_connector_status,
        client_credentials=state.client_token if state.config.get("require_distinct_client_credentials") is True else None,
        trace_tools=traced_tools, full_access=full_access, tab_bridge=controls.tab_bridge,
        oauth=oauth, hub_local_token=hub_local_token,
        admin_status_handler=admin_status, admin_release_locks_handler=admin_release_locks,
        admin_cancel_dispatches_handler=admin_cancel_dispatches,
    )
