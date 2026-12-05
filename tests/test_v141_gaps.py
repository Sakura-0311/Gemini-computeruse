"""v1.4.1 GAP regressions: path boundary, private clipboard, UIA gates, delta tree and OCR reuse."""

import json
import socket
import stat
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from desktop_smoke import Client, FixtureObserver
from p0_rollback_smoke import stage

import gemini_computer_use.clipboard as clipboard
from gemini_computer_use.application_policy import load_registered_apps, remember_application
from gemini_computer_use.desktop import Desktop
from gemini_computer_use.input_devices import ActionRejected
from gemini_computer_use.local_policy import LocalPolicy
from gemini_computer_use.local_tools import WorkspaceFiles
from gemini_computer_use.window_security import uia_target_code


_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


class WorkspaceBoundaryTests(TestCase):
    def test_workspace_write_rejects_a_reparse_point_inside_the_mount(self):
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            mount = root / "write"
            mount.mkdir()
            original_lstat = Path.lstat

            def guarded_lstat(path):
                if path.name == "link.txt":
                    return SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=_REPARSE, st_nlink=1)
                return original_lstat(path)

            desktop = Mock()
            desktop.local_policy.return_value = LocalPolicy("policy_auto", allowed_write_dirs=frozenset({mount}))
            files = WorkspaceFiles(root / "state" / "workspace", desktop, mounts={"test": str(mount)})
            with patch("gemini_computer_use.local_tools._resolved_roots", return_value=(root, [mount], [], [])), \
                    patch.object(Path, "lstat", guarded_lstat):
                with self.assertRaises(ActionRejected):
                    files.write("test", "link.txt", "escaped", "create", "task")


class PrivateClipboardTests(TestCase):
    def test_private_paste_publishes_history_markers_and_restores_the_original(self):
        published = []
        original_formats = {14: b"original clipboard"}

        def prepare(formats, blocks):
            for format_id, data in formats.items():
                blocks[format_id] = data

        def publish(blocks):
            published.append(dict(blocks))
            blocks.clear()

        @contextmanager
        def opened(hwnd, sequence, owner=None):
            yield

        with (
            patch.object(clipboard, "_register", side_effect=[101, 102, 103]),
            patch.object(clipboard, "_create", return_value=99),
            patch.object(clipboard, "_opened", opened),
            patch.object(clipboard, "_open", return_value=True),
            patch.object(clipboard, "_close"),
            patch.object(clipboard, "_snapshot", return_value=dict(original_formats)),
            patch.object(clipboard, "_prepare_formats", prepare),
            patch.object(clipboard, "_empty", return_value=True),
            patch.object(clipboard, "_publish", publish),
            patch.object(clipboard, "_sequence", return_value=7),
            patch.object(clipboard, "_owner", return_value=99),
            patch.object(clipboard, "_free"),
            patch.object(clipboard, "_destroy"),
        ):
            with clipboard.private_paste_clipboard(1, "中文+符号!") as sequence:
                self.assertEqual(sequence, 7)
                self.assertEqual(len(published), 1)
                temporary = published[0]
                for marker in (101, 102, 103):
                    self.assertEqual(temporary[marker], bytes(4))
                self.assertEqual(temporary[clipboard._UNICODE_TEXT], "中文+符号!\0".encode("utf-16-le"))

        self.assertEqual(len(published), 2)
        self.assertEqual(published[1], original_formats)


class UiaTargetGateTests(TestCase):
    def test_self_and_uipi_targets_return_structured_codes(self):
        with patch("gemini_computer_use.window_security.ordinary_user_process", return_value=True):
            self.assertIsNone(uia_target_code(4242, 9999, worker_pid=9998))
            self.assertEqual(uia_target_code(9999, 9999, worker_pid=9998), "SELF_TARGET_BLOCKED")
            self.assertEqual(uia_target_code(9998, 9999, worker_pid=9998), "SELF_TARGET_BLOCKED")
        with patch("gemini_computer_use.window_security.ordinary_user_process", return_value=False):
            self.assertEqual(uia_target_code(4242, 9999), "UIPI_BLOCKED")
        self.assertEqual(uia_target_code(0, 9999), "UIPI_BLOCKED")


class UiaDeltaTests(TestCase):
    def test_delta_reports_added_removed_and_changed(self):
        grant = SimpleNamespace(uia_snapshot=None)
        desktop = SimpleNamespace(_grant=lambda lease: grant)

        def metadata(*elements):
            return {"foreground": True, "accessibility": {"elements": [
                {"runtime_id": list(runtime_id), "name": name, "element_ref": f"e{index + 1}"}
                for index, (runtime_id, name) in enumerate(elements)
            ]}}

        first = metadata(((1,), "A"))
        Desktop.uia_snapshot(desktop, "task", first, None)
        base = first["uia_snapshot"]

        second = metadata(((1,), "A2"), ((2,), "B"))
        Desktop.uia_snapshot(desktop, "task", second, base)
        delta = second["uia_delta"]
        self.assertEqual(delta["status"], "ok")
        self.assertEqual(delta["added"], [[2]])
        self.assertEqual(delta["removed"], [])
        self.assertEqual(delta["changed"], [[1]])
        self.assertEqual(delta["missing"], [])

        third = metadata(((2,), "B"))
        Desktop.uia_snapshot(desktop, "task", third, second["uia_snapshot"])
        self.assertEqual(third["uia_delta"]["removed"], [[1]])


class OcrObservationTests(TestCase):
    def test_reused_observation_reports_zero_capture_and_fast_elapsed(self):
        def ocr_image(observer, image, meta, *, region, cancelled):
            return {"words": [{"text": "MCP-OCR-141"}], "coordinate_space": "screen_physical_pixels"}

        with TemporaryDirectory() as folder, socket.socket() as listener:
            root = Path(folder)
            fixture = FixtureObserver()
            app = fixture.application_identity(fixture.editor)
            preferences = root / "desktop-applications.json"
            revision, _ = load_registered_apps(preferences)
            remember_application(preferences, app, previous_revision=revision)
            (root / "policy.json").write_text(json.dumps({
                "version": 1, "local_approval_mode": "policy_auto", "auto_approve_processes": ["Notepad.exe"],
            }), encoding="utf-8")
            listener.bind(("127.0.0.1", 0))
            listener.listen()

            with (
                patch.object(FixtureObserver, "ocr_image", ocr_image, create=True),
                patch("desktop_smoke.FixtureObserver", return_value=fixture),
                patch("gemini_computer_use.desktop.confirm_application"),
                stage(root, listener) as (state, port),
            ):
                client = Client(port, state.token())
                windows = client.tool("list_windows")["windows"]
                lease = client.tool("select_window", window=windows[0]["window"])["lease"]
                observed = client.tool("observe_window", lease=lease, include_text=False)
                text = next(block["text"] for block in observed["content"] if block.get("type") == "text")
                observation = json.loads(text)["observation"]

                result = client.tool("read_window_ocr", lease=lease, observation=observation)
                if "structuredContent" in result and result["structuredContent"]:
                    payload = result["structuredContent"]
                elif "content" in result:
                    payload = json.loads(result["content"][0]["text"])
                else:
                    payload = result
                self.assertEqual(payload["words"][0]["text"], "MCP-OCR-141")
                self.assertEqual(payload["capture_ms"], 0)
                self.assertLess(payload["elapsed_ms"], 120)
