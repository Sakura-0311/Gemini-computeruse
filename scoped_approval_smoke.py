"""Check P0 L2 expiry, exact scope, session binding, and immediate revocation."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from desktop_smoke import FixtureObserver
from gemini_computer_use.desktop import Desktop
from gemini_computer_use.desktop_auth import DesktopAuthorizationError


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        path = Path(folder) / "policy.json"
        desk = Desktop(FixtureObserver(), Event(), Event(), path)
        desk.transport = "private-client-a"
        current = [100.0]
        with patch("gemini_computer_use.desktop_auth.time.monotonic", side_effect=lambda: current[0]), patch.object(desk, "approve") as approve:
            def authorize(session, scope):
                return desk.authorize_mcp_action(session, "workspace_create", "test", "isolated", "test", scoped_to=scope)

            task = authorize(None, ("file.txt", "a"))
            assert approve.call_count == 1
            current[0] = 399.0
            assert authorize(task, ("file.txt", "a")) == task and approve.call_count == 1
            assert authorize(task, ("file.txt", "b")) == task and approve.call_count == 2
            current[0] = 400.0
            assert authorize(task, ("file.txt", "a")) == task and approve.call_count == 3
            desk.transport = "private-client-b"
            try:
                authorize(task, ("file.txt", "a"))
            except DesktopAuthorizationError:
                pass
            else:
                raise AssertionError("Another client reused a scoped approval.")
            desk.transport = "private-client-a"
            path.write_text(json.dumps({"mode": "session", "minutes": 120, "revision": "revoked"}), encoding="utf-8")
            try:
                authorize(task, ("file.txt", "a"))
            except DesktopAuthorizationError:
                pass
            else:
                raise AssertionError("Revoked scoped approval was accepted.")
            assert approve.call_count == 3
    print("Five-minute scoped approval, exact parameters, transport and revocation passed.")
