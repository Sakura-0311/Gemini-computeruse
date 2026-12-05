"""Verify desktop recovery results through MCP without sending Windows input."""

import json
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from threading import Thread
import time
from unittest.mock import patch

import uvicorn

from desktop_smoke import Client, fixture_approvals, use_fixture_observer
from gemini_computer_use.input_devices import send_input
from gemini_computer_use.server import Controls, create_app
from gemini_computer_use.state import LocalState


def recovery(client, tool, code, outcome, next_step, **arguments):
    result = client.result("tools/call", {"name": tool, "arguments": arguments})
    assert result["isError"] and len(result["content"]) == 1, result
    block = result["content"][0]
    assert block["type"] == "text" and f"[{code}]" in block["text"], result
    line = next(line for line in block["text"].splitlines() if line.startswith("Recovery: "))
    assert json.loads(line.removeprefix("Recovery: ")) == {
        "code": code, "outcome": outcome, "next": next_step,
    }
    if outcome == "unknown":
        assert "Do not repeat" in block["text"]


def verify_client(client, observer, controls, sent):
    lease = client.tool("select_foreground")["lease"]
    sent_before = sent.call_count
    recovery(client, "click", "stale_observation", "not_executed", "observe_window",
             lease=lease, observation="stale-observation", x=10, y=10)
    with patch.object(observer, "focused_element", side_effect=[observer.edit, {**observer.edit, "runtime_id": [99]}]):
        recovery(client, "press_keys", "focus_changed", "not_executed", "observe_window", lease=lease, key="left")
    assert sent.call_count == sent_before

    observer.active = observer.other
    recovery(client, "observe_screen", "foreground_changed", "not_executed", "focus_window", lease=lease)
    with patch.object(observer, "focus_window", return_value=False):
        recovery(client, "focus_window", "foreground_activation_failed", "not_executed", "local_focus", lease=lease)
    observer.editor["minimized"] = True
    recovery(client, "observe_screen", "window_minimized", "not_executed", "focus_window", lease=lease)
    del observer.editor["minimized"]
    observer.active = observer.editor

    with (
        patch("gemini_computer_use.desktop.send_input", wraps=send_input),
        patch("gemini_computer_use.input_devices.user32.GetAsyncKeyState", return_value=0),
        patch("gemini_computer_use.input_devices._inject", side_effect=[1, 1]) as inject,
    ):
        recovery(client, "press_keys", "input_outcome_unknown", "unknown", "observe_window", lease=lease, key="left")
        assert [len(call.args[0]) for call in inject.call_args_list] == [2, 1]
        inject.side_effect = None
        inject.return_value = 0
        recovery(client, "press_keys", "input_not_delivered", "not_executed", "observe_window", lease=lease, key="left")
        assert [len(call.args[0]) for call in inject.call_args_list] == [2, 1, 2]

    before = client.tool("observe_screen", lease=lease, include_ocr=False)
    token = json.loads(before["content"][0]["text"])["observation"]
    sent.side_effect = lambda *_: controls.set_paused(True)
    try:
        recovery(client, "press_keys", "action_outcome_unknown", "unknown", "observe_window", lease=lease, key="left")
    finally:
        sent.side_effect = None
    assert sent.call_count == sent_before + 1
    recovery(client, "press_keys", "control_paused", "not_executed", "local_resume", lease=lease, key="left")
    assert sent.call_count == sent_before + 1
    assert controls.set_paused(False)
    recovery(client, "click", "stale_observation", "not_executed", "observe_window",
             lease=lease, observation=token, x=10, y=10)
    assert sent.call_count == sent_before + 1


def main():
    with TemporaryDirectory() as folder, socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        state = LocalState(Path(folder))
        state.initialize()
        controls = Controls(state)
        observer = use_fixture_observer(controls)
        app = create_app(state, controls, port=port)
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline
                time.sleep(0.02)
            with (
                fixture_approvals(),
                patch("gemini_computer_use.desktop.send_input") as sent,
            ):
                verify_client(Client(port, state.token()), observer, controls, sent)
                verify_client(Client(port, state.token(), user_agent="Google"), observer, controls, sent)
        finally:
            server.should_exit = True
            thread.join(10)
            controls.shutdown()
    print("Desktop recovery and no-replay rules passed over legacy and Google MCP.")


if __name__ == "__main__":
    main()
