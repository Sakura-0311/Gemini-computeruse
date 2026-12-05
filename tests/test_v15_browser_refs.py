"""Unit coverage for CDP-only compact browser references (Phase 2.1)."""

from types import SimpleNamespace
from unittest import TestCase

from gemini_computer_use.browser import BrowserError, IsolatedBrowser


def _ax(role, name, backend, *, frame=None, ignored=False, value=None):
    node = {
        "role": {"value": role},
        "name": {"value": name},
        "backendDOMNodeId": backend,
        "ignored": ignored,
    }
    if frame:
        node["frameId"] = frame
    if value is not None:
        node["value"] = {"type": "string", "value": value}
    return node


class FakeSession:
    def __init__(self):
        self.calls = []
        self.nodes = [
            _ax("button", "Run", 2),
            _ax("button", "Run", 3),
            _ax("textbox", "Shadow", 5),
            _ax("textbox", "Password", 7),
            _ax("textbox", "Cross", 9, frame="other"),
            _ax("heading", "Title", 11),
        ]
        self.attributes = {5: ["id", "inner"], 7: ["type", "password", "autocomplete", "current-password"]}
        self.values = {}

    def send(self, method, params=None):
        self.calls.append((method, params or {}))
        if method in {"DOM.enable", "Accessibility.enable", "DOM.scrollIntoViewIfNeeded"}:
            return {}
        if method == "DOM.getDocument":
            return {"root": {"nodeId": 1}}
        if method == "Accessibility.getFullAXTree":
            nodes = []
            for node in self.nodes:
                value = self.values.get(node["backendDOMNodeId"])
                nodes.append({**node, **({"value": {"type": "string", "value": value}} if value else {})})
            return {"nodes": nodes}
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "main"}}}
        if method == "DOM.resolveNode":
            backend = params["backendNodeId"]
            if backend == 9:
                raise RuntimeError("Node belongs to a different CDP session.")
            return {"object": {"objectId": f"obj-{backend}"}}
        if method == "DOM.requestNode":
            return {"nodeId": int(params["objectId"].split("-")[1])}
        if method == "DOM.getAttributes":
            return {"attributes": self.attributes.get(params["nodeId"], [])}
        if method == "DOM.describeNode":
            return {"node": {"backendNodeId": int(params["objectId"].split("-")[1])}}
        if method == "DOM.getBoxModel":
            return {"model": {"content": [10, 10, 50, 10, 50, 30, 10, 30]}}
        if method == "Input.insertText":
            self.values[5] = params["text"]
            return {}
        if method == "Input.dispatchMouseEvent":
            return {}
        raise AssertionError(f"Unexpected CDP call: {method}")

    def detach(self):
        self.calls.append(("detach", {}))


def _browser(session):
    browser = IsolatedBrowser(["example.com"])
    page = SimpleNamespace(
        url="https://example.com/fixture",
        main_frame="frame-main",
        is_closed=lambda: False,
    )
    browser._page = page
    browser._context = SimpleNamespace(new_cdp_session=lambda _page: session)
    return browser, page


class SnapshotRefTests(TestCase):
    def test_compact_snapshot_marks_passwords_and_skips_unreachable_frames(self):
        session = FakeSession()
        browser, page = _browser(session)
        state = browser._build_snapshot(page)
        self.assertEqual(state.url, "https://example.com/fixture")
        self.assertEqual(state.unreachable, 1)
        refs = list(state.refs.values())
        self.assertEqual(len(refs), 5)
        self.assertEqual([item.ref for item in refs], [f"e{index}" for index in range(1, 6)])
        self.assertEqual(sum(1 for item in refs if item.role == "button" and item.name == "Run"), 2)
        self.assertTrue(next(item for item in refs if item.name == "Shadow").password is False)
        self.assertTrue(next(item for item in refs if item.name == "Password").password)
        self.assertNotIn("Cross", {item.name for item in refs})

    def test_navigation_or_epoch_change_expires_references(self):
        session = FakeSession()
        browser, page = _browser(session)
        state = browser._build_snapshot(page)
        browser._page_epoch += 1
        with self.assertRaises(BrowserError) as stale:
            browser._resolve_snapshot(state.snapshot_id, page)
        self.assertEqual(stale.exception.code, "browser_snapshot_expired")
        browser._page_epoch -= 1
        page.url = "https://example.com/next"
        with self.assertRaises(BrowserError) as moved:
            browser._resolve_snapshot(state.snapshot_id, page)
        self.assertEqual(moved.exception.code, "browser_snapshot_expired")

    def test_password_reference_is_refused_before_any_input(self):
        session = FakeSession()
        browser, page = _browser(session)
        state = browser._build_snapshot(page)
        password = next(item for item in state.refs.values() if item.password)
        with self.assertRaises(BrowserError) as denied:
            browser.bind_ref(state.snapshot_id, password.ref, "type")
        self.assertEqual(denied.exception.code, "browser_target_protected")
        self.assertFalse(any(method == "Input.insertText" for method, _ in session.calls))

    def test_click_uses_cdp_input_events_without_js_callbacks(self):
        session = FakeSession()
        browser, page = _browser(session)
        state = browser._build_snapshot(page)
        button = next(item for item in state.refs.values() if item.role == "button")
        browser.click_ref(state.snapshot_id, button.ref)
        methods = [method for method, _ in session.calls]
        self.assertEqual(methods.count("Input.dispatchMouseEvent"), 2)
        self.assertNotIn("Runtime.callFunctionOn", methods)
        self.assertNotIn("Runtime.evaluate", methods)
        self.assertNotIn("Input.insertText", methods)

    def test_type_uses_cdp_insert_text_and_reads_back_the_value(self):
        session = FakeSession()
        browser, page = _browser(session)
        state = browser._build_snapshot(page)
        field = next(item for item in state.refs.values() if item.name == "Shadow")
        result = browser.type_ref(state.snapshot_id, field.ref, "MCP-150")
        self.assertTrue(result["verified"])
        methods = [method for method, _ in session.calls]
        self.assertIn("Input.insertText", methods)
        self.assertNotIn("Runtime.callFunctionOn", methods)
