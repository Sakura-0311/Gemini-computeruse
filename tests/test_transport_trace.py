"""Test opt-in tracing with real private MCP sessions and synthetic ASGI boundaries."""

from contextlib import contextmanager
import json
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from connector_smoke import REQUEST_ID, trace_rows
from desktop_smoke import Client
from p0_rollback_smoke import stage
from gemini_computer_use.server import BearerGate, Controls
from gemini_computer_use.state import LocalState, TRANSPORT_TRACE_LINE_BYTES
from gemini_computer_use.transport_trace import TransportTrace


@contextmanager
def listener(trace: bool | None):
    with TemporaryDirectory() as folder, socket.socket() as sock:
        root = Path(folder)
        setting = "" if trace is None else f"trace_mcp_transport = {str(trace).lower()}\n"
        (root / "config.toml").write_text(
            'tool_profile = "gemini_v1_full"\n' + setting, encoding="ascii",
        )
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        port = sock.getsockname()[1]
        assert port != 8001
        with stage(root, sock) as runtime:
            yield runtime
    with socket.socket() as probe:
        probe.settimeout(1)
        assert probe.connect_ex(("127.0.0.1", port)) != 0, "private listener still running"


class TraceListenerTests(TestCase):
    def test_disabled_is_silent_in_both_pools_and_preserves_google_status(self):
        with (patch("gemini_computer_use.server.TransportTrace") as tracer, listener(None) as (state, port)):
            for user_agent in (None, "Google"):
                client = Client(port, state.token(), user_agent=user_agent)
                status, headers, _ = client.request("POST", "tools/call", {"name": "get_status"})
                self.assertEqual(status, 200)
                self.assertEqual(REQUEST_ID in headers, user_agent == "Google")
                self.assertIn(client.request("DELETE")[0], (200, 204))
            self.assertFalse(state.transport_trace_path.exists())
            tracer.assert_not_called()
            console = json.loads(state.connector_status_path.read_text(encoding="utf-8"))
            self.assertEqual((console["schema_version"], console["tool_name"]), (1, "get_status"))

    def test_old_id_404_correlates_to_issue_and_tool_in_both_pools(self):
        with listener(True) as (state, port):
            for user_agent, pool in ((None, "ordinary"), ("Google", "google")):
                with self.subTest(pool=pool):
                    original = Client(port, state.token(), user_agent=user_agent)
                    stored = original.headers["Mcp-Session-Id"]
                    self.assertIn(original.request("DELETE")[0], (200, 204))
                    with patch.object(Controls, "run", new_callable=AsyncMock) as execute:
                        status, headers, _ = original.request("POST", "tools/call", {
                            "name": "browser_isolated_request_handoff",
                            "arguments": {"lease": "private-tool-arguments", "resume": True},
                        })
                        execute.assert_not_awaited()
                    self.assertEqual(status, 404)
                    get_status, get_headers, _ = original.request("GET")
                    self.assertEqual(get_status, 404)
                    with state.audit_lock:
                        self.assertNotIn(stored, state.transport_trace_path.read_text(encoding="utf-8"))
                    rows = trace_rows(state)
                    issued = next(row for row in rows if row["pool"] == pool and row["mcp_method"] == "initialize")
                    rejected = [row for row in rows if row.get("request_id") == headers[REQUEST_ID]]
                    self.assertEqual(len(rejected), 1)
                    failure = rejected[0]
                    self.assertEqual((failure["tool_name"], failure["mcp_method"], failure["reason"]),
                                     ("browser_isolated_request_handoff", "tools/call", "session_not_found"))
                    self.assertEqual((failure["http_method"], failure["path"], failure["http_status"], failure["pool"]),
                                     ("POST", "/mcp", 404, pool))
                    self.assertRegex(failure["time"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
                    self.assertIsNone(failure["sid_issued"])
                    self.assertRegex(issued["sid_issued"], r"^[0-9a-f]{20}$")
                    self.assertEqual(failure["sid_in"], issued["sid_issued"])
                    get = next(row for row in rows if row.get("request_id") == get_headers[REQUEST_ID])
                    self.assertEqual((get["http_method"], get["http_status"], get["sid_in"], get["tool_name"]),
                                     ("GET", 404, failure["sid_in"], None))
                    deleted = next(row for row in rows if row["pool"] == pool and row["http_method"] == "DELETE")
                    self.assertEqual((deleted["sid_in"], deleted["reason"]), (failure["sid_in"], "terminated"))
                    fresh = Client(port, state.token(), user_agent=user_agent)
                    status, _, _ = fresh.request("POST", "tools/call", {"name": "get_status"})
                    self.assertEqual(status, 200)
                    self.assertIn(fresh.request("DELETE")[0], (200, 204))

    def test_idle_timeout_correlates_with_both_pools_and_not_with_delete(self):
        with (patch("gemini_computer_use.server.MCP_TRANSPORT_IDLE_SECONDS", 0.5),
              self.assertLogs("mcp.server.streamable_http_manager", level="INFO") as logs,
              listener(True) as (state, port)):
            ordinary = Client(port, state.token())
            google = Client(port, state.token(), user_agent="Google")
            deadline = monotonic() + 5
            while True:
                rows = trace_rows(state)
                expiry = [row for row in rows if row["event"] == "session"]
                if len(expiry) == 2:
                    break
                if monotonic() >= deadline:
                    self.fail(f"Expected two idle records, found {expiry}")
                sleep(0.03)
            for client, pool in ((ordinary, "ordinary"), (google, "google")):
                issued = next(row for row in rows if row["pool"] == pool and row.get("mcp_method") == "initialize")
                expired = next(row for row in expiry if row["pool"] == pool)
                self.assertEqual((expired["reason"], expired["sid_in"]), ("idle_timeout", issued["sid_issued"]))
                self.assertEqual(client.request("DELETE")[0], 404)
                self.assertNotIn(client.headers["Mcp-Session-Id"], "\n".join(logs.output))

    def test_writer_caps_lines_and_rotates_with_mixed_old_schema(self):
        with TemporaryDirectory() as folder:
            state = LocalState(Path(folder))
            path = state.transport_trace_path
            old = b'{"stage":"ingress","request_id":"old"}\n'
            path.write_bytes(old)
            state.trace_transport({"event": "http", "request_id": "new"})
            self.assertEqual([row["request_id"] for row in trace_rows(state)], ["new"])
            sample = path.read_bytes().splitlines(keepends=True)[-1]
            longest = "x" * (TRANSPORT_TRACE_LINE_BYTES - len(sample) + len("new"))
            state.trace_transport({"event": "http", "request_id": longest})
            largest_line = path.read_bytes().splitlines(keepends=True)[-1]
            self.assertEqual(len(largest_line), TRANSPORT_TRACE_LINE_BYTES)
            state.trace_transport({"event": "http", "request_id": longest + "x"})
            self.assertEqual(len(path.read_bytes().splitlines()), 3)

            full_file = largest_line * 1024
            path.write_bytes(full_file)
            state.trace_transport({"event": "http", "request_id": "after-rotation"})
            previous = path.with_suffix(".previous.jsonl")
            self.assertEqual(set(Path(folder).iterdir()), {path, previous})
            self.assertEqual(previous.read_bytes(), full_file)
            self.assertEqual(json.loads(path.read_bytes())["request_id"], "after-rotation")


class TraceBoundaryTests(IsolatedAsyncioTestCase):
    async def test_trace_off_does_not_read_a_body_or_change_early_response(self):
        app = AsyncMock()
        gate = BearerGate(app, app, "expected-secret", ["localhost:1"], [], lambda _: None)
        receive = AsyncMock(side_effect=AssertionError("request was read"))
        send = AsyncMock()
        await gate({"type": "http", "method": "POST", "path": "/mcp", "headers": []}, receive, send)
        self.assertEqual(send.await_args_list[0].args[0]["status"], 401)
        receive.assert_not_awaited()
        app.assert_not_awaited()

    async def test_redacts_untrusted_fields_and_ignores_oversized_or_unparseable_body(self):
        for candidate, expected in (
            (b'{"jsonrpc":"2.0","method":"tools/call","params":{"name":"get_status","arguments":{"text":"PRIVATE"}}}',
             ("tools/call", "get_status")),
            (b'{"jsonrpc":"2.0","method":"tools/call","params":{"name":"PRIVATE"}}', ("tools/call", None)),
            (b'{"jsonrpc":"2.0","method":"PRIVATE"}', (None, None)),
            (b'{"jsonrpc":"2.0","method":"tools/call"}' + b" " * 8192, (None, None)),
            (b'{"jsonrpc":"2.0","method":', (None, None)),
        ):
            with self.subTest(expected=expected, size=len(candidate)):
                emitted = []
                trace = TransportTrace(emitted.append, {"get_status"})
                received = AsyncMock(side_effect=[
                    {"type": "http.request", "body": candidate[:10], "more_body": True},
                    {"type": "http.request", "body": candidate[10:]},
                ])
                sid = b"0123456789abcdef0123456789abcdef"

                async def dispatch(scope, receive, send, *, request_id):
                    await receive()
                    await receive()
                    await send({"type": "http.response.start", "status": 200, "headers": [(b"set-cookie", b"PRIVATE")]})
                    await send({"type": "http.response.body", "body": b"PRIVATE"})

                await trace.request(dispatch, {
                    "method": "POST", "path": "/PRIVATE", "query_string": b"x=PRIVATE",
                    "headers": [(b"authorization", b"Bearer PRIVATE"), (b"cookie", b"PRIVATE"),
                                (b"content-type", b"application/json"), (b"mcp-session-id", sid)],
                }, received, AsyncMock(), pool="ordinary", authorized=True, rejection=None)
                self.assertEqual(received.await_count, 2)
                self.assertEqual((emitted[0]["mcp_method"], emitted[0]["tool_name"]), expected)
                self.assertEqual(emitted[0]["path"], "<other>")
                self.assertNotIn("PRIVATE", json.dumps(emitted))
                self.assertNotIn(sid.decode(), json.dumps(emitted))

    async def test_early_failures_and_disconnect_record_only_observed_status(self):
        for status in (None, 200, 401, 410, 499, 502):
            with self.subTest(status=status):
                records = []
                trace = TransportTrace(records.append, {"get_status"})
                receive = AsyncMock(return_value={"type": "http.disconnect"})
                rejected = "bearer" if status == 401 else None

                async def dispatch(scope, incoming, send, *, request_id):
                    if status is not None:
                        await send({"type": "http.response.start", "status": status, "headers": []})
                    if status in {None, 200}:
                        await incoming()
                    else:
                        await send({"type": "http.response.body"})

                headers = [(b"content-type", b"application/json"), (b"mcp-session-id", b"a" * 32)]
                await trace.request(dispatch, {"method": "POST", "path": "/mcp", "headers": headers},
                                    receive, AsyncMock(), pool="ordinary", authorized=rejected is None,
                                    rejection=rejected)
                self.assertEqual(len(records), 1)
                row = records[0]
                self.assertEqual(row["http_status"], status)
                self.assertEqual(row["complete"], status not in {None, 200})
                self.assertEqual(row["disconnected"], status in {None, 200})
                if status in {None, 200}:
                    self.assertEqual(row["reason"], "client_disconnect")
                else:
                    receive.assert_not_awaited()
                if status == 401:
                    self.assertIsNone(row["sid_in"])
                    self.assertIsNone(row["mcp_method"])
