"""Verify Google connector diagnostics and screenshots on a private loopback server."""

import asyncio
from base64 import b64decode
from http.client import HTTPConnection
from io import BytesIO
import json
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import threading
import time
from unittest.mock import patch

import uvicorn
from PIL import Image

from desktop_smoke import Client, FixtureObserver, fixture_approvals, use_fixture_observer
from gemini_computer_use.server import BearerGate, Controls, create_app
from gemini_computer_use.state import LocalState


REQUEST_ID = "x-gemini-mcp-request-id"
MARKER = "connector-smoke-private-data"
OCR_TEXT = "synthetic from returned image"


class ConnectorObserver(FixtureObserver):
    def ocr_image(self, data, meta, *, region=None, cancelled=None):
        assert data == self.png and meta["rect"] == [0, 0, 64, 64]
        result = {"words": [{"text": OCR_TEXT, "rect": [2, 3, 18, 12]}], "coordinate_space": "screen_physical_pixels"}
        if region is not None:
            assert region == [0, 0, 20, 20]
            result["image_region"] = region
        return result


def latest(state):
    with state.audit_lock:
        return json.loads(state.connector_status_path.read_text(encoding="utf-8"))


def completed(state, request_id):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        value = latest(state)
        if value.get("request_id") == request_id and value["stage"] != "ingress":
            return value
        time.sleep(0.01)
    raise AssertionError("Connector status was not published on completion")


def trace_rows(state):
    """Read the current schema, allowing old rows to age out of an upgraded trace file."""
    with state.audit_lock:
        return [
            row for line in state.transport_trace_path.read_text(encoding="utf-8").splitlines()
            if (row := json.loads(line)).get("schema_version") == 2
        ]


def rejected_post(port, path, headers):
    connection = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("POST", path, MARKER.encode("ascii"), headers)
        response = connection.getresponse()
        response.read()
        return response.status, response.getheader(REQUEST_ID)
    finally:
        connection.close()


async def verify_completion_timing():
    """Report the terminal body even while the ASGI application's task is still active."""
    old_started, old_finish, teardown = asyncio.Event(), asyncio.Event(), asyncio.Event()
    sent_body = {name: asyncio.Event() for name in ("old", "new")}

    async def downstream(scope, receive, send):
        name = scope["fixture"]
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": b"{", "more_body": True})
        if name == "old":
            old_started.set()
            await old_finish.wait()
        await send({"type": "http.response.body", "body": b"}"})
        sent_body[name].set()
        await teardown.wait()

    async def receive():
        raise AssertionError("The synthetic downstream never reads input")

    async def send(_):
        pass

    with TemporaryDirectory() as folder:
        state = LocalState(Path(folder))
        gate = BearerGate(
            downstream, downstream, MARKER, ["localhost:1"], [], lambda _: None,
            trace=state.trace_transport, connector_status=state.update_connector_status,
        )

        def submit(name):
            return asyncio.create_task(gate({
                "type": "http", "method": "POST", "path": "/mcp", "fixture": name,
                "headers": [
                    (b"host", b"localhost:1"), (b"user-agent", b"Google"),
                    (b"authorization", b"Bearer " + MARKER.encode("ascii")),
                ],
            }, receive, send))

        tasks = [submit("old")]
        try:
            await asyncio.wait_for(old_started.wait(), 2)
            first = latest(state)
            assert first["stage"] == "ingress"
            tasks.append(submit("new"))
            await asyncio.wait_for(sent_body["new"].wait(), 2)
            recent = latest(state)
            assert recent["request_id"] != first["request_id"]
            assert recent["stage"] == "mcp_response" and recent["complete"]
            assert recent["http_status"] == 200 and recent["response_bytes"] == 2 and not tasks[1].done()

            old_finish.set()
            await asyncio.wait_for(sent_body["old"].wait(), 2)
            assert latest(state) == recent
        finally:
            old_finish.set()
            teardown.set()
            await asyncio.wait_for(asyncio.gather(*tasks), 2)
        rows = trace_rows(state)
        for request_id in (first["request_id"], recent["request_id"]):
            assert [row["event"] for row in rows if row.get("request_id") == request_id] == ["http"]


def verify(state, port, controls, observer, sent):
    token = state.token()
    assert latest(state)["stage"] == "waiting"
    google = {"User-Agent": "Google", "Authorization": "Bearer " + token}
    assert rejected_post(port, "/mcp", {**google, "Authorization": "Bearer " + MARKER}) == (401, None)
    assert latest(state)["stage"] == "waiting"
    for path, headers, expected_status, reason in (
        ("/" + MARKER, google, 404, "path"),
        ("/mcp", {**google, "Host": MARKER}, 421, "host"),
        ("/mcp", {**google, "Origin": "https://" + MARKER}, 403, "origin"),
    ):
        status, request_id = rejected_post(port, path, headers)
        assert status == expected_status and request_id
        outcome = completed(state, request_id)
        assert outcome["schema_version"] == 1
        assert outcome["stage"] == "rejected" and outcome["reason"] == reason
        assert outcome["http_status"] == expected_status

    original = Client(port, token, user_agent="Google")
    selection = original.tool("select_foreground")
    lease, task = selection["lease"], selection["desktop_session"]
    assert original.request("DELETE")[0] in {200, 204}

    arguments = {"name": "observe_window", "arguments": {"lease": lease, "include_ocr": True, "image_format": "webp"}}
    status, response_headers, _ = original.request("POST", "tools/call", arguments)
    assert status == 404
    stale = completed(state, response_headers[REQUEST_ID])
    assert stale["stage"] == "rejected" and stale["reason"] == "mcp_session_unavailable"
    assert stale["session_header_present"] is True
    assert "tool_outcome" not in stale

    reconnected = Client(port, token, user_agent="Google")
    status, response_headers, body = reconnected.request("POST", "tools/call", arguments)
    assert status == 200
    request_id = response_headers[REQUEST_ID]
    delivered = completed(state, request_id)
    assert delivered["stage"] == "mcp_response" and delivered["http_status"] == 200
    assert delivered["complete"] and delivered["response_bytes"] == len(body)
    assert delivered["tool_name"] == "observe_window" and delivered["tool_outcome"] == "success"
    payload = next((line[6:] for line in body.splitlines() if line.startswith(b"data: ")), body)
    result = json.loads(payload)["result"]
    assert not result.get("isError") and "structuredContent" not in result
    metadata, picture = result["content"]
    assert metadata["type"] == "text" and picture["type"] == "image"
    assert picture["mimeType"] == "image/webp"
    assert b64decode(picture["data"], validate=True)[8:12] == b"WEBP"
    observation = json.loads(metadata["text"])
    assert observation["rect"] == [0, 0, 64, 64]
    assert observation["accessibility"]["document_text"] == "synthetic"
    assert observation["ocr"]["status"] == "ok" and observation["ocr"]["words"][0]["text"] == OCR_TEXT
    area = [0, 0, 20, 20]
    regional = reconnected.tool("observe_screen", lease=lease, ocr_region=area,
                               include_ocr=True, image_format="png")["content"]
    assert json.loads(regional[0]["text"])["ocr"]["image_region"] == area
    assert regional[1]["mimeType"] == "image/png"
    assert b64decode(regional[1]["data"], validate=True) == observer.png
    reconnected.tool("observe_screen", denied=True, lease=lease, ocr_region=area, include_ocr=False)
    reconnected.tool("observe_screen", denied=True, lease=lease, ocr_region=area)
    reconnected.tool("observe_window", denied=True, lease=lease, ocr_region=area, include_screenshot=False)
    with patch.object(observer, "ocr_image", side_effect=AssertionError("Default observation started OCR")):
        plain = reconnected.tool("observe_screen", lease=lease)["content"]
        combined_default = reconnected.tool("observe_window", lease=lease)["content"]
    for content in (plain, combined_default):
        default_meta = json.loads(content[0]["text"])
        assert "ocr" not in default_meta
        assert content[1]["mimeType"] == f"image/{default_meta['image_format']}"
    observation = json.loads(combined_default[0]["text"])
    assert reconnected.tool("click", lease=lease, observation=observation["observation"], x=5, y=5)["delivered"]
    assert sent.call_count == 1

    large_png = BytesIO()
    with Image.new("RGB", (1536, 768), "#8ba682") as image:
        image.save(large_png, "PNG")
    source_meta = {"rect": [0, 0, 1536, 768], "width": 1536, "height": 768,
                   "pixel_to_screen_scale": [1.0, 1.0]}
    with patch.object(observer, "screenshot", return_value=(large_png.getvalue(), source_meta)):
        jpeg = reconnected.tool("observe_screen", lease=lease, include_ocr=False,
                                image_format="jpeg", quality=70, max_edge=512)["content"]
        assert jpeg[1]["mimeType"] == "image/jpeg"
        with Image.open(BytesIO(b64decode(jpeg[1]["data"], validate=True))) as image:
            assert image.format == "JPEG" and image.size == (512, 256)
        geometry = json.loads(jpeg[0]["text"])
        assert (geometry["width"], geometry["height"]) == (512, 256)
        assert geometry["capture_size"] == [1536, 768] and geometry["pixel_to_screen_scale"] == [3.0, 3.0]
        assert source_meta["width"] == 1536 and source_meta["pixel_to_screen_scale"] == [1.0, 1.0]
        assert reconnected.tool("click", lease=lease, observation=geometry["observation"], x=5, y=5)["delivered"]
        assert sent.call_count == 2

    annotation_meta = {"rect": [0, 0, 64, 64], "width": 64, "height": 64, "pixel_to_screen_scale": [1.0, 1.0]}
    with patch.object(observer, "screenshot", return_value=(observer.png, annotation_meta)):
        with patch.object(observer, "ocr_image", side_effect=AssertionError("UIA marks should not need OCR")):
            marked = reconnected.tool("observe_window", lease=lease, annotate=True,
                                      include_text=False, image_format="png")["content"]
        marked_meta = json.loads(marked[0]["text"])
        assert "accessibility" not in marked_meta and "ocr" not in marked_meta
        assert marked_meta["marks"]["source"] == "uia"
        item = marked_meta["marks"]["items"][0]
        assert item["id"] == 1 and item["runtime_id"] == observer.edit["runtime_id"]
        assert item["screen_point"] == [32, 32]
        assert b64decode(marked[1]["data"]) != observer.png
        # The annotated pixels never replace the image used by guarded pointer actions.
        assert reconnected.tool("click", lease=lease, observation=marked_meta["observation"], x=5, y=5)["delivered"]
        assert sent.call_count == 3
        with patch.object(observer, "inspect_state", return_value={"elements": []}):
            fallback = reconnected.tool("observe_window", lease=lease, annotate=True)["content"]
            assert json.loads(fallback[0]["text"])["marks"]["source"] == "ocr"
            with patch.object(observer, "ocr_image", return_value={"words": []}):
                grid = reconnected.tool("observe_window", lease=lease, annotate=True)["content"]
                grid_meta = json.loads(grid[0]["text"])["marks"]
                assert grid_meta["source"] == "grid" and len(grid_meta["items"]) == 9
    reconnected.tool("observe_window", denied=True, lease=lease, annotate=True, include_screenshot=False)

    with patch.object(observer, "inspect_state", wraps=observer.inspect_state) as inspect:
        reconnected.tool("observe_window", lease=lease, include_screenshot=False,
                         max_depth=0, include_offscreen=True)
        assert inspect.call_args.kwargs["max_depth"] == 0
        assert inspect.call_args.kwargs["include_offscreen"] is True
        reconnected.tool("inspect_window_state", lease=lease, max_depth=18)
        assert inspect.call_args.kwargs["max_depth"] == 18
        assert inspect.call_args.kwargs["include_offscreen"] is False
        reconnected.tool("inspect_window_state", denied=True, lease=lease, max_depth=19)
        compact = reconnected.tool("observe_compact", lease=lease)["content"]
        assert inspect.call_args.kwargs["max_depth"] == 6 and inspect.call_args.kwargs["max_nodes"] == 48
        assert json.loads(compact[0]["text"])["accessibility"]["document_text"] == "synthetic"
        assert compact[1]["mimeType"] in {"image/png", "image/webp"}

    initial = sent.call_count
    observer.edit["enabled"] = True
    with patch.object(observer, "focus_element", create=True, return_value=True) as focus:
        filled = reconnected.tool("fill_field", lease=lease, name="Editor", text="test",
                                  submit=True, return_delta=True)
        assert filled["delivered"] and filled["submitted"] and focus.call_count == 1
        assert not filled["delta"]["frame_changed"] and filled["delta"]["verification"]
        assert sent.call_count == initial + 2
        with patch.object(observer, "focused_element", return_value={**observer.edit, "password": True}):
            reconnected.tool("fill_field", denied=True, lease=lease, name="Editor", text="blocked")
            assert sent.call_count == initial + 2
    already = reconnected.tool("interact_and_wait", lease=lease, action="press_keys", key="enter", wait_name="Editor")
    assert already["matched"] and not already["executed"] and sent.call_count == initial + 2
    timed_out = reconnected.tool("interact_and_wait", lease=lease, action="press_keys", key="enter",
                                 wait_name="Absent", seconds=1)
    assert timed_out["executed"] and not timed_out["matched"] and sent.call_count == initial + 3

    for name, arguments, expected_name, expected_outcome in (
        ("observe_window", {"lease": "invalid-" + MARKER}, "observe_window", "denied"),
        ("observe_window", {"lease": "x"}, None, "not_executed"),
        (MARKER, {}, None, "not_executed"),
    ):
        status, headers, _ = reconnected.request("POST", "tools/call", {"name": name, "arguments": arguments})
        assert status == 200
        rejected = completed(state, headers[REQUEST_ID])
        assert rejected["stage"] == "mcp_response" and rejected["mcp_method"] == "tools/call"
        assert rejected["tool_name"] == expected_name and rejected["tool_outcome"] == expected_outcome

    def interrupt_capture(_hwnd):
        controls.cancelled.request.event.set()
        return observer.png, {"rect": [0, 0, 64, 64]}

    with patch.object(observer, "screenshot", side_effect=interrupt_capture):
        status, headers, _ = reconnected.request(
            "POST", "tools/call", {"name": "observe_window", "arguments": {"lease": lease}},
        )
    assert status == 200
    interruption = completed(state, headers[REQUEST_ID])
    assert interruption["tool_name"] == "observe_window" and interruption["tool_outcome"] == "unknown"
    assert reconnected.tool("end_desktop_session", desktop_session=task)["revoked_windows"] == 1

    with state.audit_lock:
        recorded = state.transport_trace_path.read_text(encoding="utf-8")
        connector_status = state.connector_status_path.read_text(encoding="utf-8")
    for secret in (MARKER, OCR_TEXT, token, original.headers["Mcp-Session-Id"], lease, task, picture["data"], observer.editor["title"]):
        assert secret not in recorded and secret not in connector_status
    events = trace_rows(state)
    assert [row["event"] for row in events if row.get("request_id") == request_id] == ["http"]
    assert any(row["reason"] == "bearer" and row["http_status"] == 401 and not row["bearer_valid"]
               for row in events)


def verify_status_without_trace(state, port, app):
    app.trace = None
    client = Client(port, state.token(), user_agent="Google")
    status, headers, _ = client.request("POST", "tools/list", {})
    assert status == 200 and "tool_outcome" not in completed(state, headers[REQUEST_ID])
    status, headers, _ = client.request("POST", "tools/call", {"name": "get_status", "arguments": {}})
    assert status == 200
    received = completed(state, headers[REQUEST_ID])
    assert received["stage"] == "mcp_response" and received["tool_outcome"] == "success"
    assert received["tool_name"] == "get_status"
    assert all(row.get("request_id") != headers[REQUEST_ID] for row in trace_rows(state))


def verify_clipboard_and_stop(state, port):
    ordinary = Client(port, state.token())
    google = Client(port, state.token(), user_agent="Google")
    discovered = {tool["name"] for tool in google.result("tools/list", {})["tools"]}
    assert {"read_clipboard", "write_clipboard"} <= discovered
    owner = google.tool("select_foreground")
    ordinary.tool("run_powershell", denied=True, operation="version", desktop_session=owner["desktop_session"])
    assert google.tool("run_powershell", operation="version", desktop_session=owner["desktop_session"])["value"]
    with patch("gemini_computer_use.clipboard._sequence", return_value=123), \
            patch("gemini_computer_use.clipboard._read", return_value="synthetic note\npassword=fixture") as read, \
            patch("gemini_computer_use.clipboard._write") as write:
        ordinary.tool("read_clipboard", denied=True, lease=owner["lease"])
        read.assert_not_called()
        reply = google.tool("read_clipboard", lease=owner["lease"])
        assert reply == {"text": "synthetic note\n[redacted]", "redacted": True}
        assert google.tool("write_clipboard", lease=owner["lease"], text="synthetic note")["written"]
        write.assert_called_once()
        assert ordinary.tool("emergency_stop")["stopped"]
        assert google.tool("get_status")["stopped"]
        google.tool("read_clipboard", denied=True, lease=owner["lease"])
        ordinary.tool("list_windows", denied=True)
        read.assert_called_once()


def main():
    asyncio.run(verify_completion_timing())
    with TemporaryDirectory() as folder, socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        assert port != 8001
        state = LocalState(Path(folder))
        state.initialize()
        state.config["tool_profile"] = "gemini_v1_full"
        state.config["trace_mcp_transport"] = True
        state.config["enable_clipboard_tools"] = True
        state.config["enable_powershell_diagnostics"] = True
        controls = Controls(state)
        observer = use_fixture_observer(controls, ConnectorObserver())
        app = create_app(state, controls, port=port)
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline
                time.sleep(0.02)
            with fixture_approvals(), \
                    patch("gemini_computer_use.desktop.send_input") as sent, \
                    patch("gemini_computer_use.desktop.user32.SetPhysicalCursorPos", return_value=True):
                verify(state, port, controls, observer, sent)
                verify_status_without_trace(state, port, app)
                verify_clipboard_and_stop(state, port)
        finally:
            server.should_exit = True
            thread.join(10)
            controls.shutdown()
            assert not thread.is_alive()
    with socket.socket() as probe:
        probe.settimeout(1)
        assert probe.connect_ex(("127.0.0.1", port)) != 0
    print(f"Connector diagnostics, scoped clipboard and emergency stop verified. Private port {port} closed.")


if __name__ == "__main__":
    main()
