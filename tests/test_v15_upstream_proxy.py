"""v1.5.2: the optional upstream proxy for the isolated browser egress."""

import socket
import threading
import unittest
from unittest.mock import Mock, patch

from gemini_computer_use.browser import (
    IsolatedBrowser,
    _ConnectProxy,
    _DownloadConnection,
    _public_connection,
    parse_upstream_proxy,
)


class FakeUpstream:
    """A minimal CONNECT proxy that agrees to every tunnel and echoes the payload."""

    def __init__(self):
        self.seen = []
        self._server = socket.socket()
        self._server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server.bind(("127.0.0.1", 0))
        self._server.listen(4)
        self.address = self._server.getsockname()
        self._stop = threading.Event()
        threading.Thread(target=self._serve, name="fake-upstream", daemon=True).start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                client, _ = self._server.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(client,), name="fake-upstream-conn",
                             daemon=True).start()

    def _handle(self, client):
        with client:
            request = b""
            while b"\r\n\r\n" not in request:
                chunk = client.recv(1024)
                if not chunk:
                    return
                request += chunk
            self.seen.append(request.split(b"\r\n", 1)[0].decode("latin-1"))
            client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            while True:
                payload = client.recv(1024)
                if not payload:
                    return
                client.sendall(payload)

    def close(self):
        self._stop.set()
        try:
            self._server.close()
        except OSError:
            pass


def connect(proxy, host="example.com", port=443):
    """Send one CONNECT to the local proxy and return the status line and the socket."""
    client = socket.create_connection(("127.0.0.1", proxy.server_port), timeout=5)
    client.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode("ascii"))
    response = b""
    while b"\r\n\r\n" not in response:
        chunk = client.recv(1024)
        if not chunk:
            break
        response += chunk
    return response.split(b"\r\n", 1)[0].decode("latin-1"), client


class UpstreamSetting(unittest.TestCase):
    def test_the_setting_is_off_by_default(self):
        self.assertIsNone(parse_upstream_proxy(None))
        self.assertIsNone(parse_upstream_proxy(""))
        self.assertIsNone(parse_upstream_proxy(False))

    def test_a_loopback_proxy_is_accepted(self):
        self.assertEqual(parse_upstream_proxy("http://127.0.0.1:58847"), ("127.0.0.1", 58847))
        self.assertEqual(parse_upstream_proxy(" http://proxy.corp:8080 "), ("proxy.corp", 8080))

    def test_anything_else_is_rejected(self):
        for value in ("https://127.0.0.1:8080", "127.0.0.1:8080", "http://127.0.0.1",
                      "http://user:pw@127.0.0.1:8080", "http://127.0.0.1:8080/path",
                      "http://127.0.0.1:99999", 8080, True):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    parse_upstream_proxy(value)


class TunnelBehaviour(unittest.TestCase):
    def setUp(self):
        self.upstream = FakeUpstream()
        self.proxy = _ConnectProxy(frozenset({"example.com"}), self.upstream.address)

    def tearDown(self):
        self.proxy.close()
        self.upstream.close()

    def test_allowed_host_is_tunnelled_through_the_upstream(self):
        status, client = connect(self.proxy)
        try:
            self.assertIn("200", status)
            client.sendall(b"ping")
            self.assertEqual(client.recv(4), b"ping")
        finally:
            client.close()
        self.assertEqual(self.upstream.seen, ["CONNECT example.com:443 HTTP/1.1"])

    def test_the_allowlist_still_decides_before_any_tunnel(self):
        status, client = connect(self.proxy, host="evil.example.net")
        client.close()
        self.assertIn("403", status)
        self.assertEqual(self.upstream.seen, [])

    def test_the_local_resolver_is_not_used_in_upstream_mode(self):
        with patch("gemini_computer_use.browser._public_connection",
                   side_effect=AssertionError("local resolution must not run")):
            status, client = connect(self.proxy)
            client.close()
        self.assertIn("200", status)

    def test_a_local_resolver_refusal_still_blocks_direct_mode(self):
        with patch("gemini_computer_use.browser.socket.getaddrinfo",
                   return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.4", 443))]):
            with self.assertRaises(OSError) as caught:
                _public_connection("example.com")
        self.assertIn("proxy", str(caught.exception).casefold())

    def test_downloads_use_the_same_tunnel(self):
        calls = []

        def stop_at_the_tunnel(upstream, host, port, timeout=5):
            calls.append((upstream, host, port))
            raise OSError("the tunnel is enough for this test")

        with patch("gemini_computer_use.browser._proxy_tunnel", side_effect=stop_at_the_tunnel):
            connection = _DownloadConnection("example.com", 5.0, ("127.0.0.1", 59999))
            with self.assertRaises(OSError):
                connection.connect()
        self.assertEqual(calls, [(("127.0.0.1", 59999), "example.com", 443)])

    def test_an_unreachable_upstream_is_a_clean_failure(self):
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        dead = probe.getsockname()
        probe.close()
        proxy = _ConnectProxy(frozenset({"example.com"}), dead)
        try:
            status, client = connect(proxy)
            client.close()
            self.assertIn("502", status)
        finally:
            proxy.close()


class ConfiguredFlag(unittest.TestCase):
    """browser_configured only turns true after a clean close covering every step."""

    def close_with(self, steps, clean=True):
        browser = IsolatedBrowser(["example.com"], headless=True)
        browser._playwright_error = RuntimeError
        context = Mock()
        if not clean:
            context.close.side_effect = RuntimeError("close failed")
        browser._context = context
        browser._verified_steps.update(steps)
        browser.close()
        return browser.verified

    def test_every_documented_step_is_required(self):
        self.assertFalse(self.close_with({"navigate", "snapshot", "click"}))
        self.assertTrue(self.close_with({"navigate", "snapshot", "click", "download"}))

    def test_an_unclean_close_leaves_the_flag_off(self):
        self.assertFalse(self.close_with({"navigate", "snapshot", "click", "download"}, clean=False))


if __name__ == "__main__":
    unittest.main()
