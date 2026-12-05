from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from gemini_computer_use.adapter_registry import load_adapter_selector
from gemini_computer_use.desktop_auth import window_identity
from gemini_computer_use.explorer_context import _read_shell_window
from gemini_computer_use.input_devices import ActionRejected
from gemini_computer_use.local_tools import WorkspaceFiles, WorkspaceScope, explorer_relative_path
from gemini_computer_use.policy_loader import load_policy


class AdapterContextTests(TestCase):
    def test_explorer_does_not_consult_shell_when_only_a_peer_window_is_active(self):
        window = {"hwnd": 101, "pid": 401, "process_started": 123, "thread_id": 8,
                  "class_name": "CabinetWClass", "process": "explorer.exe"}
        observer = Mock()
        observer.foreground_window.return_value = {**window, "hwnd": 102}
        with patch("gemini_computer_use.explorer_context.WindowsObserver", return_value=observer), \
                patch("gemini_computer_use.explorer_context._read_window", return_value=window), \
                patch("comtypes.client.CreateObject") as create:
            self.assertEqual(_read_shell_window(window_identity(window)), {"status": "window_changed"})
            create.assert_not_called()

    def test_local_registry_matches_exact_identity_and_stays_unchanged(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "adapter_registry.json"
            executable = str(Path(folder) / "fixture.exe")
            digest = "a" * 64
            blob = json.dumps({"version": 1, "profiles": [
                {"executable": executable, "sha256": digest, "window_class": "Fixture",
                 "selectors": {"save": {"name": "Save", "control_type": "Button"}}},
            ]}).encode()
            path.write_bytes(blob)
            for _ in range(2):
                self.assertEqual(load_adapter_selector(path, (executable, digest), "Fixture", "save"),
                                 ("Save", None, "Button"))
            with self.assertRaises(ActionRejected) as stale:
                load_adapter_selector(path, (executable, "b" * 64), "Fixture", "save")
            self.assertEqual(stale.exception.code, "adapter_selector_missing")
            self.assertEqual(path.read_bytes(), blob)
            path.write_bytes(b'{"version":1,"profiles": [')
            with self.assertRaises(ActionRejected) as corrupt:
                load_adapter_selector(path, (executable, digest), "Fixture", "save")
            self.assertEqual(corrupt.exception.code, "adapter_registry_invalid")
            self.assertEqual(path.read_bytes(), b'{"version":1,"profiles": [')

    def test_explorer_context_keeps_only_valid_relative_metadata(self):
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            ro, elsewhere, state = (root / name for name in ("ro", "elsewhere", "state"))
            directory, denied = ro / "display", ro / "display" / "denied.txt"
            for item in (ro, elsewhere, state, directory):
                item.mkdir()
            allowed = directory / "report.txt"
            outside = elsewhere / "private.txt"
            for item in (allowed, outside, denied):
                item.write_text("fixture", encoding="utf-8")
            policy = deepcopy(load_policy())
            policy["filesystem_scope"].update(workspace_root=str(root), mounted_read_only_roots=["ro"],
                                              mounted_read_write_roots=[], hard_deny_paths=["ro/display/denied.txt"])
            desktop = Mock()
            desktop.current.return_value = {"process": "explorer.exe", "class_name": "CabinetWClass"}
            desktop._grant.return_value = SimpleNamespace(desktop_session="fixture")
            files = WorkspaceFiles(state / "workspace", desktop, mounts={"ro": str(ro)})
            provider = {"status": "ok", "path": str(directory), "truncated": False,
                        "selected": [str(allowed), str(outside), str(denied), r"\\server\share\item.txt"]}
            with patch("gemini_computer_use.local_tools.load_policy", return_value=policy), \
                    patch("gemini_computer_use.policy_loader.load_policy", return_value=policy), \
                    patch("gemini_computer_use.explorer_context.read_explorer", return_value=provider) as read:
                result = files.explorer_context("lease", "ro")
                self.assertEqual(result, {"status": "ok", "mount": "ro", "relative_path": "display",
                                          "selected_names": ["report.txt"], "truncated": True})
                self.assertEqual(desktop.authorize_mcp_action.call_args.args[1], "workspace_read")
                provider["path"] = str(elsewhere)
                self.assertEqual(files.explorer_context("lease", "ro"), {"status": "unavailable"})
                provider["path"] = "shell:Downloads"
                self.assertEqual(files.explorer_context("lease", "ro"), {"status": "unavailable"})
                read.return_value = {"status": "ambiguous_tab"}
                self.assertEqual(files.explorer_context("lease", "ro"), {"status": "ambiguous_tab"})

    def test_explorer_rejects_reparse_ancestor_before_resolving(self):
        root = Path(r"C:\Fixture")
        with patch("gemini_computer_use.local_tools._drive_type", return_value=3), \
                patch.object(Path, "lstat", return_value=SimpleNamespace(st_file_attributes=1024)), \
                patch("gemini_computer_use.local_tools.validate_path") as validate:
            with self.assertRaises(ValueError):
                explorer_relative_path(str(root / "redirected" / "entry"), WorkspaceScope(root, ()))
            validate.assert_not_called()
