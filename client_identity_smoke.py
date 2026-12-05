"""Exercise independent client credentials against a private staged MCP server."""

from http.client import HTTPConnection
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import threading
import time
import uvicorn

from desktop_smoke import Client, fixture_approvals, use_fixture_observer
from gemini_computer_use.server import Controls, create_app
from gemini_computer_use.state import LocalState


def google_client(port, key, *, modern=False):
    return Client(port, key, modern=modern, user_agent="Google", timeout=20)


def finish_browser_cycle(client, lease, controls):
    url = "https://example.com/gemini-mcp-fixture"
    html = '<button onclick="this.textContent=\'Done\'">Run fixture</button>'
    controls.worker.submit(
        lambda: controls.browser._page.route(url, lambda route: route.fulfill(status=200, content_type="text/html", body=html)),
    ).result(timeout=5)
    client.tool("browser_isolated_navigate", lease=lease, url=url)
    client.tool("browser_isolated_click", lease=lease, role="button", name="Run fixture")
    assert 'button "Done"' in client.tool("browser_isolated_snapshot", lease=lease)["accessibility_tree"]
    client.tool("browser_isolated_navigate", denied=True, lease=lease, url="https://127.0.0.1/")
    saved = client.tool("browser_isolated_download", lease=lease, url="https://example.com/")
    assert (controls.state.folder.parent / "downloads" / saved["filename"]).stat().st_size == saved["bytes"] > 0
    assert not client.tool("get_status")["browser_configured"]
    client.tool("browser_isolated_close", lease=lease)
    assert client.tool("get_status")["browser_configured"]


def verify(state, port, controls):
    web_key = state.provision_client_token("spark-web")
    native_key = state.provision_client_token("gemini-windows")
    assert web_key != native_key
    web = google_client(port, web_key)
    native = google_client(port, native_key)
    read = {"name": "get_status", "arguments": {}}

    connection = HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        connection.request("GET", "/mcp", headers={"Authorization": "Bearer " + state.token()})
        response = connection.getresponse()
        assert response.status == 401
        response.read()
    finally:
        connection.close()

    selection = web.tool("select_foreground")
    native_selection = native.tool("select_foreground")
    stateless_native = google_client(port, native_key, modern=True)
    stateless_native.tool("get_screen_state", denied=True, lease=selection["lease"])
    assert stateless_native.tool("get_screen_state", lease=native_selection["lease"])["window"]["process"] == "notepad.exe"
    native.tool("get_screen_state", denied=True, lease=selection["lease"])
    native.tool("end_desktop_session", denied=True, desktop_session=selection["desktop_session"])
    saved_session = native.headers["Mcp-Session-Id"]
    stolen_session = web.headers["Mcp-Session-Id"]
    native.headers["Mcp-Session-Id"] = stolen_session
    assert native.request("POST", "tools/call", read)[0] == 404
    assert native.request("DELETE")[0] == 404
    native.headers["Mcp-Session-Id"] = saved_session
    assert web.tool("get_status")["version"]
    events = native.tool("get_audit_log")["events"]
    assert events and all(event["client_id"] == "gemini-windows" for event in events)

    status = web.tool("get_status")
    assert status["browser_enabled"] and not status["browser_configured"]
    web.tool("browser_isolated_start", denied=True, desktop_session=selection["desktop_session"],
             profile="persistent_isolated")
    assert not (state.folder / "browser-profiles").exists()
    state.config["enable_persistent_browser_profiles"] = True
    browser = web.tool("browser_isolated_start", desktop_session=selection["desktop_session"],
                       profile="persistent_isolated")
    assert browser["profile"] == "persistent_isolated"
    saved_profiles = set((state.folder / "browser-profiles").iterdir())
    assert len(saved_profiles) == 1
    native.tool("browser_isolated_close", denied=True, lease=browser["lease"])
    # A reconnect with the same authenticated credential keeps explicit task capabilities.
    assert web.request("DELETE")[0] in {200, 204}
    assert web.request("POST", "tools/call", read)[0] == 404
    web = google_client(port, web_key)
    assert web.tool("get_screen_state", lease=selection["lease"])["window"]["process"] == "notepad.exe"
    assert web.tool("browser_isolated_snapshot", lease=browser["lease"])["url"] == "about:blank"

    state.client_token_path("spark-web").unlink()
    assert web.request("POST", "tools/call", read)[0] == 401
    assert native.tool("get_screen_state", lease=native_selection["lease"])["window"]["process"] == "notepad.exe"
    assert not controls.browser.running and controls.browser_grant is None
    assert selection["desktop_session"] not in controls.desktop.authorizations.task_grants
    assert native_selection["desktop_session"] in controls.desktop.authorizations.task_grants
    replacement = state.provision_client_token("spark-web")
    assert replacement != web_key
    web.headers["Authorization"] = "Bearer " + replacement
    assert web.request("POST", "tools/call", read)[0] == 404
    new_web = google_client(port, replacement)
    new_web.tool("get_screen_state", denied=True, lease=selection["lease"])
    new_web.tool("end_desktop_session", denied=True, desktop_session=selection["desktop_session"])
    native_browser = native.tool("browser_isolated_start", desktop_session=native_selection["desktop_session"],
                                 profile="persistent_isolated")
    native.tool("browser_isolated_close", lease=native_browser["lease"])
    own_task = new_web.tool("select_foreground")["desktop_session"]
    new_browser = new_web.tool("browser_isolated_start", desktop_session=own_task, profile="persistent_isolated")
    finish_browser_cycle(new_web, new_browser["lease"], controls)
    profiles = set((state.folder / "browser-profiles").iterdir())
    assert saved_profiles < profiles and len(profiles) == 3
    assert native.tool("get_status")["version"]


if __name__ == "__main__":
    with TemporaryDirectory() as folder, socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        parent = Path(folder)
        downloads = parent / "downloads"
        downloads.mkdir()
        state = LocalState(parent / "state")
        state.initialize()
        state.config.update(require_distinct_client_credentials=True, browser_allowed_hosts=["example.com"],
                            browser_channel="chrome", browser_headless=True, download_directory=str(downloads))
        controls = Controls(state)
        use_fixture_observer(controls)
        server = uvicorn.Server(uvicorn.Config(create_app(state, controls, port=port), log_level="error", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 8
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline
                time.sleep(0.02)
            with fixture_approvals():
                verify(state, port, controls)
        finally:
            server.should_exit = True
            thread.join(10)
            controls.shutdown()
    print("Independent credentials, session ownership, Chrome lease, reconnect and revocation passed.")
