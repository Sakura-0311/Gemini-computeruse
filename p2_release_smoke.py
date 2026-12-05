"""Run P2 against real Office windows and Chromium on a private MCP listener.

The harness creates disposable Office documents and a synthetic web form. It
answers local approval in the private service only, and uses a separate Windows
window station for clipboard tests. It never operates on existing documents.
"""

import argparse
import asyncio
from base64 import b64decode
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import datetime
import json
from math import ceil
import os
from pathlib import Path
import re
import socket
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
from uuid import uuid4

import uvicorn

from desktop_smoke import Client, fixture_approvals
from gemini_computer_use import VERSION
from gemini_computer_use.core import Controls
from gemini_computer_use.server import create_app
from gemini_computer_use.state import LocalState


FORM_URL = "https://example.com/gemini-p2-fixture"
FORM = """<!doctype html><title>Local P2 test fixture</title>
<label>Transfer value <input id="draft"></label>
<button onclick="document.getElementById('result').textContent = document.getElementById('draft').value">
Record fixture value
</button>
<p id="result"></p>"""


def wait_for(predicate, *, seconds=10):
    deadline = monotonic() + seconds
    while monotonic() < deadline:
        if result := predicate():
            return result
        sleep(0.05)
    raise TimeoutError("The P2 test fixture did not become ready.")


@contextmanager
def runtime(root):
    (root / "config.toml").write_text(
        'browser_channel = "chrome"\nbrowser_headless = true\nbrowser_allowed_hosts = ["example.com"]\n'
        'enable_powershell_diagnostics = true\nenable_scoped_approvals = true\n',
        encoding="ascii",
    )
    (root / "desktop-authorization.json").write_text(json.dumps({
        "mode": "duration", "minutes": 120, "revision": "p2-fixture", "permission_mode": "custom",
        "bundled_actions": [
            "browser_start", "browser_navigation", "browser_type", "browser_click", "browser_close",
            "powershell_diagnostics",
        ],
    }), encoding="ascii")
    state = LocalState(root)
    state.initialize()
    controls = Controls(state)
    approval_log = []

    def approve(action, target, details, risk, *_):
        approval_log.append((action, target, details, risk))
        return not controls.stopped.is_set()

    with socket.socket() as listener, fixture_approvals(side_effect=approve):
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(create_app(state, controls, port=port), log_level="critical"))
        worker = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            wait_for(lambda: server.started)
            controls.warm_capture()
            yield Client(port, state.token(), timeout=25), controls, approval_log
        finally:
            server.should_exit = True
            worker.join(10)
            controls.shutdown()
            if worker.is_alive():
                raise TimeoutError("The private P2 test runtime did not stop.")


@contextmanager
def office(controls, kind):
    from comtypes.client import CreateObject
    from gemini_computer_use.windows import _ancestor

    allowed = {"Word": {"winword.exe", "wps.exe"}, "Excel": {"excel.exe", "et.exe", "wps.exe"}}[kind]
    existing = {window["pid"] for window in controls.observer.list_windows() if window["process"] in allowed}
    app = CreateObject(f"{kind}.Application", dynamic=True)
    documents = app.Documents if kind == "Word" else app.Workbooks
    if documents.Count:
        # This may be an existing Office automation instance. Leave it intact.
        raise RuntimeError(f"{kind} already has an open document.")
    created = None
    window = None
    prior_alerts = app.DisplayAlerts
    try:
        app.DisplayAlerts = 0
        created = documents.Add()
        if kind == "Word":
            created.Range().Text = "P2 synthetic Word source"
        else:
            created.Worksheets.Item(1).Range("A1").Value2 = "P2 synthetic Excel source"
        app.Visible = True
        editor = app.ActiveWindow
        editor.Visible = True
        hwnd = _ancestor(int(editor.Hwnd), 2)
        window = wait_for(lambda: controls.observer.window_info(hwnd))
        if window["process"] not in allowed:
            raise RuntimeError("The Office COM class returned an unexpected local application.")
        yield created, window
    finally:
        if created is not None:
            created.Close(False)
        app.DisplayAlerts = prior_alerts
        if window and window["pid"] not in existing and documents.Count == 0:
            if kind == "Word":
                app.Quit(False)
            else:
                app.Quit()


def register_office_fixtures(controls, *windows):
    registered = {}
    for window in windows:
        identity = controls.observer.application_identity(window)
        if identity is None:
            raise RuntimeError("No executable identity for the disposable Office window.")
        path, fingerprint = identity
        registered[path] = fingerprint
    (controls.state.folder / "desktop-applications.json").write_text(json.dumps({
        "schema_version": 1, "revision": uuid4().hex,
        "apps": [{"path": path, "sha256": digest} for path, digest in registered.items()],
    }), encoding="utf-8")


def install_fixture_route(controls):
    def route():
        controls.browser._page.route(
            FORM_URL, lambda request: request.fulfill(status=200, content_type="text/html", body=FORM),
        )

    run_fixture(controls, "p2_fixture_route", route)


def run_fixture(controls, name, operation):
    task = controls.run(name, "L0", operation)
    return asyncio.run_coroutine_threadsafe(task, controls.loop).result(10)


def image_bytes(result):
    return next(b64decode(block["data"], validate=True) for block in result["content"] if block["type"] == "image")


def run_private_clipboard(value):
    path = Path(__file__).with_name("clipboard_smoke.py")
    subprocess.run([sys.executable, str(path), "--private-roundtrip"], input=value + "\n", text=True,
                   capture_output=True, check=True, timeout=12)
    return value


def percentile(values):
    if not values:
        return {}
    return {"p50_ms": round(median(values), 3), "p95_ms": round(sorted(values)[ceil(0.95 * len(values)) - 1], 3)}


def scenarios(root, api, controls, approvals, word, excel, repetitions):
    word_doc, word_window = word
    excel_book, excel_window = excel
    assert word_window["hwnd"] != excel_window["hwnd"], "Office fixtures must have separate native HWNDs."
    register_office_fixtures(controls, word_window, excel_window)
    browser = api.tool("browser_isolated_start")
    lease = browser["lease"]
    task = browser["desktop_session"]
    print(json.dumps({"mcp_office_processes": [word_window["process"], excel_window["process"]]}), flush=True)
    install_fixture_route(controls)
    assert api.tool("browser_isolated_navigate", lease=lease, url=FORM_URL)["url"] == FORM_URL
    sheet = excel_book.Worksheets.Item(1)
    def select(client, target, desktop_session=None):
        candidates = client.tool("list_windows", **({"desktop_session": desktop_session} if desktop_session else {}))
        controls.desktop.transport = client.headers["Mcp-Session-Id"]
        try:
            reference = controls.desktop._reference(target)
        finally:
            controls.desktop.transport = None
        assert any(item["window"] == reference for item in candidates["windows"]), "The disposable Office HWND was not listed."
        return client.tool("select_window", window=reference, desktop_session=desktop_session, background=True, focus=False)

    word_lease = select(api, word_window, task)["lease"]
    excel_lease = select(api, excel_window, task)["lease"]
    word_process, excel_process = word_window["process"], excel_window["process"]
    second_client = Client(api.port, controls.state.token(), timeout=25)
    second_excel = select(second_client, excel_window)
    scoped_checks = set()

    def snapshot(**kwargs):
        return api.tool("browser_isolated_snapshot", lease=lease, **kwargs)

    def submit(value):
        api.tool("browser_isolated_type", lease=lease, label="Transfer value", text=value)
        api.tool("browser_isolated_click", lease=lease, role="button", name="Record fixture value")
        tree = snapshot()["accessibility_tree"]
        assert value in tree
        return tree

    def inspect_office(office_lease, process, *, client=api):
        result = client.tool("inspect_background_window", lease=office_lease, max_nodes=100)
        assert result["window"]["process"] == process and result["elements"], "Native Office UIA tree was empty."

    def observe_office(office_lease):
        result = api.tool("observe_compact", lease=office_lease, allow_background=True, max_nodes=25)
        assert len(image_bytes(result)) > 512

    def word_to_web():
        observe_office(word_lease)
        submit(word_doc.Range().Text.strip().split("\r")[0])

    def excel_to_web():
        observe_office(excel_lease)
        submit(sheet.Range("A1").Value2)

    def process_to_web():
        count = len(approvals)
        process = api.tool("run_powershell", operation="process_status", pid=word_window["pid"], desktop_session=task)
        assert process["engine"] == "win32" and process["value"].casefold() == Path(word_process).stem.casefold()
        assert len(approvals) == count, "An L1 process query unexpectedly asked for further approval."
        submit(f"Office process {process['value']}")

    def service_to_excel():
        service = api.tool("run_powershell", operation="service_status", service="EventLog", desktop_session=task)
        assert service["engine"] == "win32"
        sheet.Range("B1").Value2 = str(service["value"])
        assert sheet.Range("B1").Value2 == str(service["value"])
        inspect_office(excel_lease, excel_process)

    def scoped_diagnostic(operation, count=1):
        first = len(approvals)
        values = [api.tool("run_powershell", operation=operation, desktop_session=task)["value"] for _ in range(count)]
        new_approvals = sum(item[1] == "Windows PowerShell" and item[3] == "L2" for item in approvals[first:])
        assert new_approvals == int(operation not in scoped_checks), "The fixed operation's scoped approval was inconsistent."
        scoped_checks.add(operation)
        return values

    def diagnostic_to_word():
        values = scoped_diagnostic("utc_time", 2)
        assert all(datetime.fromisoformat(value) for value in values)
        word_doc.Range().Text = "P2 synthetic Word source\r" + values[-1]
        assert values[-1] in word_doc.Range().Text
        inspect_office(word_lease, word_process)

    def diagnostic_to_excel():
        value, = scoped_diagnostic("version")
        assert re.fullmatch(r"\d+(?:\.\d+){1,4}", value)
        sheet.Range("B2").Value2 = value
        assert sheet.Range("B2").Value2 == value
        inspect_office(excel_lease, excel_process)

    def clipboard_to_web():
        submit(run_private_clipboard("P2 clipboard to browser fixture"))

    def web_to_clipboard():
        value = "P2 browser to clipboard fixture"
        assert value in submit(value)
        run_private_clipboard(value)

    def screenshot_to_excel():
        image = image_bytes(api.tool("browser_isolated_screenshot", lease=lease))
        assert image.startswith(b"\x89PNG\r\n\x1a\n")
        path = root / "fixture-browser.png"
        path.write_bytes(image)
        shape = sheet.Shapes.AddPicture(str(path), False, True, 30, 50, 240, 150)
        try:
            assert shape.Width >= 239
        finally:
            shape.Delete()

    def concurrent_office_and_web():
        with ThreadPoolExecutor(2) as pool:
            word_call = pool.submit(inspect_office, word_lease, word_process)
            excel_call = pool.submit(inspect_office, second_excel["lease"], excel_process, client=second_client)
            word_call.result(15)
            excel_call.result(15)
        assert snapshot(network_idle_timeout_ms=1500)["network_idle"] is True

    cases = [
        word_to_web, excel_to_web, process_to_web, service_to_excel, diagnostic_to_word,
        diagnostic_to_excel, clipboard_to_web, web_to_clipboard, screenshot_to_excel, concurrent_office_and_web,
    ]
    successes, rows = [], []
    for _ in range(repetitions):
        for case in cases:
            started = monotonic()
            try:
                case()
            except Exception as error:
                rows.append({"name": case.__name__, "success": False, "error": (str(error) or type(error).__name__)[:450]})
            else:
                elapsed = round((monotonic() - started) * 1000, 3)
                rows.append({"name": case.__name__, "success": True, "duration_ms": elapsed})
                successes.append(elapsed)
            print(json.dumps(rows[-1], ensure_ascii=True), flush=True)

    api.tool("end_desktop_session", desktop_session=task)
    api.tool("browser_isolated_snapshot", denied=True, lease=lease)
    api.tool("inspect_background_window", denied=True, lease=word_lease)
    second_client.tool("end_desktop_session", desktop_session=second_excel["desktop_session"])
    report = {
        "scenarios": len(cases), "passed": len(successes), "attempts": len(rows),
        "success_rate": round(len(successes) / len(rows), 4), **percentile(successes),
        "approvals": len(approvals), "mcp_office_windows": True, "runs": rows,
    }
    print(json.dumps(report, ensure_ascii=True), flush=True)
    return report["success_rate"] >= 0.9


def soak(api, controls, seconds):
    def start_browser(task=None):
        browser = api.tool("browser_isolated_start", desktop_session=task)
        lease = browser["lease"]
        assert api.tool("browser_isolated_snapshot", lease=lease)["url"] == "about:blank"
        install_fixture_route(controls)
        assert api.tool("browser_isolated_navigate", lease=lease, url=FORM_URL)["url"] == FORM_URL
        return lease, browser["desktop_session"]

    lease, task = start_browser()
    measurements = []
    started = monotonic()
    rounds = failures = 0
    while monotonic() - started < seconds:
        tick = monotonic()
        try:
            assert api.tool("get_status")["version"] == VERSION
            assert api.tool("browser_isolated_snapshot", lease=lease)["url"] == FORM_URL
            assert api.tool("run_powershell", operation="process_status", pid=os.getpid(), desktop_session=task)["engine"] == "win32"
            if rounds % 15 == 0:
                assert datetime.fromisoformat(api.tool("run_powershell", operation="utc_time", desktop_session=task)["value"])
        except Exception as error:
            failures += 1
            print(json.dumps({"failed_round": rounds + 1, "error": str(error)[:240]}), flush=True)
            if "browser_disconnected" in str(error):
                lease, _ = start_browser(task)
        else:
            measurements.append(round((monotonic() - tick) * 1000, 3))
        rounds += 1
        if rounds % 30 == 0:
            print(json.dumps({"rounds": rounds, "failed": failures,
                              "seconds": round(monotonic() - started), **percentile(measurements)}), flush=True)
        if rounds == 15:
            assert controls.set_paused(True)
            api.tool("browser_isolated_snapshot", denied=True, lease=lease)
            assert controls.set_paused(False)
            assert api.tool("browser_isolated_snapshot", lease=lease)["url"] == FORM_URL
            before_disconnect = lease
            start_recovery = monotonic()
            run_fixture(controls, "p2_fixture_browser_interrupt", lambda: controls.browser._page.close())
            refused = api.tool("browser_isolated_snapshot", denied=True, lease=before_disconnect)
            assert "browser_disconnected" in refused["content"][0]["text"]
            lease, _ = start_browser(task)
            assert lease != before_disconnect
            api.tool("browser_isolated_snapshot", denied=True, lease=before_disconnect)
            print(json.dumps({"browser_recovery_ms": round((monotonic() - start_recovery) * 1000, 3),
                              "fresh_lease": True, "previous_lease_rejected": True}), flush=True)
        sleep(max(0, 2 - (monotonic() - tick)))
    api.tool("end_desktop_session", desktop_session=task)
    api.tool("browser_isolated_snapshot", denied=True, lease=lease)
    print(json.dumps({"soak_seconds": round(monotonic() - started, 1), "rounds": rounds,
                      "failures": failures, "pause_resume": True, **percentile(measurements)}), flush=True)
    return failures == 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--repetitions", type=int, default=1)
    mode.add_argument("--soak-seconds", type=int)
    args = parser.parse_args()
    if not 1 <= args.repetitions <= 50:
        parser.error("--repetitions must be between 1 and 50")
    if args.soak_seconds is not None and args.soak_seconds < 35:
        parser.error("--soak-seconds must allow at least 35 seconds for the interrupt probe")
    with TemporaryDirectory(prefix="gemini-p2-fixture-") as temporary:
        root = Path(temporary)
        with runtime(root) as (client, controls, approvals):
            if args.soak_seconds:
                okay = soak(client, controls, args.soak_seconds)
            else:
                with ExitStack() as fixtures:
                    word = fixtures.enter_context(office(controls, "Word"))
                    excel = fixtures.enter_context(office(controls, "Excel"))
                    okay = scenarios(root, client, controls, approvals, word, excel, args.repetitions)
    sys.exit(0 if okay else 1)
