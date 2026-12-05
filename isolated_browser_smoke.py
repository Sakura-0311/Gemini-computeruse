"""Verify download guards and, optionally, a sandboxed local Chrome channel."""

from io import BytesIO
import json
from pathlib import Path
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import monotonic, time

from gemini_computer_use.browser import BrowserError, IsolatedBrowser, _download_suffix, _save_download


def blocked(operation):
    try:
        operation()
    except BrowserError:
        return
    raise AssertionError("A blocked download or destination was accepted.")


def verify_downloads(root):
    class Response(BytesIO):
        length = 8

        def __init__(self, disposition):
            super().__init__(b"fixture\n")
            self.disposition = disposition

        def getheader(self, name):
            return {"Content-Disposition": self.disposition, "Content-Length": "8"}.get(name)

    for path in ("/tool.EXE", "/scripts/tool%2eps1", "/a%5Ctool.bat%20", "/a/tool.dll:stream"):
        blocked(lambda: _download_suffix(path))
    headers = ('attachment; filename="setup.msi"', "attachment; filename*=UTF-8''setup%2Ecmd")
    for header in headers:
        blocked(lambda: _save_download(Response(header), root, "/report.txt", monotonic() + 2))
    assert not list(root.iterdir())
    saved = _save_download(Response('attachment; filename="report.txt"'), root, "/report.txt", monotonic() + 2,
                           verify_directory=lambda: root.resolve(strict=True))
    assert (root / saved["filename"]).read_bytes() == b"fixture\n"
    before_cancel = set(root.iterdir())
    calls = 0

    def cancelled():
        nonlocal calls
        calls += 1
        if calls == 3:
            raise BrowserError("Cancelled in fixture.")

    blocked(lambda: _save_download(Response(None), root, "/other.txt", monotonic() + 2, check=cancelled))
    assert calls == 3 and set(root.iterdir()) == before_cancel
    boundary, outside = root / "downloads", root / "outside"
    boundary.mkdir()
    outside.mkdir()
    local = IsolatedBrowser(["example.com"], download_root=boundary, download_boundary=boundary)
    assert local._download_directory() == boundary
    local.download_root = outside
    blocked(local._download_directory)


def verify_native(root):
    browser = IsolatedBrowser(["example.com"], download_root=root, download_boundary=root, headless=True, channel="chrome")
    url = "https://example.com/"
    fixture_url = "https://example.com/gemini-automation-fixture"
    html = '<label>Draft <input></label><button onclick="this.textContent=\'Done\'">Run fixture</button>'
    try:
        browser.start()
        assert not browser.verified
        browser._page.route(fixture_url, lambda route: route.fulfill(status=200, content_type="text/html", body=html))
        assert browser.navigate(fixture_url)["url"] == fixture_url
        assert browser.type_label("Draft", "synthetic text")["verified"]
        browser.click_role("button", "Run fixture")
        assert 'button "Done"' in browser.snapshot()["accessibility_tree"]
        browser._page.evaluate("console.error('test password=synthetic-secret')")
        assert "console_errors" not in browser.snapshot()
        details = browser.snapshot(include_console_errors=True, network_idle_timeout_ms=1200)
        assert details["network_idle"] is True
        assert details["console_errors"][-1]["type"] == "error"
        assert "synthetic-secret" not in details["console_errors"][-1]["text"]
        assert browser.screenshot().startswith(b"\x89PNG\r\n\x1a\n")
        browser.scroll(100)
        browser._context.add_cookies([{"name": "fixture", "value": "synthetic", "url": url}])
        assert any(cookie["name"] == "fixture" for cookie in browser._context.cookies())
        blocked(lambda: browser.navigate("https://127.0.0.1/"))
        blocked(lambda: browser.download("https://example.com/tool%2eexe"))
        result = browser.download(url)
        assert 0 < result["bytes"] == (root / result["filename"]).stat().st_size
        browser.close()
        assert browser.verified
        browser.start()
        assert not browser._context.cookies()
        browser.close()
        assert not browser.verified

        profile = root / "profile-a"
        browser.start(profile)
        assert browser.snapshot()["url"] == "about:blank"
        browser._context.add_cookies([{"name": "retained", "value": "synthetic", "url": url, "expires": time() + 3600}])
        browser.close()
        browser.start(root / "profile-b")
        assert not browser._context.cookies()
        browser.close()
        browser.start(profile)
        assert any(cookie["name"] == "retained" for cookie in browser._context.cookies())
        blocked(lambda: browser.navigate("https://127.0.0.1/"))
    finally:
        browser.close()


def verify_native_watchdog(root):
    fixture = "https://example.com/watchdog-fixture"
    initial_files = set(root.iterdir())
    browser = IsolatedBrowser(["example.com"], download_root=root, download_boundary=root,
                              headless=True, channel="chrome")
    html = (
        '<h1 aria-label="Read me">公开文本 Public'
        '<span style="display:none">hidden fixture</span></h1>'
        '<form><button type=button>Private form</button><input type=password value=fixture></form>'
        '<h2>Duplicate</h2><h2>Duplicate</h2>'
        '<h2 aria-label="Long fixture">' + "短" * 170 + '</h2>'
        '<iframe srcdoc="<h2>Frame fixture</h2>"></iframe>'
        '<button onclick="alert(\'fixture alert\')">Show alert</button>'
        '<button onclick="window.answer=confirm(\'fixture confirm\')">Show confirm</button>'
        '<button onclick="window.answer=prompt(\'fixture prompt\')">Show prompt</button>'
        '<button onclick="const a=document.createElement(\'a\');a.href=\'data:text/plain,fixture\';'
        'a.download=\'fixture.txt\';a.click()">Try download</button>'
        '<button onclick="window.onbeforeunload=e=>{e.preventDefault();e.returnValue=\'\'}">Arm unload</button>'
        + ("<p>Fixture text for the full accessibility snapshot.</p>" * 30)
    )
    try:
        browser.start()
        page = browser._page
        page.route(fixture, lambda route: route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html))
        browser.navigate(fixture)
        targeted = {"selector": ("heading", "Read me")}
        assert browser.snapshot(**targeted) == {"text": "公开文本 Public"}
        blocked(lambda: browser.snapshot(selector=("button", "Private form")))
        blocked(lambda: browser.snapshot(selector=("heading", "Duplicate")))
        blocked(lambda: browser.snapshot(selector=("heading", "not present")))
        blocked(lambda: browser.snapshot(selector=("heading", "Frame fixture")))
        long = browser.snapshot(selector=("heading", "Long fixture"))
        assert long == {"text": "短" * 85, "truncated": True}
        for kind in ("alert", "confirm", "prompt"):
            mark = browser.watchdog_mark()
            browser.click_role("button", "Show " + kind)
            assert browser.watchdog_result(mark) == [{"event": "dialog", "kind": kind, "status": "dismissed"}]
            if kind != "alert":
                assert page.evaluate("window.answer") is (False if kind == "confirm" else None)
        mark = browser.watchdog_mark()
        browser.click_role("button", "Try download")
        page.wait_for_timeout(150)
        assert browser.watchdog_result(mark) == [{"event": "download", "status": "blocked"}]
        assert set(root.iterdir()) == initial_files
        browser.click_role("button", "Arm unload")
        mark = browser.watchdog_mark()
        try:
            browser.navigate(fixture)
        except BrowserError:
            pass
        assert {"event": "dialog", "kind": "beforeunload", "status": "dismissed"} in browser.watchdog_result(mark)
        results = [[], []]
        sizes = []
        for index in range(21):
            for mode in (index % 2, 1 - index % 2):
                start = monotonic()
                result = browser.snapshot(**(targeted if mode else {}))
                elapsed = (monotonic() - start) * 1000
                if index:
                    results[mode].append(elapsed)
                elif not mode or len(sizes) == 1:
                    sizes.append(len(json.dumps(result, ensure_ascii=False).encode("utf-8")))
        assert len(sizes) == 2 and sizes[1] < sizes[0]
        print(json.dumps({"snapshot_bytes": sizes, "p50_ms": [round(median(group), 2) for group in results],
                          "p95_ms": [round(sorted(group)[18], 2) for group in results]}))
    finally:
        browser.close()


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        root = Path(folder)
        verify_downloads(root)
        if "--native" in sys.argv:
            verify_native(root)
        if "--watchdog-native" in sys.argv:
            verify_native_watchdog(root)
    print("Isolated browser checks passed.")
