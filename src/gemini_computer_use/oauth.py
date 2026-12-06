"""Standard MCP OAuth 2.1 (RFC 9728, RFC 8414, RFC 7591, CIMD, PKCE S256, RFC 8707/9207)."""

from __future__ import annotations

from base64 import urlsafe_b64encode
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from hashlib import sha256
import html
import json
import logging
import os
from pathlib import Path
import re
import secrets
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import ProxyHandler, Request, build_opener

from starlette.datastructures import Headers
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .endpoint import ENDPOINT
from .state import LocalState, dpapi


MCP_SCOPE = "mcp:tools"
ACCESS_TOKEN_TTL_SECONDS = 3600
REFRESH_TOKEN_TTL_SECONDS = 30 * 24 * 3600
AUTH_CODE_TTL_SECONDS = 120
PENDING_AUTH_TTL_SECONDS = 300
MAX_PENDING_AUTH_ATTEMPTS = 5
CIMD_CACHE_TTL_SECONDS = 300
MAX_CIMD_BYTES = 65536
MAX_REGISTERED_CLIENTS = 256
MAX_ACTIVE_TOKENS = 512

_CODE_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{43,128}$")
_CODE_VERIFIER_RE = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_logger = logging.getLogger(__name__)


def default_user_data_dir() -> Path:
    """Return the fixed user data directory isolated from program binaries."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    base = Path(local_app_data) if local_app_data else (Path.home() / "AppData" / "Local")
    return (base / "GeminiComputerUseMCP").resolve()


def default_oauth_clients_path() -> Path:
    """Return a fixed absolute path for persisted DCR client registrations."""
    return (default_user_data_dir() / "oauth-clients.json").resolve()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """Atomically write bytes to path using a temp file and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    try:
        with tmp.open("xb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _describe_uri_diff(expected: str, actual: str) -> str:
    """Return a concise character-level mismatch summary for two URIs."""
    if expected == actual:
        return "exact_match"
    limit = min(len(expected), len(actual))
    first_diff = next((i for i in range(limit) if expected[i] != actual[i]), limit)
    return (
        f"first_diff_at={first_diff} "
        f"(expected_len={len(expected)}, actual_len={len(actual)}, "
        f"expected_tail={expected[max(0, first_diff - 8):first_diff + 24]!r}, "
        f"actual_tail={actual[max(0, first_diff - 8):first_diff + 24]!r})"
    )


@dataclass(frozen=True)
class OAuthEndpoints:
    """Canonical public URLs and local route sets for the single MCP/OAuth listener."""

    public_mcp_url: str
    origin: str
    prefix: str
    mcp_path: str
    issuer: str
    resource: str
    resource_metadata_url: str
    authorization_server_metadata_url: str
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str
    mcp_paths: frozenset[str]
    prm_paths: frozenset[str]
    asm_paths: frozenset[str]
    authorize_paths: frozenset[str]
    token_paths: frozenset[str]
    register_paths: frozenset[str]

    @classmethod
    def from_public_url(cls, public_url: str) -> OAuthEndpoints:
        parsed = urlsplit(public_url)
        if parsed.scheme not in {"https", "http"} or not parsed.netloc or not parsed.path or parsed.path == "/":
            raise ValueError("Public MCP URL must include scheme, host, and endpoint path.")
        origin = f"{parsed.scheme}://{parsed.netloc}"
        mcp_path = parsed.path.rstrip("/")
        if mcp_path.endswith("/mcp"):
            prefix = mcp_path[:-len("/mcp")]
        else:
            prefix = mcp_path.rsplit("/", 1)[0]
        issuer = f"{origin}{prefix}"
        resource = f"{origin}{mcp_path}"

        mcp_paths = {"/mcp", mcp_path}
        prm_paths = {
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
            f"/.well-known/oauth-protected-resource{mcp_path}",
        }
        asm_paths = {
            "/.well-known/oauth-authorization-server",
        }
        authorize_paths = {"/authorize"}
        token_paths = {"/token"}
        register_paths = {"/register"}
        if prefix:
            prm_paths.update({
                f"{prefix}/.well-known/oauth-protected-resource",
                f"{prefix}/.well-known/oauth-protected-resource/mcp",
            })
            asm_paths.update({
                f"{prefix}/.well-known/oauth-authorization-server",
                f"/.well-known/oauth-authorization-server{prefix}",
            })
            authorize_paths.add(f"{prefix}/authorize")
            token_paths.add(f"{prefix}/token")
            register_paths.add(f"{prefix}/register")

        return cls(
            public_mcp_url=resource,
            origin=origin,
            prefix=prefix,
            mcp_path=mcp_path,
            issuer=issuer,
            resource=resource,
            resource_metadata_url=f"{issuer}/.well-known/oauth-protected-resource",
            authorization_server_metadata_url=f"{issuer}/.well-known/oauth-authorization-server",
            authorization_endpoint=f"{issuer}/authorize",
            token_endpoint=f"{issuer}/token",
            registration_endpoint=f"{issuer}/register",
            mcp_paths=frozenset(mcp_paths),
            prm_paths=frozenset(prm_paths),
            asm_paths=frozenset(asm_paths),
            authorize_paths=frozenset(authorize_paths),
            token_paths=frozenset(token_paths),
            register_paths=frozenset(register_paths),
        )


def resolve_public_mcp_url(
    *,
    explicit_url: str | None = None,
    state: LocalState | None = None,
    port: int = ENDPOINT.bind_port,
    ssh_state_dir: Path | None = None,
) -> str:
    """Resolve the canonical public MCP URL without mutating any local config."""
    candidates: list[str] = []
    if explicit_url:
        candidates.append(explicit_url.strip())
    if state is not None:
        configured = state.config.get("public_url")
        if isinstance(configured, str) and configured.strip():
            candidates.append(configured.strip())
    env_url = os.environ.get("GEMINI_MCP_PUBLIC_URL", "").strip()
    if env_url:
        candidates.append(env_url)

    for candidate in candidates:
        parsed = urlsplit(candidate)
        if parsed.scheme in {"https", "http"} and parsed.netloc and parsed.path not in {"", "/"}:
            return candidate

    ssh_dir = ssh_state_dir or (Path(__file__).resolve().parents[2] / ".state" / "ssh-v2")
    dpapi_path = ssh_dir / "public-url.dpapi"
    if dpapi_path.is_file():
        try:
            url = dpapi(dpapi_path.read_bytes(), protect=False).decode("ascii").strip()
            parsed = urlsplit(url)
            gateway_path = ssh_dir / "gateway.json"
            if gateway_path.is_file():
                gateway = json.loads(gateway_path.read_text(encoding="utf-8-sig"))
                origin = gateway.get("origin", "").rstrip("/")
                if origin and urlsplit(origin).netloc != parsed.netloc:
                    raise ValueError("public-url.dpapi netloc does not match gateway.json")
            if parsed.scheme == "https" and parsed.netloc and parsed.path not in {"", "/"}:
                return url
        except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
            pass

    return f"http://{ENDPOINT.bind_host}:{port}{ENDPOINT.path}"


def validate_redirect_uri(uri: str) -> str:
    """Allow only HTTPS redirect URIs or HTTP loopback callbacks (no fragments)."""
    if not isinstance(uri, str) or not uri or not uri.isascii() or any(ord(c) <= 32 or ord(c) == 127 for c in uri):
        raise ValueError("Invalid redirect_uri.")
    if "#" in uri:
        raise ValueError("redirect_uri must not contain a fragment.")
    parsed = urlsplit(uri)
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("redirect_uri must not contain userinfo.")
    if parsed.scheme == "https":
        if not parsed.hostname or "*" in parsed.hostname:
            raise ValueError("HTTPS redirect_uri requires a valid hostname.")
        return uri
    if parsed.scheme == "http":
        if parsed.hostname not in _LOOPBACK_HOSTS:
            raise ValueError("HTTP redirect_uri is restricted to loopback hosts.")
        return uri
    raise ValueError("Unsupported redirect_uri scheme.")


def is_cimd_client_id(client_id: str) -> bool:
    """Return True if client_id is an HTTPS URL eligible for CIMD discovery."""
    if not isinstance(client_id, str) or not client_id.isascii() or any(ord(c) <= 32 for c in client_id):
        return False
    parsed = urlsplit(client_id)
    return (
        parsed.scheme == "https"
        and bool(parsed.hostname)
        and parsed.path not in {"", "/"}
        and not parsed.fragment
        and parsed.username is None
        and parsed.password is None
    )


def default_cimd_fetcher(url: str) -> dict:
    """Fetch and parse a Client ID Metadata Document over HTTPS."""
    parsed = urlsplit(url)
    if parsed.scheme != "https":
        raise ValueError("CIMD client_id must use HTTPS.")
    request = Request(url, headers={"Accept": "application/json", "User-Agent": "Gemini-ComputerUse-MCP-OAuth/1.0"})
    opener = build_opener(ProxyHandler({}))
    try:
        with opener.open(request, timeout=5) as response:
            if response.status != 200:
                raise ValueError(f"CIMD fetch returned HTTP {response.status}.")
            raw = response.read(MAX_CIMD_BYTES + 1)
    except (HTTPError, URLError, OSError, TimeoutError) as exc:
        raise ValueError("Failed to fetch CIMD metadata document.") from exc
    if len(raw) > MAX_CIMD_BYTES:
        raise ValueError("CIMD metadata document exceeds size limit.")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("CIMD metadata must be a JSON object.")
    return data


@dataclass(frozen=True)
class OAuthClient:
    client_id: str
    redirect_uris: tuple[str, ...]
    client_name: str
    token_endpoint_auth_method: str = "none"
    client_secret_hash: str | None = None
    is_cimd: bool = False
    grant_types: tuple[str, ...] = ("authorization_code", "refresh_token")
    response_types: tuple[str, ...] = ("code",)
    client_id_issued_at: int = 0


@dataclass
class PendingAuthorization:
    req_id: str
    client: OAuthClient
    redirect_uri: str
    code_challenge: str
    resource: str
    scope: str
    state: str
    local_code: str
    expires_at: float
    attempts: int = 0


@dataclass(frozen=True)
class AuthorizationCode:
    code: str
    client_id: str
    redirect_uri: str
    code_challenge: str
    resource: str
    scope: str
    expires_at: float


@dataclass(frozen=True)
class AccessTokenRecord:
    token: str
    client_id: str
    scope: str
    issuer: str
    audience: str
    family_id: str
    expires_at: float


@dataclass(frozen=True)
class RefreshTokenRecord:
    token: str
    client_id: str
    scope: str
    issuer: str
    audience: str
    family_id: str
    expires_at: float


def _s256_challenge(verifier: str) -> str:
    return urlsafe_b64encode(sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")


def _append_query_params(url: str, params: dict[str, str]) -> str:
    parsed = urlsplit(url)
    existing = parse_qsl(parsed.query, keep_blank_values=True)
    merged = existing + [(k, v) for k, v in params.items() if v is not None]
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(merged), parsed.fragment))


def _no_store_json(payload: dict, status_code: int = 200) -> JSONResponse:
    return JSONResponse(
        payload,
        status_code=status_code,
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


def _oauth_error(error: str, description: str, status_code: int = 400) -> JSONResponse:
    return _no_store_json({"error": error, "error_description": description}, status_code=status_code)


class OAuthServer:
    """In-process OAuth 2.1 Authorization Server + PRM/ASM provider for the single MCP listener."""

    def __init__(
        self,
        endpoints: OAuthEndpoints,
        *,
        state: LocalState | None = None,
        access_mode: str = "safe",
        persist_tokens: bool = True,
        clients_path: Path | None = None,
        cimd_fetcher: Callable[[str], dict] | None = None,
        on_pending_code: Callable[[PendingAuthorization], None] | None = None,
    ) -> None:
        self.endpoints = endpoints
        self.state = state
        self.access_mode = access_mode
        self.persist_tokens = persist_tokens and state is not None
        self._clients_path = (clients_path or default_oauth_clients_path()).resolve()
        self.cimd_fetcher = cimd_fetcher or default_cimd_fetcher
        self.on_pending_code = on_pending_code
        self._lock = threading.Lock()
        self._clients: OrderedDict[str, OAuthClient] = OrderedDict()
        self._cimd_cache: dict[str, tuple[float, OAuthClient]] = {}
        self._pending: dict[str, PendingAuthorization] = {}
        self._codes: dict[str, AuthorizationCode] = {}
        self._access_tokens: OrderedDict[str, AccessTokenRecord] = OrderedDict()
        self._refresh_tokens: OrderedDict[str, RefreshTokenRecord] = OrderedDict()
        self._used_refresh_tokens: OrderedDict[str, str] = OrderedDict()
        self._load_persisted_clients()
        if self.persist_tokens:
            self._load_persisted_refresh_tokens()

    def www_authenticate_header(self) -> str:
        return f'Bearer resource_metadata="{self.endpoints.resource_metadata_url}", scope="{MCP_SCOPE}"'

    def protected_resource_metadata(self) -> dict:
        return {
            "resource": self.endpoints.resource,
            "authorization_servers": [self.endpoints.issuer],
            "bearer_methods_supported": ["header"],
            "scopes_supported": [MCP_SCOPE],
        }

    def authorization_server_metadata(self) -> dict:
        return {
            "issuer": self.endpoints.issuer,
            "authorization_endpoint": self.endpoints.authorization_endpoint,
            "token_endpoint": self.endpoints.token_endpoint,
            "registration_endpoint": self.endpoints.registration_endpoint,
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none", "client_secret_post"],
            "scopes_supported": [MCP_SCOPE],
            "authorization_response_iss_parameter_supported": True,
            "client_id_metadata_document_supported": True,
        }

    def authenticate_bearer(self, presented: bytes) -> AccessTokenRecord | None:
        if not presented.startswith(b"Bearer "):
            return None
        try:
            token = presented[7:].decode("ascii")
        except UnicodeDecodeError:
            return None
        now = time.time()
        with self._lock:
            record = self._access_tokens.get(token)
            if record is None:
                return None
            if record.expires_at <= now:
                self._access_tokens.pop(token, None)
                return None
            if record.issuer != self.endpoints.issuer or record.audience != self.endpoints.resource:
                return None
            return record

    def handles_path(self, path: str) -> bool:
        ep = self.endpoints
        return (
            path in ep.prm_paths
            or path in ep.asm_paths
            or path in ep.register_paths
            or path in ep.authorize_paths
            or path in ep.token_paths
        )

    async def handle_http(self, scope, receive, send) -> bool:
        """Handle an OAuth/metadata HTTP request if path matches; return True if handled."""
        path = scope["path"]
        method = scope["method"].upper()
        ep = self.endpoints

        if path in ep.prm_paths:
            resp = (
                JSONResponse(self.protected_resource_metadata())
                if method == "GET"
                else Response(status_code=405, headers={"Allow": "GET"})
            )
            await resp(scope, receive, send)
            return True

        if path in ep.asm_paths:
            resp = (
                JSONResponse(self.authorization_server_metadata())
                if method == "GET"
                else Response(status_code=405, headers={"Allow": "GET"})
            )
            await resp(scope, receive, send)
            return True

        if path in ep.register_paths:
            resp = (
                await self._handle_register(scope, receive)
                if method == "POST"
                else Response(status_code=405, headers={"Allow": "POST"})
            )
            await resp(scope, receive, send)
            return True

        if path in ep.authorize_paths:
            if method == "GET":
                resp = self._handle_authorize_get(scope)
            elif method == "POST":
                resp = await self._handle_authorize_post(scope, receive)
            else:
                resp = Response(status_code=405, headers={"Allow": "GET, POST"})
            await resp(scope, receive, send)
            return True

        if path in ep.token_paths:
            resp = (
                await self._handle_token(scope, receive)
                if method == "POST"
                else Response(status_code=405, headers={"Allow": "POST"})
            )
            await resp(scope, receive, send)
            return True

        return False

    async def _read_body(self, receive, limit: int = 65536) -> bytes:
        chunks: list[bytes] = []
        total = 0
        while True:
            message = await receive()
            if message["type"] != "http.request":
                continue
            body = message.get("body", b"")
            total += len(body)
            if total > limit:
                raise ValueError("Request body too large.")
            chunks.append(body)
            if not message.get("more_body", False):
                break
        return b"".join(chunks)

    def _resolve_client(self, client_id: str) -> OAuthClient | None:
        if not client_id:
            return None
        with self._lock:
            existing = self._clients.get(client_id)
            if existing is not None:
                return existing
            cached = self._cimd_cache.get(client_id)
            if cached is not None and cached[0] > time.time():
                return cached[1]
        if not is_cimd_client_id(client_id):
            return None
        try:
            doc = self.cimd_fetcher(client_id)
            if doc.get("client_id") != client_id:
                return None
            raw_uris = doc.get("redirect_uris")
            if not isinstance(raw_uris, list) or not raw_uris:
                return None
            validated_uris = tuple(validate_redirect_uri(u) for u in raw_uris)
            auth_method = doc.get("token_endpoint_auth_method", "none")
            if auth_method not in {"none", "client_secret_post"}:
                return None
            name = doc.get("client_name")
            client_name = name if isinstance(name, str) and name.strip() else client_id
            client = OAuthClient(
                client_id=client_id,
                redirect_uris=validated_uris,
                client_name=client_name[:120],
                token_endpoint_auth_method=auth_method,
                is_cimd=True,
            )
        except (ValueError, TypeError, json.JSONDecodeError):
            return None
        with self._lock:
            self._cimd_cache[client_id] = (time.time() + CIMD_CACHE_TTL_SECONDS, client)
        return client

    async def _handle_register(self, scope, receive) -> Response:
        try:
            raw = await self._read_body(receive)
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            return _oauth_error("invalid_client_metadata", "Request body must be valid JSON.")
        if not isinstance(payload, dict):
            return _oauth_error("invalid_client_metadata", "Client metadata must be a JSON object.")

        raw_uris = payload.get("redirect_uris")
        if not isinstance(raw_uris, list) or not raw_uris or len(raw_uris) > 16:
            return _oauth_error("invalid_redirect_uri", "redirect_uris must be a non-empty list.")
        try:
            redirect_uris = tuple(validate_redirect_uri(u) for u in raw_uris)
        except ValueError as exc:
            return _oauth_error("invalid_redirect_uri", str(exc))

        auth_method = payload.get("token_endpoint_auth_method", "none")
        if auth_method not in {"none", "client_secret_post"}:
            return _oauth_error("invalid_client_metadata", "Unsupported token_endpoint_auth_method.")

        grant_types = payload.get("grant_types", ["authorization_code", "refresh_token"])
        if not isinstance(grant_types, list) or not set(grant_types).issubset({"authorization_code", "refresh_token"}):
            return _oauth_error("invalid_client_metadata", "Unsupported grant_types.")

        response_types = payload.get("response_types", ["code"])
        if not isinstance(response_types, list) or not set(response_types).issubset({"code"}):
            return _oauth_error("invalid_client_metadata", "Unsupported response_types.")

        client_name = payload.get("client_name")
        if not isinstance(client_name, str) or not client_name.strip():
            client_name = "MCP Client"
        client_name = client_name.strip()[:120]

        client_id = f"gcu-client-{secrets.token_urlsafe(16)}"
        client_secret: str | None = None
        secret_hash: str | None = None
        if auth_method == "client_secret_post":
            client_secret = f"gcu-secret-{secrets.token_urlsafe(24)}"
            secret_hash = sha256(client_secret.encode("ascii")).hexdigest()

        issued_at = int(time.time())
        client = OAuthClient(
            client_id=client_id,
            redirect_uris=redirect_uris,
            client_name=client_name,
            token_endpoint_auth_method=auth_method,
            client_secret_hash=secret_hash,
            grant_types=tuple(grant_types),
            response_types=tuple(response_types),
            client_id_issued_at=issued_at,
        )
        with self._lock:
            if len(self._clients) >= MAX_REGISTERED_CLIENTS:
                self._clients.popitem(last=False)
            self._clients[client_id] = client
            self._save_persisted_clients_locked()

        response_body: dict = {
            "client_id": client_id,
            "client_id_issued_at": issued_at,
            "redirect_uris": list(redirect_uris),
            "grant_types": grant_types,
            "response_types": response_types,
            "token_endpoint_auth_method": auth_method,
            "client_name": client_name,
        }
        if client_secret is not None:
            response_body["client_secret"] = client_secret
            response_body["client_secret_expires_at"] = 0
        return _no_store_json(response_body, status_code=201)

    def _handle_authorize_get(self, scope) -> Response:
        query = scope.get("query_string", b"").decode("latin-1")
        params = dict(parse_qsl(query, keep_blank_values=True))
        client_id = params.get("client_id", "")
        redirect_uri = params.get("redirect_uri", "")
        state_param = params.get("state", "")
        response_type = params.get("response_type", "")
        code_challenge = params.get("code_challenge", "")
        code_challenge_method = params.get("code_challenge_method", "")
        resource = params.get("resource", "")
        requested_scope = params.get("scope", MCP_SCOPE).strip() or MCP_SCOPE

        client = self._resolve_client(client_id)
        if client is None:
            with self._lock:
                registered_count = len(self._clients)
            msg = (
                f"[OAuth] /authorize 校验失败: invalid_client "
                f"(未找到 client_id={client_id!r}, 当前已注册客户端数={registered_count})"
            )
            _logger.warning(msg)
            print(msg, flush=True)
            return self._render_error_page("无效的客户端 (invalid_client)")
        if not redirect_uri or redirect_uri not in client.redirect_uris:
            diffs = [
                f"{reg!r}: {_describe_uri_diff(reg, redirect_uri)}"
                for reg in client.redirect_uris
            ]
            msg = (
                f"[OAuth] /authorize 校验失败: invalid_redirect_uri "
                f"(client_id={client_id!r}, 收到 redirect_uri={redirect_uri!r}, "
                f"已注册列表={list(client.redirect_uris)!r}, 逐字比对差异={diffs})"
            )
            _logger.warning(msg)
            print(msg, flush=True)
            return self._render_error_page("无效的回调地址 (invalid_redirect_uri)")

        def error_redirect(code: str, desc: str) -> RedirectResponse:
            target = _append_query_params(redirect_uri, {
                "error": code,
                "error_description": desc,
                "state": state_param or None,
                "iss": self.endpoints.issuer,
            })
            return RedirectResponse(target, status_code=302)

        if response_type != "code":
            return error_redirect("unsupported_response_type", "Only response_type=code is supported.")
        if code_challenge_method != "S256" or not _CODE_CHALLENGE_RE.fullmatch(code_challenge):
            return error_redirect("invalid_request", "PKCE with code_challenge_method=S256 is required.")
        if resource != self.endpoints.resource:
            return error_redirect("invalid_target", "resource must match the canonical MCP resource URL.")
        scopes = requested_scope.split()
        if not scopes or any(s != MCP_SCOPE for s in scopes):
            return error_redirect("invalid_scope", f"Only scope '{MCP_SCOPE}' is supported.")

        pending = PendingAuthorization(
            req_id=secrets.token_urlsafe(24),
            client=client,
            redirect_uri=redirect_uri,
            code_challenge=code_challenge,
            resource=resource,
            scope=MCP_SCOPE,
            state=state_param,
            local_code=f"{secrets.randbelow(1_000_000):06d}",
            expires_at=time.time() + PENDING_AUTH_TTL_SECONDS,
        )
        with self._lock:
            now = time.time()
            for key in [k for k, v in self._pending.items() if v.expires_at <= now]:
                self._pending.pop(key, None)
            self._pending[pending.req_id] = pending

        self._notify_pending_code(pending)
        return self._render_consent_page(pending)

    def _notify_pending_code(self, pending: PendingAuthorization) -> None:
        if self.on_pending_code is not None:
            self.on_pending_code(pending)
            return
        print(
            f"[OAuth] 授权确认请求: client={pending.client.client_name} | "
            f"本机 6 位一次性验证码: {pending.local_code} (有效期 {PENDING_AUTH_TTL_SECONDS}s)",
            flush=True,
        )
        if self.state is not None:
            try:
                self.state.folder.mkdir(parents=True, exist_ok=True)
                payload = {
                    "req_id": pending.req_id,
                    "client_id": pending.client.client_id,
                    "client_name": pending.client.client_name,
                    "local_code": pending.local_code,
                    "expires_at": int(pending.expires_at),
                }
                (self.state.folder / "oauth-pending.json").write_text(
                    json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
                )
            except OSError:
                pass

    async def _handle_authorize_post(self, scope, receive) -> Response:
        try:
            raw = await self._read_body(receive, limit=16384)
            form = dict(parse_qsl(raw.decode("utf-8"), keep_blank_values=True))
        except (ValueError, UnicodeDecodeError):
            return self._render_error_page("无效的表单请求。")

        req_id = form.get("req_id", "")
        action = form.get("action", "")
        submitted_code = form.get("local_code", "").strip()

        with self._lock:
            pending = self._pending.get(req_id)
            if pending is None or pending.expires_at <= time.time():
                self._pending.pop(req_id, None)
                return self._render_error_page("授权请求不存在或已过期，请重新发起连接。")

            if action == "deny":
                self._pending.pop(req_id, None)
                if self.state is not None:
                    self.state.audit("oauth_authorize", "L2", "denied", 0)
                target = _append_query_params(pending.redirect_uri, {
                    "error": "access_denied",
                    "state": pending.state or None,
                    "iss": self.endpoints.issuer,
                })
                return RedirectResponse(target, status_code=302)

            if action != "approve":
                return self._render_error_page("未知操作。")

            pending.attempts += 1
            if not secrets.compare_digest(submitted_code, pending.local_code):
                if pending.attempts >= MAX_PENDING_AUTH_ATTEMPTS:
                    self._pending.pop(req_id, None)
                    return self._render_error_page("本机验证码错误次数过多，本次授权请求已作废。")
                return self._render_consent_page(
                    pending,
                    error_message=f"本机 6 位验证码不匹配（剩余 {MAX_PENDING_AUTH_ATTEMPTS - pending.attempts} 次机会）。",
                    status_code=400,
                )

            self._pending.pop(req_id, None)
            code_value = secrets.token_urlsafe(32)
            self._codes[code_value] = AuthorizationCode(
                code=code_value,
                client_id=pending.client.client_id,
                redirect_uri=pending.redirect_uri,
                code_challenge=pending.code_challenge,
                resource=pending.resource,
                scope=pending.scope,
                expires_at=time.time() + AUTH_CODE_TTL_SECONDS,
            )

        if self.state is not None:
            self.state.audit("oauth_authorize", "L2", "success", 0)

        target = _append_query_params(pending.redirect_uri, {
            "code": code_value,
            "state": pending.state or None,
            "iss": self.endpoints.issuer,
        })
        return RedirectResponse(target, status_code=302)

    async def _handle_token(self, scope, receive) -> Response:
        try:
            raw = await self._read_body(receive, limit=32768)
            form = dict(parse_qsl(raw.decode("utf-8"), keep_blank_values=True))
        except (ValueError, UnicodeDecodeError):
            return _oauth_error("invalid_request", "Token request must be form-urlencoded.")

        grant_type = form.get("grant_type", "")
        if grant_type == "authorization_code":
            return self._exchange_authorization_code(form)
        if grant_type == "refresh_token":
            return self._exchange_refresh_token(form)
        return _oauth_error("unsupported_grant_type", "Supported grant_types: authorization_code, refresh_token.")

    def _verify_client_secret(self, client: OAuthClient | None, form: dict[str, str]) -> bool:
        if client is None or client.client_secret_hash is None:
            return True
        secret = form.get("client_secret", "")
        if not secret:
            return False
        presented_hash = sha256(secret.encode("ascii")).hexdigest()
        return secrets.compare_digest(presented_hash, client.client_secret_hash)

    def _exchange_authorization_code(self, form: dict[str, str]) -> Response:
        code_value = form.get("code", "")
        client_id = form.get("client_id", "")
        redirect_uri = form.get("redirect_uri", "")
        code_verifier = form.get("code_verifier", "")
        resource = form.get("resource", "")

        if not code_value or not client_id or not redirect_uri or not code_verifier:
            return _oauth_error("invalid_request", "Missing required token parameters.")
        if not _CODE_VERIFIER_RE.fullmatch(code_verifier):
            return _oauth_error("invalid_grant", "Malformed code_verifier.")

        with self._lock:
            record = self._codes.pop(code_value, None)
        if record is None or record.expires_at <= time.time():
            return _oauth_error("invalid_grant", "Authorization code is invalid or expired.")
        if record.client_id != client_id or record.redirect_uri != redirect_uri:
            return _oauth_error("invalid_grant", "client_id or redirect_uri mismatch.")
        if resource and resource != record.resource:
            return _oauth_error("invalid_target", "resource mismatch.")

        client = self._resolve_client(client_id)
        if not self._verify_client_secret(client, form):
            return _oauth_error("invalid_client", "Client authentication failed.", status_code=401)

        if not secrets.compare_digest(_s256_challenge(code_verifier), record.code_challenge):
            return _oauth_error("invalid_grant", "PKCE code_verifier verification failed.")

        family_id = secrets.token_hex(16)
        return self._issue_token_pair(client_id, record.scope, record.resource, family_id)

    def _exchange_refresh_token(self, form: dict[str, str]) -> Response:
        refresh_value = form.get("refresh_token", "")
        client_id = form.get("client_id", "")
        resource = form.get("resource", "")

        if not refresh_value:
            return _oauth_error("invalid_request", "Missing refresh_token.")

        with self._lock:
            replayed_family = self._used_refresh_tokens.get(refresh_value)
            if replayed_family is not None:
                self._revoke_family_locked(replayed_family)
                if self.persist_tokens:
                    self._save_persisted_refresh_tokens_locked()
                return _oauth_error("invalid_grant", "Refresh token reuse detected; session revoked.")

            record = self._refresh_tokens.pop(refresh_value, None)
            if record is not None:
                self._used_refresh_tokens[refresh_value] = record.family_id
                if len(self._used_refresh_tokens) > MAX_ACTIVE_TOKENS:
                    self._used_refresh_tokens.popitem(last=False)

        if record is None or record.expires_at <= time.time():
            return _oauth_error("invalid_grant", "Refresh token is invalid or expired.")
        if client_id and client_id != record.client_id:
            return _oauth_error("invalid_grant", "client_id mismatch.")
        if resource and resource != record.audience:
            return _oauth_error("invalid_target", "resource mismatch.")

        client = self._resolve_client(record.client_id)
        if not self._verify_client_secret(client, form):
            return _oauth_error("invalid_client", "Client authentication failed.", status_code=401)

        return self._issue_token_pair(record.client_id, record.scope, record.audience, record.family_id)

    def _revoke_family_locked(self, family_id: str) -> None:
        for tok in [k for k, v in self._access_tokens.items() if v.family_id == family_id]:
            self._access_tokens.pop(tok, None)
        for tok in [k for k, v in self._refresh_tokens.items() if v.family_id == family_id]:
            self._refresh_tokens.pop(tok, None)

    def _issue_token_pair(self, client_id: str, scope: str, audience: str, family_id: str) -> Response:
        now = time.time()
        access_token = f"gcu-oa.{secrets.token_urlsafe(32)}"
        refresh_token = f"gcu-rt.{secrets.token_urlsafe(32)}"
        access_rec = AccessTokenRecord(
            token=access_token,
            client_id=client_id,
            scope=scope,
            issuer=self.endpoints.issuer,
            audience=audience,
            family_id=family_id,
            expires_at=now + ACCESS_TOKEN_TTL_SECONDS,
        )
        refresh_rec = RefreshTokenRecord(
            token=refresh_token,
            client_id=client_id,
            scope=scope,
            issuer=self.endpoints.issuer,
            audience=audience,
            family_id=family_id,
            expires_at=now + REFRESH_TOKEN_TTL_SECONDS,
        )
        with self._lock:
            if len(self._access_tokens) >= MAX_ACTIVE_TOKENS:
                self._access_tokens.popitem(last=False)
            if len(self._refresh_tokens) >= MAX_ACTIVE_TOKENS:
                self._refresh_tokens.popitem(last=False)
            self._access_tokens[access_token] = access_rec
            self._refresh_tokens[refresh_token] = refresh_rec
            if self.persist_tokens:
                self._save_persisted_refresh_tokens_locked()

        return _no_store_json({
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": ACCESS_TOKEN_TTL_SECONDS,
            "refresh_token": refresh_token,
            "scope": scope,
        })

    def _save_persisted_clients_locked(self) -> None:
        try:
            items = [
                {
                    "client_id": rec.client_id,
                    "redirect_uris": list(rec.redirect_uris),
                    "client_name": rec.client_name,
                    "token_endpoint_auth_method": rec.token_endpoint_auth_method,
                    "client_secret_hash": rec.client_secret_hash,
                    "grant_types": list(rec.grant_types),
                    "response_types": list(rec.response_types),
                    "client_id_issued_at": rec.client_id_issued_at,
                }
                for rec in self._clients.values()
                if not rec.is_cimd
            ]
            payload = {"schema_version": 1, "clients": items}
            raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            _atomic_write_bytes(self._clients_path, raw)
        except OSError as exc:
            _logger.warning("[OAuth] 保存 DCR 客户端持久化文件失败 (%s): %s", self._clients_path, exc)

    def _load_persisted_clients(self) -> None:
        sources: list[Path] = []
        if self._clients_path.is_file():
            sources.append(self._clients_path)
        if self._clients_path == default_oauth_clients_path():
            local_app_data = os.environ.get("LOCALAPPDATA")
            base = Path(local_app_data) if local_app_data else (Path.home() / "AppData" / "Local")
            legacy_global = (base / "GeminiComputerUse" / "oauth-clients.json").resolve()
            if legacy_global.is_file() and legacy_global != self._clients_path:
                sources.append(legacy_global)
            if self.state is not None:
                legacy_state = (self.state.folder / "oauth-clients.json").resolve()
                if legacy_state.is_file() and legacy_state != self._clients_path:
                    sources.append(legacy_state)
        if not sources:
            return
        migrated = False
        for src in sources:
            try:
                data = json.loads(src.read_text(encoding="utf-8"))
                items = data.get("clients", []) if isinstance(data, dict) else []
                if not isinstance(items, list):
                    continue
                with self._lock:
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        client_id = item.get("client_id")
                        raw_uris = item.get("redirect_uris")
                        if not isinstance(client_id, str) or not client_id or not isinstance(raw_uris, list) or not raw_uris:
                            continue
                        if client_id in self._clients:
                            continue
                        try:
                            redirect_uris = tuple(validate_redirect_uri(u) for u in raw_uris)
                        except ValueError:
                            continue
                        auth_method = item.get("token_endpoint_auth_method", "none")
                        if auth_method not in {"none", "client_secret_post"}:
                            continue
                        grant_types = item.get("grant_types", ["authorization_code", "refresh_token"])
                        response_types = item.get("response_types", ["code"])
                        client_name = item.get("client_name")
                        if not isinstance(client_name, str) or not client_name.strip():
                            client_name = "MCP Client"
                        rec = OAuthClient(
                            client_id=client_id,
                            redirect_uris=redirect_uris,
                            client_name=client_name.strip()[:120],
                            token_endpoint_auth_method=auth_method,
                            client_secret_hash=item.get("client_secret_hash"),
                            grant_types=tuple(grant_types) if isinstance(grant_types, list) else ("authorization_code", "refresh_token"),
                            response_types=tuple(response_types) if isinstance(response_types, list) else ("code",),
                            client_id_issued_at=int(item.get("client_id_issued_at", 0) or 0),
                        )
                        if len(self._clients) >= MAX_REGISTERED_CLIENTS and client_id not in self._clients:
                            self._clients.popitem(last=False)
                        self._clients[client_id] = rec
                        if src != self._clients_path:
                            migrated = True
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
                _logger.warning("[OAuth] 读取 DCR 客户端持久化文件失败 (%s): %s", src, exc)
        if migrated:
            with self._lock:
                self._save_persisted_clients_locked()

    def _persist_path(self) -> Path | None:
        return self.state.folder / "oauth-refresh.dpapi" if self.state is not None else None

    def _save_persisted_refresh_tokens_locked(self) -> None:
        path = self._persist_path()
        if path is None or self.state is None:
            return
        try:
            now = time.time()
            items = [
                {
                    "token": rec.token,
                    "client_id": rec.client_id,
                    "scope": rec.scope,
                    "issuer": rec.issuer,
                    "audience": rec.audience,
                    "family_id": rec.family_id,
                    "expires_at": rec.expires_at,
                }
                for rec in self._refresh_tokens.values()
                if rec.expires_at > now
            ]
            raw = json.dumps(items).encode("utf-8")
            _atomic_write_bytes(path, dpapi(raw, protect=True))
        except OSError:
            pass

    def _load_persisted_refresh_tokens(self) -> None:
        path = self._persist_path()
        if path is None or not path.is_file():
            return
        try:
            items = json.loads(dpapi(path.read_bytes(), protect=False).decode("utf-8"))
            now = time.time()
            for item in items:
                if item.get("issuer") == self.endpoints.issuer and item.get("expires_at", 0) > now:
                    rec = RefreshTokenRecord(
                        token=item["token"],
                        client_id=item["client_id"],
                        scope=item["scope"],
                        issuer=item["issuer"],
                        audience=item["audience"],
                        family_id=item["family_id"],
                        expires_at=float(item["expires_at"]),
                    )
                    self._refresh_tokens[rec.token] = rec
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            pass

    def _render_consent_page(
        self,
        pending: PendingAuthorization,
        *,
        error_message: str | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        err_html = (
            f'<div class="err">{html.escape(error_message)}</div>'
            if error_message else ""
        )
        mode_label = "完全访问 (Full Access)" if self.access_mode == "full" else "安全日常 (Safe Daily)"
        body = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Gemini-computeruse OAuth 授权确认</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background:#0f172a; color:#e2e8f0; margin:0; padding:24px; display:flex; justify-content:center; align-items:center; min-height:100vh; }}
  .card {{ background:#1e293b; border:1px solid #334155; border-radius:12px; max-width:460px; width:100%; padding:24px; box-shadow:0 10px 30px rgba(0,0,0,.4); }}
  h1 {{ font-size:18px; margin:0 0 12px; color:#f8fafc; }}
  .badge {{ display:inline-block; font-size:12px; padding:3px 8px; border-radius:999px; background:#334155; color:#93c5fd; margin-bottom:14px; }}
  .meta {{ background:#0f172a; border-radius:8px; padding:12px; font-size:13px; line-height:1.6; margin-bottom:16px; word-break:break-all; }}
  .err {{ background:#7f1d1d; color:#fecaca; padding:10px; border-radius:8px; font-size:13px; margin-bottom:14px; }}
  label {{ display:block; font-size:13px; margin-bottom:6px; color:#cbd5e1; }}
  input[type=text] {{ width:100%; box-sizing:border-box; padding:10px 12px; border-radius:8px; border:1px solid #475569; background:#0f172a; color:#f8fafc; font-size:18px; letter-spacing:4px; text-align:center; margin-bottom:16px; }}
  .actions {{ display:flex; gap:10px; }}
  button {{ flex:1; padding:10px 14px; border:none; border-radius:8px; font-size:14px; font-weight:600; cursor:pointer; }}
  .approve {{ background:#2563eb; color:#fff; }}
  .deny {{ background:#334155; color:#e2e8f0; }}
</style>
</head>
<body>
<div class="card">
  <h1>Gemini-computeruse 授权确认</h1>
  <div class="badge">{html.escape(mode_label)}</div>
  {err_html}
  <div class="meta">
    <div><strong>客户端：</strong>{html.escape(pending.client.client_name)}</div>
    <div><strong>Client ID：</strong>{html.escape(pending.client.client_id)}</div>
    <div><strong>目标资源：</strong>{html.escape(pending.resource)}</div>
    <div><strong>授权范围：</strong>{html.escape(pending.scope)}</div>
  </div>
  <form method="post" action="{html.escape(self.endpoints.authorization_endpoint)}">
    <input type="hidden" name="req_id" value="{html.escape(pending.req_id)}">
    <label for="local_code">请输入本机控制台显示的 6 位一次性验证码：</label>
    <input id="local_code" name="local_code" type="text" inputmode="numeric" pattern="[0-9]{{6}}" maxlength="6" autocomplete="one-time-code" placeholder="000000" autofocus>
    <div class="actions">
      <button class="deny" type="submit" name="action" value="deny">拒绝</button>
      <button class="approve" type="submit" name="action" value="approve">批准授权</button>
    </div>
  </form>
</div>
</body>
</html>"""
        return HTMLResponse(
            body,
            status_code=status_code,
            headers={
                "Cache-Control": "no-store",
                "Pragma": "no-cache",
                "X-Frame-Options": "DENY",
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self' https:",
            },
        )

    @staticmethod
    def _render_error_page(message: str, status_code: int = 400) -> HTMLResponse:
        body = f"""<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>授权失败</title></head>
<body style="font-family:sans-serif;background:#0f172a;color:#e2e8f0;padding:32px;">
<div style="max-width:460px;margin:auto;background:#1e293b;padding:24px;border-radius:12px;">
<h2 style="margin-top:0;">无法完成 OAuth 授权</h2>
<p>{html.escape(message)}</p>
</div></body></html>"""
        return HTMLResponse(body, status_code=status_code, headers={"Cache-Control": "no-store"})
