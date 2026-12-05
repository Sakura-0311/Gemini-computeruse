"""Exercise desktop grants over both MCP transports using a private test fixture."""

from contextlib import contextmanager
from hashlib import sha256
from http.client import HTTPConnection
from io import BytesIO
import json
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import threading
import time
from unittest.mock import patch
import sys
from statistics import median

from PIL import Image
import uvicorn

from gemini_computer_use.server import Controls, create_app
from gemini_computer_use.desktop_auth import AUTHORIZATION_ACTIONS
from gemini_computer_use.risk import delete_key_targets_user_data, is_high_risk_delete_action, is_trash_target
from gemini_computer_use.state import LocalState
from gemini_computer_use.windows import WindowsObservationError


class FixtureObserver:
    def __init__(self):
        self.editor = {
            "hwnd": 101, "pid": 5, "process_started": 50, "thread_id": 17,
            "class_name": "Notepad", "process": "notepad.exe", "title": "First document",
            "rect": [0, 0, 64, 64], "dpi": 96,
        }
        self.other = {**self.editor, "hwnd": 102, "title": "Second document"}
        self.active = self.editor
        self.chrome_address_available = True
        self.point_path = []
        self.edit = {
            "runtime_id": [42], "pid": 5, "name": "Editor", "control_type": "Document",
            "rect": [0, 0, 64, 64], "editable": True, "multiline": True,
        }
        picture = BytesIO()
        Image.new("RGB", (64, 64), "#8ba682").save(picture, format="PNG")
        self.png = picture.getvalue()

    def is_interactive(self):
        return True

    def foreground_window(self):
        return self.active.copy()

    def list_windows(self):
        return [self.editor.copy(), self.other.copy()]

    def window_info(self, hwnd):
        return next((item for item in self.list_windows() if item["hwnd"] == hwnd), None)

    def application_identity(self, window, *, fingerprint=True):
        if self.window_info(window["hwnd"]) != window:
            return None
        name = window["process"].casefold()
        digest = sha256(name.encode()).hexdigest() if fingerprint else ""
        return str(Path(r"C:\GeminiFixtureApps") / name), digest

    def focus_window(self, hwnd, *, expected):
        assert self.window_info(hwnd) == expected
        self.active = self.editor if hwnd == self.editor["hwnd"] else self.other
        return True

    def window_at(self, x, y):
        return self.foreground_window()

    def elements_at_point(self, hwnd, x, y):
        return list(self.point_path)

    def focused_element(self, hwnd, **_):
        return self.edit.copy()

    def find_exact(self, hwnd, name, automation_id, *, top_level_only=False, control_type=None):
        candidate = self.edit.copy()
        matches = (name is None or name == candidate.get("name")) and (
            automation_id is None or automation_id == candidate.get("automation_id")
        )
        matches = matches and (control_type is None or control_type == candidate["control_type"])
        return {"elements": [candidate] if matches else [], "truncated": False}

    def point_matches(self, hwnd, x, y, runtime_id):
        return self.edit["runtime_id"] == runtime_id

    def chrome_address_bar_available(self, hwnd):
        return self.chrome_address_available

    def inspect_state(self, hwnd, **_):
        return {"elements": [self.edit.copy()], "focused_element": self.edit.copy(), "document_text": "synthetic"}

    def screenshot(self, hwnd):
        return self.png, {"rect": [0, 0, 64, 64], "scope": "window_client"}

    def screen_state(self):
        return {"virtual_rect": [0, 0, 128, 128]}


def use_fixture_observer(controls, observer=None):
    observer = observer or FixtureObserver()
    controls.observer = controls.desktop.observer = observer
    controls.desktop.private_worker_window = lambda _pid: False  # All fixture PIDs are synthetic.
    return observer


@contextmanager
def fixture_approvals(*, side_effect=None):
    """Route both popup types through the same deterministic private approval fixture."""
    with patch("gemini_computer_use.desktop.confirm", return_value=True, side_effect=side_effect) as approve:
        def application(action, target, details, risk, timeout_seconds=25, cancelled=None, *, allow_remember=True):
            return "once" if approve(action, target, details, risk, timeout_seconds, cancelled) else "deny"

        with patch("gemini_computer_use.desktop.confirm_application", side_effect=application):
            yield approve


class Client:
    def __init__(self, port, token, modern=False, *, user_agent=None, timeout=5):
        self.port = port
        self.modern = modern
        self.timeout = timeout
        self.headers = {
            "Authorization": "Bearer " + token, "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if user_agent is not None:
            self.headers["User-Agent"] = user_agent
        if modern:
            self.headers["MCP-Protocol-Version"] = "2026-07-28"
            return
        status, headers, _ = self.request("POST", "initialize", {
            "protocolVersion": "2025-11-25", "clientInfo": {"name": "desktop-fixture", "version": "1"}, "capabilities": {},
        })
        assert status == 200
        self.headers.update({"Mcp-Session-Id": headers["mcp-session-id"], "MCP-Protocol-Version": "2025-11-25"})
        assert self.request("POST", "notifications/initialized", notice=True)[0] == 202

    def request(self, verb, method=None, params=None, notice=False):
        headers = dict(self.headers)
        payload = None
        if method:
            params = dict(params or {})
            if self.modern:
                headers["Mcp-Method"] = method
                headers["Mcp-Name"] = params["name"]
                params["_meta"] = {
                    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    "io.modelcontextprotocol/clientCapabilities": {},
                }
            payload = {"jsonrpc": "2.0", "method": method, "params": params}
            if not notice:
                payload["id"] = 1
            payload = json.dumps(payload)
        connection = HTTPConnection("127.0.0.1", self.port, timeout=self.timeout)
        try:
            connection.request(verb, "/mcp", payload, headers)
            response = connection.getresponse()
            return response.status, {key.lower(): val for key, val in response.getheaders()}, response.read()
        finally:
            connection.close()

    def result(self, method, params):
        status, _, body = self.request("POST", method, params)
        assert status == 200, (method, status)
        event = next((line[6:] for line in body.splitlines() if line.startswith(b"data: ")), body)
        return json.loads(event)["result"]

    def tool(self, tool_name, denied=False, **arguments):
        result = self.result("tools/call", {"name": tool_name, "arguments": arguments})
        assert bool(result.get("isError", False)) is denied, (tool_name, result)
        if not denied and self.headers.get("User-Agent") == "Google":
            blocks = result.get("content", [])
            if len(blocks) == 1 and blocks[0]["type"] == "text":
                return json.loads(blocks[0]["text"])
        return result.get("structuredContent", result)


def verify_background(first, second, fixture, grant, initial, approved):
    lease = grant["lease"]
    first.tool("inspect_background_window", denied=True, lease=lease)
    ref = initial[1]["window"]
    with patch("gemini_computer_use.desktop.request_background") as background:
        def worker(operation, request, cancelled):
            cancelled()
            assert request["window"]["hwnd"] == fixture.other["hwnd"]
            if operation == "inspect":
                return {"elements": [fixture.edit.copy()]}
            if operation == "describe":
                return {"name": "Synthetic input", "runtime_id": request["runtime_id"], "kind": request["kind"]}
            assert request["expected"]["runtime_id"] == [42]
            if request["kind"] == "expand_collapse":
                assert request["args"] == {"state": "expanded"}
                return {"foreground_changed": False, "changed": True, "state": "expanded"}
            return {"foreground_changed": False}

        background.side_effect = worker
        option = first.tool("select_window", window=ref, desktop_session=grant["desktop_session"], background=True)
        assert option["background"] and not option["foreground"] and fixture.active is fixture.editor
        second.tool("inspect_background_window", denied=True, lease=option["lease"])
        assert first.tool("inspect_background_window", lease=option["lease"])["elements"]
        before = approved.call_count
        assert not first.tool("background_scroll", lease=option["lease"], runtime_id=[42], direction="down")["foreground_changed"]
        assert approved.call_count == before
        for tool, args in (("background_invoke", {}), ("background_toggle", {}), ("background_set_value", {"text": "test"})):
            assert not first.tool(tool, lease=option["lease"], runtime_id=[42], **args)["foreground_changed"]
        expanded = first.tool("background_expand_collapse", lease=option["lease"], runtime_id=[42], state="expanded")
        assert expanded == {"foreground_changed": False, "changed": True, "state": "expanded"}
        assert approved.call_count == before + 4 and fixture.active is fixture.editor
        assert first.tool("list_windows")["windows"][1]["background"] is True
        calls = background.call_count
        fixture.other["minimized"] = True
        first.tool("inspect_background_window", denied=True, lease=option["lease"])
        first.tool("background_invoke", denied=True, lease=option["lease"], runtime_id=[42])
        del fixture.other["minimized"]
        assert background.call_count == calls
        return option["lease"]


def verify_google_task(port, token, ordinary, modern, approved):
    discovery = Client(port, token, user_agent="Google")
    approval = Client(port, token, user_agent="Google")
    continuation = Client(port, token, user_agent="Google")
    tools = discovery.result("tools/list", {})["tools"]
    assert any(tool["name"] == "list_windows" for tool in tools)
    assert all("outputSchema" not in tool for tool in tools)
    result = discovery.result("tools/call", {"name": "list_windows", "arguments": {}})
    assert "structuredContent" not in result and not result.get("isError")
    candidates = json.loads(result["content"][0]["text"])["windows"]
    assert all("title" not in window for window in candidates)

    before = approved.call_count
    grant = approval.tool("select_window", window=candidates[0]["window"])
    assert grant["authorization"] == "session" and 0 < grant["expires_in"] <= 900
    assert approved.call_count == before + 1
    assert approval.request("DELETE")[0] in {200, 204}

    lease, task = grant["lease"], grant["desktop_session"]
    ordinary.tool("inspect_window_state", denied=True, lease=lease)
    modern.tool("inspect_window_state", denied=True, lease=lease)
    assert continuation.tool("inspect_window_state", lease=lease)["document_text"] == "synthetic"
    assert all("title" not in window for window in continuation.tool("list_windows")["windows"])
    current = continuation.tool("list_windows", desktop_session=task)["windows"]
    assert [window.get("title") for window in current] == [grant["title"], None]

    other = discovery.tool("select_window", window=candidates[1]["window"], focus=False)
    assert approved.call_count == before + 2
    assert other["desktop_session"] != task
    current = continuation.tool("list_windows", desktop_session=other["desktop_session"])["windows"]
    assert [window.get("title") for window in current] == [None, other["title"]]

    assert continuation.tool("end_desktop_session", desktop_session=task)["revoked_windows"] == 1
    discovery.tool("inspect_window_state", denied=True, lease=lease)
    continuation.tool("list_windows", denied=True, desktop_session=task)
    assert continuation.tool("end_desktop_session", desktop_session=other["desktop_session"])["revoked_windows"] == 1
    assert discovery.request("DELETE")[0] in {200, 204}
    assert continuation.request("DELETE")[0] in {200, 204}


def verify_chrome_navigation(client, fixture, approved, sent):
    with patch.dict(fixture.editor, process="chrome.exe", class_name="Chrome_WidgetWin_1"), \
            patch.object(fixture, "focused_chrome_address", create=True) as address:
        fixture.active = fixture.editor
        grant = client.tool("select_foreground")
        lease = grant["lease"]
        omnibox = {**fixture.edit, "name": "Address and search bar", "control_type": "Edit", "automation_id": "view_1012"}
        before = approved.call_count
        sent_before = sent.call_count
        fixture.chrome_address_available = False
        profile_message = client.tool("navigate_browser", denied=True, lease=lease, url="https://www.youtube.com/")
        assert "choose a profile or Guest locally" in json.dumps(profile_message)
        assert approved.call_count == before and sent.call_count == sent_before
        fixture.chrome_address_available = True
        client.tool("navigate_browser", denied=True, lease=lease, url="https://127.0.0.1/")
        assert approved.call_count == before and sent.call_count == sent_before
        address.side_effect = [(omnibox, ""), (omnibox, "https://www.youtube.com/")]
        assert client.tool("navigate_browser", lease=lease, url="https://www.youtube.com")["delivered"]
        assert approved.call_count == before and sent.call_count == sent_before + 3

        link = "https://www.youtube.com/watch?v=test"
        address.side_effect = [(omnibox, ""), (omnibox, link)]
        assert client.tool("navigate_browser", lease=lease, url=link)["delivered"]
        assert approved.call_count == before + 1

        for url in ("http://www.youtube.com", "https://id@www.youtube.com", "https://0x7f.0x1",
                    "https://www.youtube.com/\n", "https://box.local", "https://box.home.arpa"):
            client.tool("navigate_browser", denied=True, lease=lease, url=url)
        assert approved.call_count == before + 1
        address.side_effect = [(omnibox, ""), ({**omnibox, "runtime_id": [99]}, link)]
        sent_before = sent.call_count
        client.tool("navigate_browser", denied=True, lease=lease, url="https://www.youtube.com/")
        assert sent.call_count == sent_before + 2
        client.tool("press_keys", lease=lease, key="enter")
        assert approved.call_count == before + 2
        assert client.tool("end_desktop_session", desktop_session=grant["desktop_session"])["revoked_windows"] == 1
        client.tool("navigate_browser", denied=True, lease=lease, url="https://www.youtube.com/")


def verify_custom_scope(client, controls, fixture, approved, sent):
    fixture.active = fixture.editor
    path = controls.desktop.authorizations.policy_path
    current = {"mode": "session", "minutes": 5, "revision": "scope-test"}
    path.write_text(json.dumps({**current, "bundled_actions": ["click", "other_keys", "background_invoke"]}), encoding="utf-8")
    grant = client.tool("select_foreground")
    lease = grant["lease"]
    assert grant["bundled_actions"] == ["click", "other_keys"]
    assert "点击" in approved.call_args.args[2] and "回车" in approved.call_args.args[2]
    before = approved.call_count
    capture = client.tool("observe_window", lease=lease)["content"]
    observation = json.loads(next(item["text"] for item in capture if item["type"] == "text"))["observation"]
    assert client.tool("click", lease=lease, observation=observation, x=10, y=10)["delivered"]
    assert client.tool("press_keys", lease=lease, key="enter")["delivered"]
    assert approved.call_count == before
    assert client.tool("scroll", lease=lease, steps=1)["delivered"]
    assert approved.call_count == before + 1
    client.tool("background_invoke", denied=True, lease=lease, runtime_id=[42])

    path.write_text(json.dumps({**current, "bundled_actions": []}), encoding="utf-8")
    sent_before = sent.call_count
    client.tool("press_keys", denied=True, lease=lease, key="enter")
    assert sent.call_count == sent_before
    replacement = client.tool("select_foreground")
    assert replacement["bundled_actions"] == []
    before = approved.call_count
    client.tool("press_keys", lease=replacement["lease"], key="enter")
    assert approved.call_count == before + 1
    assert client.tool("end_desktop_session", desktop_session=replacement["desktop_session"])["revoked_windows"] == 1


def verify_mcp_task_scope(client, state, controls, approved, sent):
    path = controls.desktop.authorizations.policy_path
    base = {
        "mode": "session", "minutes": 120, "revision": "mcp-scope-test", "permission_mode": "custom",
        "bundled_actions": ["workspace_read", "app_launch", "browser_navigation", "browser_scroll", "browser_close"],
    }
    path.write_text(json.dumps(base), encoding="utf-8")
    workspace = controls.state.folder / "workspace"
    workspace.mkdir(exist_ok=True)
    (workspace / "source.txt").write_text("fixture text", encoding="utf-8")

    before = approved.call_count
    read = client.tool("read_workspace_file", name="source.txt")
    task = read["desktop_session"]
    assert read["text"] == "fixture text" and task
    assert approved.call_count == before + 1
    assert client.tool("read_workspace_file", name="source.txt", desktop_session=task)["text"] == "fixture text"
    assert approved.call_count == before + 1
    other = Client(client.port, state.token())
    other.tool("read_workspace_file", denied=True, name="source.txt", desktop_session=task)
    assert other.request("DELETE")[0] in {200, 204}

    created = client.tool("create_workspace_file", name="new.txt", text="created", desktop_session=task)
    assert created["created"] == "new.txt" and approved.call_count == before + 2
    client.tool("create_workspace_file", name="newer.txt", text="created", desktop_session=task)
    assert approved.call_count == before + 3

    def revoke_during_confirmation(*_args):
        path.write_text(json.dumps({**base, "revision": "revoked-at-confirmation"}), encoding="utf-8")
        return True

    approved.side_effect = revoke_during_confirmation
    try:
        client.tool("create_workspace_file", denied=True, name="blocked.txt", text="should not be saved", desktop_session=task)
        assert not (workspace / "blocked.txt").exists()
    finally:
        approved.side_effect = None

    full = {**base, "permission_mode": "full", "bundled_actions": []}
    path.write_text(json.dumps(full), encoding="utf-8")
    client.tool("read_workspace_file", denied=True, name="source.txt", desktop_session=task)
    before = approved.call_count
    full_read = client.tool("read_workspace_file", name="source.txt")
    full_task = full_read["desktop_session"]
    assert approved.call_count == before + 1
    assert controls.desktop.authorizations.valid_session(
        full_task, client.headers["Mcp-Session-Id"],
    ).bundled_actions == frozenset(AUTHORIZATION_ACTIONS)
    client.tool("create_workspace_file", name="full.txt", text="created", desktop_session=full_task)
    assert approved.call_count == before + 1
    full_windows = client.tool("list_windows", desktop_session=full_task)["windows"]
    assert all("title" not in window and not window.get("authorized") for window in full_windows)
    selected = client.tool(
        "select_window", window=full_windows[1]["window"], desktop_session=full_task, focus=True,
    )
    assert selected["desktop_session"] == full_task and approved.call_count == before + 2
    trusted_windows = client.tool("list_windows", desktop_session=full_task)["windows"]
    assert all("title" in window for window in trusted_windows)
    before = approved.call_count

    capture = client.tool("observe_window", lease=selected["lease"])["content"]
    observation = json.loads(next(item["text"] for item in capture if item["type"] == "text"))["observation"]
    controls.desktop.observer.point_path = [{"name": "Delete file", "automation_id": "deleteButton", "control_type": "Button"}]
    assert client.tool("click", lease=selected["lease"], observation=observation, x=10, y=10)["delivered"]
    assert approved.call_count == before + 1
    controls.desktop.observer.point_path = []

    fixture = controls.desktop.observer
    with patch.dict(fixture.edit, name="Delete source file", automation_id="deleteButton", control_type="Button", editable=False):
        for key in ("enter", "return", "space"):
            before = approved.call_count
            sent_before = sent.call_count
            approved.return_value = False
            try:
                client.tool("press_keys", denied=True, lease=selected["lease"], key=key)
                assert approved.call_count == before + 1 and sent.call_count == sent_before
                assert approved.call_args.args[3] == "L3"
            finally:
                approved.return_value = True

    def native_click(operation, request, verify):
        verify()
        if operation == "foreground_describe":
            return {**fixture.edit, "native": True}
        assert operation == "foreground_click"
        return {"delivered": True, "method": "Invoke"}

    with patch.dict(fixture.edit, name="", automation_id="routineControl", control_type="Button", enabled=True), \
            patch("gemini_computer_use.desktop.request_background", side_effect=native_click):
        before = approved.call_count
        result = client.tool("click_element", lease=selected["lease"], automation_id="routineControl")
        assert result["delivered"] and result["method"] == "Invoke"
        assert approved.call_count == before

    capture = client.tool("observe_window", lease=selected["lease"])["content"]
    observation = json.loads(next(item["text"] for item in capture if item["type"] == "text"))["observation"]
    with patch.object(fixture, "elements_at_point", side_effect=[[], [{"name": "Delete file", "control_type": "Button"}]]):
        sent_before = sent.call_count
        client.tool("click", denied=True, lease=selected["lease"], observation=observation, x=10, y=10)
        assert sent.call_count == sent_before

    background = client.tool(
        "select_window", window=full_windows[1]["window"], desktop_session=full_task, background=True,
    )
    before = approved.call_count

    def background_worker(operation, request, cancelled):
        cancelled()
        if operation == "describe":
            return {"name": "Existing content", "runtime_id": [42], "kind": "set_value", "has_value": True}
        assert operation == "perform" and request["args"] == {"text": "edit"}
        return {"foreground_changed": False}

    with patch("gemini_computer_use.desktop.request_background", side_effect=background_worker) as worker:
        approved.return_value = False
        try:
            client.tool("background_set_value", denied=True, lease=background["lease"], runtime_id=[42], text="")
            assert approved.call_count == before + 1 and approved.call_args.args[3] == "L3"
            assert worker.call_count == 1
        finally:
            approved.return_value = True
        client.tool("background_set_value", lease=background["lease"], runtime_id=[42], text="edit")
        assert approved.call_count == before + 1

    def expansion_worker(operation, request, cancelled):
        cancelled()
        assert request["kind"] == "expand_collapse"
        if operation == "describe":
            name = "Delete source file" if request["runtime_id"] == [43] else "Navigation panel"
            return {"name": name, "state": "expanded", "runtime_id": request["runtime_id"]}
        assert request["runtime_id"] == [42] and request["args"] == {"state": "collapsed"}
        return {"foreground_changed": False, "changed": True, "state": "collapsed"}

    with patch("gemini_computer_use.desktop.request_background", side_effect=expansion_worker) as worker:
        before = approved.call_count
        collapsed = client.tool("background_expand_collapse", lease=background["lease"], runtime_id=[42], state="collapsed")
        assert collapsed["state"] == "collapsed" and approved.call_count == before
        approved.return_value = False
        try:
            client.tool("background_expand_collapse", denied=True, lease=background["lease"], runtime_id=[43], state="collapsed")
            assert approved.call_count == before + 1 and approved.call_args.args[3] == "L3"
            assert worker.call_count == 3
        finally:
            approved.return_value = True

    class BrowserFixture:
        running = True
        verified = False

        def watchdog_mark(self):
            return 0

        def watchdog_result(self, mark, *, action_started=False):
            return []

        def snapshot(self, include_console_errors=False, network_idle_timeout_ms=None, *, check=None, selector=None):
            if check:
                check()
            if selector:
                assert selector == ("heading", "Fixture")
                return {"text": "Fixture"}
            return {"url": "https://allowed.example/"}

        def validate_navigation(self, url):
            assert url.startswith("https://allowed.example/")

        def validate_download(self, url):
            assert url.startswith("https://allowed.example/")

        def bind_role(self, role, name):
            return {"role": role, "name": name}

        def bind_label(self, label):
            return {"label": label}

        def release_target(self, binding):
            pass

        def click_role(self, role, name, binding=None):
            return {"clicked": True}

        def type_label(self, label, text, binding=None):
            return {"filled": True}

        def scroll(self, delta_y):
            return {"scrolled": delta_y}

        def download(self, url, *, check=None):
            if check:
                check()
            return {"downloaded": True}

        def close(self):
            self.running = False
            return {"closed": True}

    browser = BrowserFixture()
    controls.browser = browser
    controls.browser_grant = "browser-fixture-lease"
    controls.browser_session = full_task
    controls.desktop.transport = client.headers["Mcp-Session-Id"]
    controls.browser_transport = controls.desktop.transport
    before = approved.call_count
    controls.browser_write("browser-fixture-lease", "click_role", "点击网页控件", "button · Submit", "button", "Submit")
    controls.browser_write("browser-fixture-lease", "type_label", "填写网页输入框", "Email · test", "Email", "test")
    controls.browser_write("browser-fixture-lease", "scroll", "滚动网页", "120", 120)
    controls.browser_download("browser-fixture-lease", "https://allowed.example/file.txt")
    controls.browser_write(
        "browser-fixture-lease", "click_role", "删除网页记录", "button · Delete project", "button", "Delete project",
    )
    assert approved.call_count == before + 1
    assert controls.close_browser("browser-fixture-lease")["closed"]
    assert approved.call_count == before + 1
    controls.desktop.transport = None

    controls.browser = BrowserFixture()
    controls.browser_grant = "browser-fixture-lease"
    controls.browser_session = full_task
    controls.browser_transport = client.headers["Mcp-Session-Id"]
    other = Client(client.port, state.token())
    other.tool("browser_isolated_close", denied=True, lease="browser-fixture-lease")
    assert controls.browser.running and approved.call_count == before + 1
    assert client.tool("browser_isolated_snapshot", lease="browser-fixture-lease",
                       selector={"role": "heading", "name": "Fixture"}) == {"text": "Fixture"}
    other.tool("browser_isolated_snapshot", denied=True, lease="browser-fixture-lease",
               selector={"role": "heading", "name": "Fixture"})
    assert other.request("DELETE")[0] in {200, 204}

    before = approved.call_count
    approved.return_value = False
    with patch.object(controls.browser, "click_role", wraps=controls.browser.click_role) as click:
        try:
            client.tool("browser_isolated_click", denied=True, lease="browser-fixture-lease", role="button", name="Confirm payment")
            assert approved.call_count == before + 1 and approved.call_args.args[3] == "L3"
            click.assert_not_called()
        finally:
            approved.return_value = True

    approved.side_effect = revoke_during_confirmation
    with patch.object(controls.browser, "click_role", wraps=controls.browser.click_role) as click:
        try:
            client.tool("browser_isolated_click", denied=True, lease="browser-fixture-lease", role="button", name="Delete project")
            click.assert_not_called()
        finally:
            approved.side_effect = None
    before = approved.call_count
    assert client.tool("browser_isolated_close", lease="browser-fixture-lease")["closed"]
    assert approved.call_count == before + 1
    controls.browser = None

    client.tool("read_workspace_file", denied=True, name="source.txt", desktop_session=full_task)
    path.write_text(json.dumps(full), encoding="utf-8")
    full_read = client.tool("read_workspace_file", name="source.txt")
    full_task = full_read["desktop_session"]
    controls.desktop.authorizations.task_grants[full_task].expires_at = time.monotonic() - 1
    client.tool("read_workspace_file", denied=True, name="source.txt", desktop_session=full_task)
    full_read = client.tool("read_workspace_file", name="source.txt")
    full_task = full_read["desktop_session"]
    path.write_text(json.dumps({**full, "minutes": 119}), encoding="utf-8")
    client.tool("read_workspace_file", denied=True, name="source.txt", desktop_session=full_task)


def verify_ocr_response(client, fixture, lease):
    def metadata(**options):
        result = client.tool("observe_screen", lease=lease, **options)["content"]
        assert any(item["type"] == "image" for item in result)
        return json.loads(next(item["text"] for item in result if item["type"] == "text"))

    with patch.object(fixture, "ocr_image", create=True) as recognize:
        assert "ocr" not in metadata(include_ocr=False)
        assert "ocr" not in metadata()
        recognize.assert_not_called()
        recognize.return_value = {"words": [], "truncated": False}
        data = metadata(include_ocr=True)["ocr"]
        assert data["status"] == "ok" and data["words"] == [] and data["elapsed_ms"] >= 0
        recognize.return_value = {"words": [{"text": "fixture OCR"}], "truncated": True}
        data = metadata(include_ocr=True)["ocr"]
        assert data["words"][0]["text"] == "fixture OCR" and data["truncated"]
        for code, stage in (("ocr_timeout", "recognize"), ("invalid_ocr_region", "preprocess")):
            recognize.side_effect = WindowsObservationError(code, "fixture", ocr_stage=stage)
            data = metadata(include_ocr=True)["ocr"]
            assert (data["status"], data["code"], data["stage"]) == ("unavailable", code, stage)
            assert data["elapsed_ms"] >= 0


def benchmark_ocr_off(port, token, fixture):
    client = Client(port, token)
    lease = client.tool("select_foreground")["lease"]
    timings = []
    with patch.object(fixture, "ocr_image", create=True) as recognize:
        for index in range(110):
            started = time.perf_counter()
            status, _, body = client.request("POST", "tools/call", {
                "name": "observe_screen", "arguments": {"lease": lease, "include_ocr": False},
            })
            assert status == 200 and b'"isError":true' not in body
            if index >= 10:
                timings.append((time.perf_counter() - started) * 1000)
        recognize.assert_not_called()
    print(json.dumps({"samples": len(timings), "p50_ms": round(median(timings), 3),
                      "p95_ms": round(sorted(timings)[94], 3), "wire_bytes": len(body)}))


def verify_compact_interaction(client, controls, fixture, lease):
    with patch.object(fixture, "screenshot", wraps=fixture.screenshot) as capture:
        previous = controls.desktop.authorizations.grants[lease].observation
        compact = client.tool("observe_compact", lease=lease, include_screenshot=False)["content"]
        assert len(compact) == 1 and compact[0]["type"] == "text"
        metadata = json.loads(compact[0]["text"])
        assert metadata["accessibility"]["elements"] and "observation" not in metadata
        assert controls.desktop.authorizations.grants[lease].observation is previous
        capture.assert_not_called()
        assert any(item["type"] == "image" for item in client.tool("observe_compact", lease=lease)["content"])

    original = fixture.active
    visible = [{"name": "Status", "automation_id": "other-status", "control_type": "Text",
                "enabled": True, "runtime_id": [111]}]

    def lookup(hwnd, name, automation_id, *, top_level_only=False, control_type=None):
        assert hwnd == original["hwnd"], "Verification switched to another window."
        assert top_level_only
        return {"elements": [
            element for element in visible
            if (name is None or element["name"] == name)
            and (automation_id is None or element["automation_id"] == automation_id)
            and (control_type is None or element.get("control_type") == control_type)
        ], "truncated": False}

    def show_status(*_):
        visible.append({"name": "Status", "automation_id": "exact-status", "control_type": "Button",
                        "enabled": True, "runtime_id": [112]})
        return {"delivered": True}

    def open_popup(*_):
        fixture.active = {**fixture.other, "owner_hwnd": original["hwnd"], "class_name": "#32770"}
        return {"delivered": True}

    def switch_before_action(*args, **kwargs):
        queried = lookup(*args, **kwargs)
        fixture.active = {**fixture.other, "pid": 9}
        return queried

    with patch.object(fixture, "find_exact", side_effect=lookup) as find, \
            patch.object(controls.desktop, "press", side_effect=show_status) as press:
        options = {"lease": lease, "action": "press_keys", "key": "ctrl+home", "seconds": 1}
        client.tool("interact_and_wait", denied=True, **options)
        assert client.tool("interact_and_wait", **options, wait_name="Status")["executed"] is False
        assert client.tool("interact_and_wait", **options, wait_name="Status",
                           wait_automation_id="exact-status")["matched"] is True
        assert client.tool("interact_and_wait", **options, wait_automation_id="exact-status")["executed"] is False
        assert client.tool("interact_and_wait", **options,
                           wait_selector={"control_type": "Button", "name": "Status"})["executed"] is False
        assert client.tool("find_element", lease=lease,
                           selector={"control_type": "Button", "name": "Status"})["automation_id"] == "exact-status"
        client.tool("find_element", denied=True, lease=lease, selector={"name": "Status"})
        client.tool("find_element", denied=True, lease=lease, name="Status", selector={"control_type": "Button"})
        client.tool("interact_and_wait", denied=True, **options, wait_name="Status", wait_selector={"name": "Status"})
        assert press.call_count == 1
        press.side_effect = open_popup
        before = find.call_count
        result = client.tool("interact_and_wait", **options, wait_automation_id="popup-status")
        assert result["executed"] and result["matched"] is None and press.call_count == 2
        assert find.call_count == before + 1
        fixture.active = original
        find.side_effect = switch_before_action
        client.tool("interact_and_wait", denied=True, **options, wait_automation_id="foreign-status")
        assert press.call_count == 2
        fixture.active = original
        find.side_effect = lambda *_, **__: {"elements": [], "truncated": True}
        press.side_effect = None
        press.return_value = {"delivered": True}
        result = client.tool("interact_and_wait", **options, wait_automation_id="popup-status", wait_for="disappear")
        assert result["executed"] and result["matched"] is False and result["scan_truncated"]
        assert press.call_count == 3


def benchmark_ui_changes(port, token, controls, fixture, *, baseline):
    client = Client(port, token)
    grant = client.tool("select_foreground")
    lease = grant["lease"]
    count = len(client.result("tools/list", {})["tools"])
    fixture.edit.update(automation_id="fixture-editor", enabled=True)
    visible = False

    def lookup(_hwnd, name, automation_id, **_):
        matches = (name is None or name == fixture.edit["name"]) and (
            automation_id is None or automation_id == fixture.edit["automation_id"])
        return {"elements": [fixture.edit.copy()] if visible and matches else [], "truncated": False}

    def press(*_):
        nonlocal visible
        visible = True
        return {"delivered": True}

    def request(tool, **options):
        status, _, body = client.request("POST", "tools/call", {
            "name": tool, "arguments": {"lease": lease, **options},
        })
        assert status == 200
        event = next((line[6:] for line in body.splitlines() if line.startswith(b"data: ")), body)
        result = json.loads(event)["result"]
        assert not result.get("isError"), result
        return result, len(body)

    def measure(operation):
        elapsed, sizes = [], []
        for sample in range(55):
            started = time.perf_counter()
            size = operation()
            if sample >= 5:
                elapsed.append((time.perf_counter() - started) * 1000)
                sizes.append(size)
        return {"p50_ms": round(median(elapsed), 3), "p95_ms": round(sorted(elapsed)[47], 3),
                "median_wire_bytes": median(sizes)}

    def observe():
        options = {} if baseline else {"include_screenshot": False}
        result, size = request("observe_compact", **options)
        assert any(part["type"] == "image" for part in result["content"]) is baseline
        return size

    def interact():
        nonlocal visible
        visible = False
        if baseline:
            sent, one = request("press_keys", key="ctrl+home")
            verified, two = request("find_element", automation_id="fixture-editor")
            assert sent["structuredContent"]["delivered"] and verified["structuredContent"]["automation_id"] == "fixture-editor"
            return one + two
        result, size = request("interact_and_wait", action="press_keys", key="ctrl+home",
                               wait_automation_id="fixture-editor")
        assert result["structuredContent"]["executed"] and result["structuredContent"]["matched"]
        return size

    with patch.object(fixture, "find_exact", side_effect=lookup), patch.object(controls.desktop, "press", side_effect=press):
        print(json.dumps({"tool_count": count, "samples": 50, "observe": measure(observe),
                          "interact": measure(interact), "interaction_calls": 2 if baseline else 1}))


def verify(state, controls, fixture, port, approved, sent):
    first = Client(port, state.token())
    second = Client(port, state.token())
    params = {"name": "list_windows", "arguments": {}}
    standard = first.result("tools/call", params)
    initial = standard["structuredContent"]["windows"]
    assert all("title" not in item for item in initial)
    grant = first.tool("select_foreground")
    assert grant["authorization"] == "session" and 0 < grant["expires_in"] <= 7200
    lease = grant["lease"]
    verify_batch(first, controls, fixture, lease)
    assert first.tool("inspect_window_state", lease=lease, include_app_context=True)["app_context"] == {"status": "disabled"}
    assert "app_context" not in first.tool("inspect_window_state", lease=lease)
    application = controls.desktop.authorizations.grants[lease].application
    (state.folder / "adapter_registry.json").write_text(json.dumps({
        "version": 1,
        "profiles": [{"executable": application[0], "sha256": application[1],
                      "window_class": fixture.editor["class_name"],
                      "selectors": {"field": {"name": fixture.edit["name"], "control_type": fixture.edit["control_type"]}}}],
    }), encoding="utf-8")
    with patch.dict(fixture.edit, {"enabled": True}):
        assert first.tool("find_element", lease=lease, adapter_key="field")["name"] == fixture.edit["name"]
        second.tool("find_element", denied=True, lease=lease, adapter_key="field")
    verify_ocr_response(first, fixture, lease)
    verify_compact_interaction(first, controls, fixture, lease)
    second.tool("inspect_window_state", denied=True, lease=lease)
    background_lease = verify_background(first, second, fixture, grant, initial, approved)
    key_to_other = initial[1]["window"]
    second.tool("select_window", denied=True, window=key_to_other)
    fixture.editor["title"] = "Updated document"
    assert first.tool("inspect_window_state", lease=lease)["window"]["title"] == "Updated document"
    with patch.dict(fixture.edit, {"enabled": True}):
        observed = first.tool("observe_compact", lease=lease)["content"]
        binding = json.loads(next(block["text"] for block in observed if block["type"] == "text"))
    ref = binding["accessibility"]["elements"][0]["element_ref"]
    extra = first.tool("select_window", window=key_to_other, desktop_session=grant["desktop_session"])
    assert extra["foreground"] and extra["desktop_session"] == grant["desktop_session"]
    first.tool("click_element", denied=True, lease=extra["lease"],
               observation=binding["observation"], element_ref=ref)
    first.tool("inspect_background_window", denied=True, lease=background_lease)
    first.tool("inspect_window_state", denied=True, lease=lease)
    assert first.tool("focus_window", lease=lease)["foreground"]

    assert is_high_risk_delete_action("Delete project")
    assert is_high_risk_delete_action("deleteButton")
    assert is_high_risk_delete_action("移除")
    assert is_high_risk_delete_action("清除浏览记录")
    assert is_high_risk_delete_action("Move to Recycle Bin")
    assert is_high_risk_delete_action("Remove project")
    assert is_high_risk_delete_action("永久删除源文件")
    assert not is_high_risk_delete_action("Submit form")
    assert not is_high_risk_delete_action("Remove filter")
    assert not is_high_risk_delete_action("清除筛选")
    assert is_trash_target("Recycle Bin") and is_trash_target("拖到回收站")
    assert delete_key_targets_user_data(
        {"process": "explorer.exe"}, {"editable": False}, "delete",
    )
    assert delete_key_targets_user_data(
        {"process": "chrome.exe"}, {"editable": False}, "shift+delete",
    )
    assert not delete_key_targets_user_data(
        {"process": "chrome.exe"}, {"editable": True}, "delete",
    )
    assert not delete_key_targets_user_data(
        {"process": "explorer.exe"}, {"editable": True}, "backspace",
    )

    before = approved.call_count
    assert first.tool("type_text", lease=lease, text="First line\nSecond line")["delivered"]
    assert first.tool("press_keys", lease=lease, key="ctrl+home")["delivered"]
    assert first.tool("scroll", lease=lease, steps=-2, horizontal=1)["delivered"]
    assert sent.call_count == 3 and approved.call_count == before
    fixture.edit["multiline"] = False
    first.tool("type_text", denied=True, lease=lease, text="Unsafe\nsingle-line submission")
    fixture.edit["multiline"] = True
    capture = first.tool("observe_window", lease=lease)["content"]
    assert any(item["type"] == "image" for item in capture)
    observation = json.loads(next(item["text"] for item in capture if item["type"] == "text"))["observation"]
    assert first.tool("drag", lease=lease, observation=observation, points=[[10, 10], [40, 40]])["delivered"]
    assert approved.call_count == before + 1

    def confirm_with_focus_change(*_args):
        fixture.edit.update(focus_change)
        return True

    fixture.edit["multiline"] = False
    focus_change = {"rect": [2, 0, 64, 64]}
    approved.side_effect = confirm_with_focus_change
    try:
        assert first.tool("type_text", lease=lease, text="same focused element")["delivered"]
        focus_change = {"runtime_id": [43]}
        sent_before = sent.call_count
        first.tool("type_text", denied=True, lease=lease, text="changed focused element")
        assert sent.call_count == sent_before
    finally:
        approved.side_effect = None
        fixture.edit.update(multiline=True, rect=[0, 0, 64, 64], runtime_id=[42])
    assert first.tool("end_desktop_session", desktop_session=grant["desktop_session"])["revoked_windows"] == 2
    first.tool("inspect_window_state", denied=True, lease=lease)
    first.tool("interact_and_wait", denied=True, lease=lease, action="press_keys",
               key="ctrl+home", wait_automation_id="expired")
    first.tool("inspect_window_state", denied=True, lease=extra["lease"])

    preferences = controls.desktop.authorizations.policy_path
    preferences.write_text('{"mode":"duration","minutes":5,"revision":""}', encoding="utf-8")
    timed = second.tool("select_foreground", background=True)
    assert timed["expires_in"] == 300 and timed["background"]
    controls.desktop.authorizations.grants[timed["lease"]].expires_at = time.monotonic() - 1
    second.tool("inspect_background_window", denied=True, lease=timed["lease"])
    second.tool("inspect_window_state", denied=True, lease=timed["lease"])
    timed = second.tool("select_foreground")
    assert second.request("DELETE")[0] in {200, 204}
    first.tool("inspect_window_state", denied=True, lease=timed["lease"])
    assert timed["lease"] not in controls.desktop.authorizations.grants

    modern = Client(port, state.token(), modern=True)
    current = modern.tool("select_foreground")
    assert 0 < current["expires_in"] <= 7200
    assert modern.tool("inspect_window_state", lease=current["lease"])["document_text"] == "synthetic"
    first.tool("inspect_window_state", denied=True, lease=current["lease"])
    preferences.write_text('{"mode":"session","minutes":5,"revision":"local-revocation"}', encoding="utf-8")
    modern.tool("inspect_window_state", denied=True, lease=current["lease"])
    replacement = modern.tool("select_foreground")
    preferences.write_text('{"mode":"session","minutes":6,"revision":"local-revocation"}', encoding="utf-8")
    modern.tool("inspect_window_state", denied=True, lease=replacement["lease"])
    replacement = modern.tool("select_foreground")
    assert modern.tool("end_desktop_session", desktop_session=replacement["desktop_session"])["revoked_windows"] == 1
    modern.tool("inspect_window_state", denied=True, lease=replacement["lease"])
    # One ordinary connection remains open; fill its pool during the Gemini task.
    ordinary_connections = [Client(port, state.token()) for _ in range(7)]
    try:
        verify_google_task(port, state.token(), first, modern, approved)
    finally:
        for connection in ordinary_connections:
            assert connection.request("DELETE")[0] in {200, 204}
    verify_chrome_navigation(first, fixture, approved, sent)
    verify_custom_scope(first, controls, fixture, approved, sent)
    verify_mcp_task_scope(first, state, controls, approved, sent)


def verify_batch(client, controls, fixture, lease):
    from gemini_computer_use.batch_control import BatchControl
    from gemini_computer_use.input_devices import ActionRejected

    key = {"action": "press_keys", "key": "ctrl+home"}
    verify_step = {"action": "verify_action", "selector": {"name": fixture.edit["name"]}}
    wait_step = {"action": "wait_until", "selector": {"control_type": fixture.edit["control_type"]}, "seconds": 1}

    def invoke(*steps):
        return client.tool("batch_actions", lease=lease, steps=list(steps))

    with patch.object(BatchControl, "start"), patch.object(controls.desktop, "press") as press:
        result = invoke(key, verify_step, key, wait_step, verify_step)
        assert [step["index"] for step in result["completed_steps"]] == list(range(5))
        assert result["failed_index"] is None and press.call_count == 2
        attempts = 0

        def interrupt(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 2:
                raise ActionRejected("Fixture takeover.", code="user_takeover", outcome_unknown=True)

        press.side_effect = interrupt
        result = invoke(key, verify_step, key, key, key, key)
        assert result["failed_index"] == 2 and attempts == 2
        assert result["failure"] == {"code": "user_takeover", "outcome": "unknown"}
        press.side_effect = None
        press.reset_mock()
        duplicate = {"action": "click_element", "element_ref": "e_0123456789abcdef", "observation": "fixture-observation"}
        client.tool("batch_actions", denied=True, lease=lease, steps=[key, duplicate, duplicate])
        client.tool("batch_actions", denied=True, lease=lease, steps=[key] * 9)
        press.assert_not_called()

        def high_risk(*args, **kwargs):
            controls.desktop.approve("fixture", "fixture", "fixture", risk="L3")

        press.side_effect = high_risk
        result = invoke(key, key)
        assert result["failed_index"] == 0 and result["failure"]["code"] == "batch_high_risk"
        assert press.call_count == 1

        def switch(*args, **kwargs):
            fixture.active = fixture.other

        press.side_effect = switch
        try:
            result = invoke(key, key)
            assert result["failed_index"] == 0 and result["failure"]["outcome"] == "unknown"
            assert press.call_count == 2
        finally:
            fixture.active = fixture.editor


def benchmark_batch_form(port, token, controls, fixture):
    client = Client(port, token)
    lease = client.tool("select_foreground")["lease"]
    label = fixture.edit["name"]
    steps = [
        {"action": "click_element", "name": label},
        {"action": "fill_field", "name": label, "text": "Fixture one"},
        {"action": "verify_action", "selector": {"name": label}},
        {"action": "fill_field", "name": label, "text": "Fixture two"},
        {"action": "wait_until", "selector": {"name": label}, "seconds": 1},
    ]
    values, samples = [], [[], []]
    writes = []

    def fill(*args, **kwargs):
        value = kwargs["value"] if "value" in kwargs else args[3]
        values.append(value)
        return {"delivered": True}

    def click(*args, **kwargs):
        writes.append("click")
        return {"delivered": True}

    with patch.object(controls.desktop, "click_element", side_effect=click), \
            patch.object(controls.desktop, "fill_field", side_effect=fill):
        for repeat in range(21):
            for mode in (repeat % 2, 1 - repeat % 2):
                values.clear()
                writes.clear()
                started = time.perf_counter()
                if mode:
                    result = client.tool("batch_actions", lease=lease, steps=steps)
                    assert result["failed_index"] is None and len(result["completed_steps"]) == 5
                else:
                    client.tool("click_element", lease=lease, name=label)
                    client.tool("fill_field", lease=lease, name=label, text="Fixture one")
                    assert client.tool("verify_action", lease=lease, name=label)["visible"]
                    client.tool("fill_field", lease=lease, name=label, text="Fixture two")
                    assert client.tool("wait_until", lease=lease, name=label, seconds=1)["visible"]
                elapsed = (time.perf_counter() - started) * 1000
                assert values == ["Fixture one", "Fixture two"] and writes == ["click"]
                if repeat:
                    samples[mode].append(elapsed)
    print(json.dumps({"sequence_calls": [5, 1], "fixture_approvals_in_timing": 0,
                      "p50_ms": [round(median(group), 2) for group in samples],
                      "p95_ms": [round(sorted(group)[18], 2) for group in samples]}))


def benchmark_desktop_baseline(port, token):
    client = Client(port, token)
    lease = client.tool("select_foreground")["lease"]
    cases = {
        "list_windows": {},
        "observe_compact": {"lease": lease, "include_screenshot": False},
        "observe_screen": {"lease": lease, "include_ocr": False},
        "press_keys": {"lease": lease, "key": "ctrl+home"},
    }
    cold, samples, sizes = {}, {name: [] for name in cases}, {}
    for index in range(55):
        order = list(cases)
        order = order[index % len(order):] + order[:index % len(order)]
        for name in order:
            started = time.perf_counter()
            status, _, body = client.request("POST", "tools/call", {"name": name, "arguments": cases[name]})
            elapsed = (time.perf_counter() - started) * 1000
            event = next((line[6:] for line in body.splitlines() if line.startswith(b"data: ")), body)
            assert status == 200 and not json.loads(event)["result"].get("isError")
            if index == 0:
                cold[name] = round(elapsed, 2)
            if index >= 5:
                samples[name].append(elapsed)
                sizes[name] = len(body)
    print(json.dumps({name: {"first_ms": cold[name], "p50_ms": round(median(values), 2),
                            "p95_ms": round(sorted(values)[47], 2), "wire_bytes": sizes[name]}
                      for name, values in samples.items()}))


def main():
    with TemporaryDirectory() as folder, socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        state = LocalState(Path(folder))
        state.initialize()
        state.config["tool_profile"] = "gemini_v1_full"
        controls = Controls(state)
        observer = use_fixture_observer(controls)
        app = create_app(state, controls, port=port)
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline
                time.sleep(0.02)
            with fixture_approvals() as approved, \
                    patch("gemini_computer_use.desktop.send_input") as sent, \
                    patch("gemini_computer_use.desktop.user32.SetPhysicalCursorPos", return_value=True):
                if "--ocr-fast-path" in sys.argv[1:]:
                    benchmark_ocr_off(port, state.token(), observer)
                elif "--uia-compare" in sys.argv[1:]:
                    benchmark_ui_changes(port, state.token(), controls, observer, baseline="baseline" in sys.argv[1:])
                elif "--desktop-baseline" in sys.argv[1:]:
                    benchmark_desktop_baseline(port, state.token())
                elif "--batch-form" in sys.argv[1:]:
                    benchmark_batch_form(port, state.token(), controls, observer)
                else:
                    verify(state, controls, observer, port, approved, sent)
        finally:
            server.should_exit = True
            thread.join(10)
            controls.shutdown()
    print("Both MCP transports, authorization boundaries, window switch and input policy verified.")


if __name__ == "__main__":
    main()
