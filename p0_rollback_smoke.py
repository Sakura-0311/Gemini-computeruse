"""Stage a P0 candidate and restore legacy compatibility on the same private listener."""

import asyncio
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from importlib import import_module
from importlib.util import module_from_spec, spec_from_file_location
from io import BytesIO
import json
from pathlib import Path
import socket
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import threading
from time import monotonic, sleep

import uvicorn

from desktop_smoke import Client, fixture_approvals, use_fixture_observer
from gemini_computer_use import VERSION
from gemini_computer_use.server import Controls, create_app
from gemini_computer_use.state import LocalState


def baseline_runtime(destination, revision="a739843"):
    here = Path(__file__).resolve().parent
    archive = subprocess.run(
        ["git", "archive", revision, "src/gemini_computer_use"], cwd=here, capture_output=True, check=True, timeout=12,
    )
    with tarfile.open(fileobj=BytesIO(archive.stdout)) as source:
        source.extractall(destination, filter="data")
    package = destination / "src" / "gemini_computer_use"
    spec = spec_from_file_location("p0_frozen_baseline", package / "__init__.py", submodule_search_locations=[str(package)])
    baseline = module_from_spec(spec)
    sys.modules[spec.name] = baseline
    spec.loader.exec_module(baseline)
    server = import_module("p0_frozen_baseline.server")
    state = import_module("p0_frozen_baseline.state")
    return state.LocalState, server.Controls, server.create_app


@contextmanager
def stage(folder, listener, runtime=(LocalState, Controls, create_app)):
    state_cls, controls_cls, factory = runtime
    state = state_cls(folder)
    state.initialize()
    controls = controls_cls(state)
    use_fixture_observer(controls)
    port = listener.getsockname()[1]
    with listener.dup() as candidate_socket:
        app = factory(state, controls, port=port)
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))

        def serve():
            # IOCP cannot subsequently associate a duplicated socket with a new port.
            with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
                runner.run(server.serve(sockets=[candidate_socket]))

        worker = threading.Thread(target=serve, daemon=True)
        worker.start()
        try:
            deadline = monotonic() + 8
            while not server.started:
                assert worker.is_alive() and monotonic() < deadline
                sleep(0.03)
            yield state, port
        finally:
            server.should_exit = True
            worker.join(8)
            controls.shutdown()
            assert not worker.is_alive()


def status_http(port, key):
    with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
        conn.request("POST", "/mcp", headers={"Authorization": "Bearer " + key})
        response = conn.getresponse()
        response.read()
        return response.status

if __name__ == "__main__":
    with TemporaryDirectory() as temporary, socket.socket() as listener:
        folder = Path(temporary) / "data"
        folder.mkdir()
        old_code = baseline_runtime(Path(temporary) / "baseline")
        config = folder / "config.toml"
        authorization = folder / "desktop-authorization.json"
        credentials = [folder / f"credential-{client}.dpapi" for client in ("spark-web", "gemini-windows")]
        baseline = b"enable_powershell_diagnostics = false\n"
        config.write_bytes(baseline)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        with stage(folder, listener, old_code) as (state, port):
            old_bearer = state.token()
            previous = Client(port, old_bearer)
            names_before = {item["name"] for item in previous.result("tools/list", {})["tools"]}
            previous_status = previous.tool("get_status")
            assert len(names_before) == 47 and not previous_status["stopped"] and previous_status["version"] == "0.6.2"

        previous_files = {path: path.read_bytes() if path.exists() else None
                          for path in [config, authorization, *credentials]}
        try:
            config.write_text("require_distinct_client_credentials = true\nenable_powershell_diagnostics = true\n"
                              "enable_clipboard_tools = true\n", encoding="utf-8")
            authorization.write_text(json.dumps({
                "mode": "session", "minutes": 5, "revision": "fixture", "bundled_actions": ["powershell_diagnostics"],
            }), encoding="utf-8")
            with stage(folder, listener) as (state, port):
                assert status_http(port, old_bearer) == 401
                named = Client(port, state.provision_client_token("spark-web"), user_agent="Google")
                assert named.tool("get_status")["version"] == VERSION
                state.provision_client_token("gemini-windows")
                assert {item["name"] for item in named.result("tools/list", {})["tools"]} == names_before | {
                    "read_clipboard", "write_clipboard", "fill_field", "interact_and_wait", "observe_compact",
                }
                with fixture_approvals() as approve:
                    task = named.tool("select_foreground")["desktop_session"]
                    assert approve.call_count == 1
                    durations = []
                    for _ in range(8):
                        started = monotonic()
                        status = named.tool("run_powershell", operation="service_status", service="EventLog", desktop_session=task)
                        durations.append(monotonic() - started)
                        assert status["value"] == "Running" and status["engine"] == "win32"
                    assert approve.call_count == 1
                    assert max(durations) < 0.3
                    print(f"L1 EventLog lookup across MCP: slowest {max(durations):.3f}s.")
                assert all(path.exists() for path in credentials)
        finally:
            for path, contents in previous_files.items():
                if contents is None:
                    path.unlink(missing_ok=True)
                else:
                    restored = path.with_suffix(".restore")
                    restored.write_bytes(contents)
                    restored.replace(path)
        assert all((path.read_bytes() if path.exists() else None) == contents
                   for path, contents in previous_files.items())
        with stage(folder, listener, old_code) as (state, port):
            restored_client = Client(port, old_bearer)
            assert {item["name"] for item in restored_client.result("tools/list", {})["tools"]} == names_before
            restored_client.tool("run_powershell", denied=True, operation="version")
            status = restored_client.tool("get_status")
            assert not status["stopped"] and status["version"] == "0.6.2"
    print("Staged candidate and archived 0.6.2 code/configuration rollback passed on the same private listener.")
