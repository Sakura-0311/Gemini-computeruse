"""Unit tests for OAuth-aware tunnel health checks in start-public.py."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import threading
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_start_public():
    path = REPO_ROOT / "start-public.py"
    spec = spec_from_file_location("start_public_module", path)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


START_PUBLIC = _load_start_public()


class _HandlerState:
    def __init__(self, handler_fn):
        self.handler_fn = handler_fn


def _start_mock_server(handler_fn):
    state = _HandlerState(handler_fn)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state.handler_fn(self, "GET")

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            state.handler_fn(self, "POST")

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


class PublicTunnelHealthTests(unittest.TestCase):
    def test_safe_mode_treats_401_with_oauth_www_authenticate_as_healthy(self):
        def handle(req: BaseHTTPRequestHandler, method: str):
            req.send_response(401)
            req.send_header(
                "WWW-Authenticate",
                'Bearer resource_metadata="http://127.0.0.1/.well-known/oauth-protected-resource"',
            )
            req.end_headers()

        server, thread = _start_mock_server(handle)
        try:
            url = f"http://127.0.0.1:{server.server_port}/abc/mcp"
            self.assertTrue(START_PUBLIC.gateway_is_ready(url, access_mode="safe"))
            self.assertTrue(START_PUBLIC.gateway_is_ready(url, access_mode="full"))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_safe_mode_treats_well_known_protected_resource_200_as_healthy(self):
        def handle(req: BaseHTTPRequestHandler, method: str):
            if req.path.startswith("/.well-known/oauth-protected-resource"):
                body = json.dumps({"resource": "http://127.0.0.1/abc/mcp"}).encode("utf-8")
                req.send_response(200)
                req.send_header("Content-Type", "application/json")
                req.send_header("Content-Length", str(len(body)))
                req.end_headers()
                req.wfile.write(body)
                return
            req.send_response(401)
            req.end_headers()

        server, thread = _start_mock_server(handle)
        try:
            url = f"http://127.0.0.1:{server.server_port}/abc/mcp"
            self.assertTrue(START_PUBLIC.gateway_is_ready(url, access_mode="safe"))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_safe_mode_preserves_legacy_200_server_discover(self):
        def handle(req: BaseHTTPRequestHandler, method: str):
            body = json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "result": {"supportedVersions": ["2026-07-28"]},
            }).encode("utf-8")
            req.send_response(200)
            req.send_header("Content-Type", "application/json")
            req.send_header("Content-Length", str(len(body)))
            req.end_headers()
            req.wfile.write(body)

        server, thread = _start_mock_server(handle)
        try:
            url = f"http://127.0.0.1:{server.server_port}/abc/mcp"
            self.assertTrue(START_PUBLIC.gateway_is_ready(url, access_mode="safe"))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_gateway_errors_and_connection_failures_remain_unhealthy(self):
        for status_code in (502, 503, 504):
            def handle(req: BaseHTTPRequestHandler, method: str, code=status_code):
                req.send_response(code)
                req.end_headers()

            server, thread = _start_mock_server(handle)
            try:
                url = f"http://127.0.0.1:{server.server_port}/abc/mcp"
                self.assertFalse(
                    START_PUBLIC.gateway_is_ready(url, access_mode="safe"),
                    f"Expected {status_code} to fail health check",
                )
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

        # Closed port / connection refused must be unhealthy
        closed_url = f"http://127.0.0.1:{server.server_port}/abc/mcp"
        self.assertFalse(START_PUBLIC.gateway_is_ready(closed_url, access_mode="safe"))
