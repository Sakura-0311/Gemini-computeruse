"""Exercise launcher pause and resume without injecting Windows input."""

import asyncio
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from gemini_computer_use.__main__ import watch_launcher_input
from gemini_computer_use.core import Controls, ExecutionError
from gemini_computer_use.state import LocalState


async def rejected(operation, detail: str) -> None:
    try:
        await operation
    except ExecutionError as error:
        assert detail in str(error)
    else:
        raise AssertionError("Paused or stopped control unexpectedly executed")


async def verify_pause() -> None:
    with TemporaryDirectory() as temporary:
        controls = Controls(LocalState(Path(temporary)))
        worker_entered, release_worker = Event(), Event()
        snapshot = SimpleNamespace(observation={"id": "before-pause"})
        controls.desktop.authorizations.grants["window"] = snapshot

        def in_flight():
            controls._set_control_target("Notepad.EXE")
            worker_entered.set()
            assert release_worker.wait(3)

        try:
            assert controls.activity() == "idle"
            pending = asyncio.create_task(controls.run("no_input", "L0", in_flight))
            assert await asyncio.to_thread(worker_entered.wait, 2)
            assert controls.activity() == "active"
            assert controls.wait_for_control_display(None) == ("active", "notepad.exe")
            assert controls.set_paused(True)
            assert controls.activity() == "pausing"
            assert controls.wait_for_control_display(None) == ("pausing", "notepad.exe")
            assert not controls.set_paused(False)
            unused = Mock()
            await rejected(controls.run("new_input", "L2", unused), "paused")
            unused.assert_not_called()
            release_worker.set()
            await rejected(pending, "may have taken effect")

            assert controls.activity() == "paused"
            assert controls.wait_for_control_display(None) == ("paused", "")
            assert controls.set_paused(False)
            assert controls.activity() == "idle"
            assert await controls.run("snapshot", "L0", lambda: snapshot.observation) is None

            controls.stop()
            assert controls.activity() == "emergency"
            assert not controls.set_paused(False)
            await rejected(controls.run("new_input", "L2", unused), "Emergency stop")
            unused.assert_not_called()
        finally:
            release_worker.set()
            controls.shutdown()


def verify_private_commands() -> None:
    server = SimpleNamespace(should_exit=False)
    controls = Mock()
    with patch("sys.stdin", StringIO("PAUSE\nUNRECOGNIZED\nRESUME\nSTOP\nPAUSE\n")):
        watch_launcher_input(server, controls)
    assert controls.set_paused.call_args_list == [call(True), call(False)]
    controls.stop.assert_called_once_with()
    assert server.should_exit

    launcher = runpy.run_path(str(Path(__file__).with_name("start-public.py")), run_name="control_pause_fixture")
    stop = Event()
    backend = SimpleNamespace(stdin=StringIO())
    with patch("sys.stdin", StringIO("PAUSE\nUNRECOGNIZED\nRESUME\nSTOP\nPAUSE\n")):
        launcher["watch_gui_input"](stop, lambda: backend)
    assert backend.stdin.getvalue() == "PAUSE\nRESUME\n"
    assert stop.is_set()

    activity = StringIO()
    backend.stdout = StringIO(
        "unstructured\nMCP_CONTROL\tactive\tnotepad.exe\nMCP_CONTROL\tpausing\tC:\\path\\notepad.exe\n"
        "MCP_CONTROL\tpaused\tchrome.exe\nMCP_CONTROL\tmalformed\n"
    )
    with redirect_stdout(activity):
        launcher["observe_backend_activity"](backend)
    assert activity.getvalue() == (
        "MCP_GUI\tcontrol-activity\tactive\nMCP_GUI\tcontrol-target\tnotepad.exe\n"
        "MCP_GUI\tcontrol-activity\tpausing\nMCP_GUI\tcontrol-target\t\n"
        "MCP_GUI\tcontrol-activity\tpaused\nMCP_GUI\tcontrol-target\t\n"
    )


if __name__ == "__main__":
    asyncio.run(verify_pause())
    verify_private_commands()
    print("Local pause, in-flight drain, screenshot invalidation and hard stop passed.")
