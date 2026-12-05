"""Opt-in HTTP correlation and MCP session lifecycle diagnostics."""

from contextlib import contextmanager
from contextvars import ContextVar
import hmac
import json
import logging
import re
import secrets
import time

from mcp_types.version import MODERN_PROTOCOL_VERSIONS


_LOGGER = logging.getLogger(__name__)
_SDK_LOGGERS = ("mcp.server.streamable_http_manager", "mcp.server.streamable_http")
_TRACE_SCOPE = ContextVar("transport_trace_scope", default=None)
_SESSION_ID = re.compile(rb"[0-9a-fA-F]{32}")
_IDLE_MESSAGE = re.compile(r"Session ([0-9a-f]{32}) idle timeout")
_BODY_LIMIT = 8 * 1024
_REQUEST_ID = b"x-gemini-mcp-request-id"
TRACE_PROTOCOLS = {b"2024-11-05", b"2025-03-26", b"2025-06-18", b"2025-11-25"} | {
    version.encode("ascii") for version in MODERN_PROTOCOL_VERSIONS
}
_HTTP_METHODS = frozenset({"POST", "GET", "DELETE", "HEAD", "OPTIONS", "PUT", "PATCH"})
_RPC_METHODS = frozenset({
    "initialize", "notifications/initialized", "notifications/cancelled", "server/discover",
    "ping", "tools/list", "tools/call", "resources/list", "resources/templates/list",
    "resources/read", "resources/subscribe", "resources/unsubscribe", "prompts/list",
    "prompts/get", "completion/complete", "logging/setLevel",
})
_SESSION_ERRORS = frozenset({"Session not found", "Not Found: Session has been terminated"})
_SID_LOG_PREFIXES = {
    "Created new transport with session ID: ": "Created MCP transport session",
    "Rejected request with unknown or expired session ID: ": "Rejected request for unavailable MCP session",
    "Rejecting request for session ": "Rejected request for MCP session owned by a different credential",
    "Terminating session: ": "Terminating MCP transport session",
}


def _single_header(headers, name: bytes) -> bytes | None:
    values = [value for key, value in headers if key.lower() == name]
    return values[0] if len(values) == 1 else None


def _json_object(body: bytes | bytearray) -> dict:
    try:
        value = json.loads(body.decode("utf-8"))
    except (UnicodeError, ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


class IdleSessionWatcher(logging.Filter):
    """Bridge the SDK's per-session idle-timeout log line to a cleanup callback,
    independent of whether trace_mcp_transport is enabled.

    The SDK's own idle expiry is a confirmed session-termination event -- the
    session is gone, not merely disconnected -- so any window lease or task grant
    tied to it must be released the same way an explicit DELETE already releases
    one. trace_mcp_transport defaults to off in production, so this listener must
    never depend on it: it is installed for the server's whole lifetime regardless
    of the trace setting, exactly like TransportTrace's own session_logging() but
    kept as a separate, always-on filter so turning tracing on or off never changes
    whether leases get released.

    This filter never modifies or drops a record -- it only observes the idle-expiry
    line as a side effect and always returns the record unchanged, so it can be
    attached alongside TransportTrace on the same loggers without interfering with
    what TransportTrace itself reports.
    """

    def __init__(self, on_idle):
        super().__init__()
        self._on_idle = on_idle

    @contextmanager
    def session_logging(self):
        loggers = [logging.getLogger(name) for name in _SDK_LOGGERS]
        for logger in loggers:
            logger.addFilter(self)
        try:
            yield
        finally:
            for logger in loggers:
                logger.removeFilter(self)

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.msg
        if isinstance(message, str):
            idle = _IDLE_MESSAGE.fullmatch(message)
            if idle:
                try:
                    self._on_idle(idle[1])
                except Exception:  # noqa: BLE001 - a cleanup callback must never break logging
                    _LOGGER.warning("Idle-session lease cleanup callback failed.")
        return True


class TransportTrace(logging.Filter):
    def __init__(self, emit, tools=()):
        super().__init__()
        self._emit = emit
        self._tools = frozenset(tools)
        self._key = secrets.token_bytes(32)
        self._write_failed = False

    @contextmanager
    def session_logging(self):
        # The pinned MCP SDK emits idle expiry from its session task, which
        # inherits the pool context when the opening HTTP request starts it.
        loggers = [logging.getLogger(name) for name in _SDK_LOGGERS]
        for logger in loggers:
            logger.addFilter(self)
        try:
            yield
        finally:
            for logger in loggers:
                logger.removeFilter(self)

    def _sid(self, value: bytes | None) -> str | None:
        if value is not None and _SESSION_ID.fullmatch(value):
            return hmac.digest(self._key, value, "sha256").hex()[:20]
        return None

    def _report(self, event: dict) -> None:
        try:
            self._emit(event)
        except OSError:
            if not self._write_failed:
                self._write_failed = True
                _LOGGER.warning("Unable to write MCP transport trace")

    def filter(self, record: logging.LogRecord) -> bool | logging.LogRecord:
        scope = _TRACE_SCOPE.get()
        if scope is None or scope[0] is not self:
            return True
        message = record.msg
        if not isinstance(message, str):
            return True
        idle = _IDLE_MESSAGE.fullmatch(message)
        if idle:
            sid = self._sid(idle[1].encode("ascii"))
            self._report({"event": "session", "pool": scope[1], "sid_in": sid, "reason": "idle_timeout"})
        replacement = "MCP session idle timeout" if idle else next(
            (safe for prefix, safe in _SID_LOG_PREFIXES.items() if message.startswith(prefix)), None,
        )
        if message.startswith("Session ") and message.endswith(" crashed"):
            replacement = "MCP transport session crashed"
        if replacement is None:
            return True
        sanitized = logging.makeLogRecord(record.__dict__.copy())
        # A rejected SID is requester-controlled and can contain arbitrary text.
        sanitized.msg = replacement
        sanitized.args = ()
        return sanitized

    def _rpc_fields(self, body: bytearray) -> tuple[str | None, str | None]:
        request = _json_object(body)
        method = request.get("method")
        if request.get("jsonrpc") != "2.0" or not isinstance(method, str) or method not in _RPC_METHODS:
            return None, None
        params = request.get("params")
        name = params.get("name") if method == "tools/call" and isinstance(params, dict) else None
        return method, name if isinstance(name, str) and name in self._tools else None

    async def request(self, dispatch, scope, receive, send, *, pool, authorized, rejection):
        request_id = secrets.token_hex(8)
        started = time.monotonic()
        method = scope["method"]
        headers = scope["headers"]
        path_matches = scope["path"] == "/mcp"
        protocol = _single_header(headers, b"mcp-protocol-version")
        session_header_present = any(key.lower() == b"mcp-session-id" for key, _ in headers)
        sid_in = self._sid(_single_header(headers, b"mcp-session-id")) if authorized and path_matches else None
        media_type = (_single_header(headers, b"content-type") or b"").split(b";", 1)[0].strip().lower()
        encoding = _single_header(headers, b"content-encoding")
        body = bytearray() if (authorized and rejection is None and method == "POST"
                              and media_type == b"application/json" and encoding in {None, b"identity"}) else None
        rpc_method = tool_name = sid_issued = status = None
        disconnected = complete = reported = session_not_found = asgi_error = False
        response_streamed = False
        response_format = None
        response_bytes = 0

        async def observed_receive():
            nonlocal body, rpc_method, tool_name, disconnected
            message = await receive()
            if message["type"] == "http.disconnect" and not complete:
                disconnected = True
                body = None
            elif message["type"] == "http.request" and body is not None:
                chunk = message.get("body", b"")
                if len(body) + len(chunk) > _BODY_LIMIT:
                    body = None
                else:
                    body.extend(chunk)
                    if not message.get("more_body", False):
                        rpc_method, tool_name = self._rpc_fields(body)
                        body = None
            return message

        def report():
            nonlocal reported
            if reported:
                return
            reported = True
            reason = rejection
            if disconnected or status == 499:
                reason = "client_disconnect"
            elif reason == "client_session_unavailable" or session_not_found:
                reason = "session_not_found"
            elif method == "DELETE" and complete and status in {200, 204} and sid_in:
                reason = "terminated"
            elif reason is None:
                if asgi_error or (status is not None and status >= 500):
                    reason = "asgi_error" if asgi_error else "mcp_error"
                elif not complete:
                    reason = "response_incomplete"
                elif status is not None and status >= 400:
                    reason = "mcp_rejected"
            self._report({
                "event": "http", "request_id": request_id, "http_method": method if method in _HTTP_METHODS else "OTHER",
                "path": "/mcp" if path_matches else "<other>", "http_status": status,
                "duration_ms": round((time.monotonic() - started) * 1000), "pool": pool,
                "sid_in": sid_in, "sid_issued": sid_issued, "mcp_method": rpc_method, "tool_name": tool_name,
                "reason": reason, "disconnected": disconnected, "complete": complete,
                "bearer_valid": authorized, "session_header_present": session_header_present,
                "protocol": protocol.decode("ascii") if protocol in TRACE_PROTOCOLS else None,
                "response_format": response_format, "response_bytes": response_bytes,
            })

        async def observed_send(message):
            nonlocal status, sid_issued, complete, session_not_found, response_streamed
            nonlocal response_format, response_bytes
            if message["type"] == "http.response.start":
                response_headers = message.get("headers", ())
                if authorized:
                    message = {**message, "headers": [*response_headers, (_REQUEST_ID, request_id.encode("ascii"))]}
                await send(message)
                status = message["status"]
                content_type = _single_header(response_headers, b"content-type") or b""
                response_type = content_type.split(b";", 1)[0].strip().lower()
                if response_type in {b"application/json", b"text/event-stream"}:
                    response_format = response_type.decode("ascii")
                issued = self._sid(_single_header(response_headers, b"mcp-session-id")) if authorized else None
                sid_issued = issued if issued != sid_in and status in {200, 204} else None
                return
            await send(message)
            if message["type"] == "http.response.body":
                response_body = message.get("body", b"")
                response_bytes += len(response_body)
                if message.get("more_body", False):
                    response_streamed = True
                    return
                if (status == 404 and authorized and path_matches and rejection is None
                        and response_format == "application/json" and not response_streamed
                        and len(response_body) <= 1024):
                    error = _json_object(response_body).get("error")
                    if isinstance(error, dict):
                        detail = error.get("message")
                        session_not_found = isinstance(detail, str) and detail in _SESSION_ERRORS
                complete = True
                report()

        token = _TRACE_SCOPE.set((self, pool))
        try:
            await dispatch(scope, observed_receive, observed_send, request_id=request_id)
        except Exception:
            asgi_error = True
            raise
        finally:
            _TRACE_SCOPE.reset(token)
            report()
