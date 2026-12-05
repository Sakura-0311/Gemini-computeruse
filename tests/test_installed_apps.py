from pathlib import Path
import struct
import unittest
from unittest.mock import patch

from gemini_computer_use.installed_apps import (
    InstalledApp, _LINK_HEADER, _link_target, _literal_executable, _safe_identity,
    resolve_installed_app, validate_installed_app,
)


def shell_link(base: str, suffix: str = "", *, flags: int = 0, where: int = 1) -> bytes:
    header = bytearray(76)
    header[:len(_LINK_HEADER)] = _LINK_HEADER
    struct.pack_into("<I", header, 20, flags | 2)
    prefix = base.encode("ascii") + b"\0"
    ending = suffix.encode("ascii") + b"\0"
    offsets = struct.pack("<7I", 28 + len(prefix) + len(ending), 28, where, 0, 28, 0, 28 + len(prefix))
    return bytes(header) + offsets + prefix + ending


class LocalShortcutTests(unittest.TestCase):
    def test_local_exe_path(self):
        self.assertEqual(_link_target(shell_link("C:\\Program Files\\App\\", "app.exe")),
                         Path("C:/Program Files/App/app.exe"))
        full_path = "C:\\Program Files\\App\\app.exe"
        self.assertEqual(_link_target(shell_link(full_path, flags=0x20) + b"/dangerous-argument"),
                         Path(full_path))

    def test_unicode_linkinfo_is_used_when_present(self):
        header = bytearray(76)
        header[:len(_LINK_HEADER)] = _LINK_HEADER
        struct.pack_into("<I", header, 20, 2)
        fallback = b"C:\\App\\foo.exe\0\0"
        path = "C:\\工具\\编辑器.exe"
        unicode_data = path.encode("utf-16-le") + b"\0\0\0\0"
        local_unicode = 36 + len(fallback)
        offsets = struct.pack("<9I", local_unicode + len(unicode_data), 36, 1, 0, 36, 0, local_unicode - 1,
                              local_unicode, local_unicode + len(unicode_data) - 2)
        self.assertEqual(_link_target(bytes(header) + offsets + fallback + unicode_data), Path(path))

    def test_no_network_links_run_as_or_scripts(self):
        for sample in (
            shell_link("C:\\App\\App.exe", where=3),
            shell_link("C:\\App\\App.exe", flags=0x2000),
            shell_link("C:\\App\\App.ps1"),
            shell_link("\\\\share\\folder\\App.exe"),
            shell_link("C:\\App\\App.exe", flags=0x1000),
            shell_link("C:\\App\\App.exe")[:-1],
        ):
            self.assertIsNone(_link_target(sample))

    def test_registered_value_is_a_single_literal_target(self):
        quoted = '"C:\\Program Files\\App\\app.exe"'
        self.assertEqual(_literal_executable(quoted), Path("C:/Program Files/App/app.exe"))
        for invalid in (
            quoted + " --argument", quoted + ' "C:\\other.exe"', "chrome.exe", "http://example.com/abc.exe",
            "\\\\example.com\\app.exe", "C:/App/../other.exe", "C:/App/app.exe:hidden.exe",
            "C:/App/bidi\u202e.exe",
        ):
            self.assertIsNone(_literal_executable(invalid))


class InstalledAppResolutionTests(unittest.TestCase):
    def fake_path_identity(self, path):
        return path, str(path)

    @patch("gemini_computer_use.installed_apps._menu_entries")
    @patch("gemini_computer_use.installed_apps._registry_entries")
    @patch("gemini_computer_use.installed_apps._safe_identity")
    def test_aliases_and_duplicates(self, verify, registry, menu):
        verify.side_effect = self.fake_path_identity
        exe = Path("C:/Installed/Weixin.exe")
        registry.return_value = [("Weixin.exe", exe)]
        menu.return_value = [("微信", exe)]
        for name in ("wechat", "Weixin", "微信"):
            app = resolve_installed_app(name)
            self.assertEqual(app.path, exe)
            self.assertEqual(app.fingerprint, str(exe))
            self.assertIsNone(validate_installed_app(app))

    @patch("gemini_computer_use.installed_apps._menu_entries", return_value=[])
    @patch("gemini_computer_use.installed_apps._registry_entries", return_value=[])
    @patch("gemini_computer_use.installed_apps._safe_identity")
    def test_legacy_system_apps_only_fall_back_to_two_exact_paths(self, verify, registry, menu):
        verify.side_effect = self.fake_path_identity
        self.assertEqual(resolve_installed_app("calculator").path.parts[-2:], ("System32", "calc.exe"))
        self.assertEqual(resolve_installed_app("file explorer").path.name, "explorer.exe")
        with self.assertRaisesRegex(ValueError, "No eligible"):
            resolve_installed_app("other Windows tool")
        self.assertEqual(verify.call_count, 2)

    @patch("gemini_computer_use.installed_apps._menu_entries")
    @patch("gemini_computer_use.installed_apps._registry_entries")
    @patch("gemini_computer_use.installed_apps._safe_identity")
    def test_conflicting_installed_binaries_are_ambiguous(self, verify, registry, menu):
        verify.side_effect = self.fake_path_identity
        registry.return_value = [("chrome.exe", Path("C:/SystemInstall/chrome.exe"))]
        menu.return_value = [("Google Chrome", Path("C:/UserInstall/chrome.exe"))]
        with self.assertRaisesRegex(ValueError, "Several installed apps"):
            resolve_installed_app("chrome")

    @patch("gemini_computer_use.installed_apps._version_identity", return_value=("cmd.exe", "Foo", "Fake GUI"))
    @patch("gemini_computer_use.installed_apps.launch_executable_identity")
    def test_relabelled_launch_host_is_rejected(self, identity, metadata):
        path = Path("C:/Installed/FakeBrowser.exe")
        identity.return_value = str(path), "digest"
        with self.assertRaisesRegex(ValueError, "script hosts"):
            _safe_identity(path)
        for raw in ("cmd", "powershell.exe", "pythonw", "rundll32", "C:/App/FakeBrowser.exe", "chrome --test"):
            with self.assertRaises(ValueError):
                resolve_installed_app(raw)

    @patch("gemini_computer_use.installed_apps._safe_identity")
    def test_changed_fingerprint_requires_a_fresh_selection(self, verify):
        app = InstalledApp("Chrome", Path("C:/Installed/chrome.exe"), "expected")
        verify.return_value = app.path, "other"
        with self.assertRaisesRegex(ValueError, "changed after"):
            validate_installed_app(app)


if __name__ == "__main__":
    unittest.main()
