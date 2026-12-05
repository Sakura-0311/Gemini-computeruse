"""Real isolated-Chrome regression for Phase 2.1 short element references."""

from pathlib import Path
from tempfile import TemporaryDirectory

from gemini_computer_use.browser import BrowserError, IsolatedBrowser


_FIRST = "https://example.com/gemini-ref-fixture"
_SECOND = "https://example.com/gemini-ref-second"
_HTML = """<!doctype html><html><body>
<h1>Reference fixture</h1>
<button id="left" onclick="this.textContent='LeftDone'">Run</button>
<button id="right" onclick="this.textContent='RightDone'">Run</button>
<div id="host"></div>
<label for="plain">Plain</label><input id="plain" type="text">
<label for="secret">Password</label><input id="secret" type="password" autocomplete="current-password">
<script>
  const root = document.getElementById('host').attachShadow({mode: 'open'});
  root.innerHTML = '<label for="inner">Shadow</label><input id="inner" type="text">' +
      '<button id="shadow-btn">Go</button>';
</script>
</body></html>"""
_NEXT_HTML = "<!doctype html><html><body><h1>Second page</h1></body></html>"


def blocked(operation):
    try:
        operation()
    except BrowserError:
        return
    raise AssertionError("A protected browser reference operation was accepted.")


def verify_refs(root: Path):
    browser = IsolatedBrowser(["example.com"], download_root=root, download_boundary=root,
                              headless=True, channel="chrome")
    try:
        browser.start()
        browser._page.route(_FIRST, lambda route: route.fulfill(
            status=200, content_type="text/html; charset=utf-8", body=_HTML))
        browser._page.route(_SECOND, lambda route: route.fulfill(
            status=200, content_type="text/html; charset=utf-8", body=_NEXT_HTML))
        browser.navigate(_FIRST)

        snapshot = browser.snapshot()
        snapshot_id = snapshot["snapshot_id"]
        assert snapshot_id and snapshot["elements"], snapshot
        assert "unreachable_elements" in snapshot

        duplicates = [item for item in snapshot["elements"]
                      if item["role"] == "button" and item["name"] == "Run"]
        assert len(duplicates) == 2, snapshot["elements"]
        shadow = [item for item in snapshot["elements"]
                  if item["role"] == "textbox" and item["name"] == "Shadow"]
        assert len(shadow) == 1, snapshot["elements"]
        passwords = [item for item in snapshot["elements"] if item.get("password")]
        assert passwords, snapshot["elements"]

        # Open Shadow DOM form: resolve the short ref and type with CDP-native input.
        ref = shadow[0]["element_ref"]
        binding = browser.bind_ref(snapshot_id, ref, "type")
        typed = browser.type_ref(snapshot_id, ref, "MCP-150", binding=binding)
        browser.release_target(binding)
        assert typed["verified"] is True, typed

        # Duplicate names: the second ref must activate only the second button.
        right_ref = duplicates[1]["element_ref"]
        binding = browser.bind_ref(snapshot_id, right_ref, "click")
        browser.click_ref(snapshot_id, right_ref, binding=binding)
        browser.release_target(binding)
        tree = browser.snapshot()["accessibility_tree"]
        assert "RightDone" in tree and "LeftDone" not in tree, tree

        # Password fields are refused at the lowest reference layer.
        blocked(lambda: browser.bind_ref(snapshot_id, passwords[0]["element_ref"], "type"))

        # Navigation invalidates every reference issued for the previous page.
        browser.navigate(_SECOND)
        blocked(lambda: browser.click_ref(snapshot_id, ref))
        blocked(lambda: browser.type_ref(snapshot_id, ref, "late"))
    finally:
        browser.close()


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        verify_refs(Path(folder))
    print("Isolated browser reference regression passed.")
