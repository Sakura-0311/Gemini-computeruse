"""Exercise approval decisions and Win32 command validation without opening a dialog."""

import struct
import unittest
from unittest.mock import Mock, patch

from gemini_computer_use import approval


class ApplicationApprovalTests(unittest.TestCase):
    def test_stop_shortcut_defaults_to_daily_f11_and_can_select_full_access_escape(self):
        daily = approval.StopHotkey(lambda: None)
        full_access = approval.StopHotkey(
            lambda: None, modifiers=0x4000, virtual_key=0x1B,
            label=approval.FULL_ACCESS_STOP_HOTKEY_LABEL,
        )
        self.assertEqual((daily._modifiers, daily._virtual_key, daily.label),
                         (0x4003, 0x7A, "Ctrl+Alt+F11"))
        self.assertEqual((full_access._modifiers, full_access._virtual_key, full_access.label),
                         (0x4000, 0x1B, "Esc"))

    def test_approval_result_never_remembers_without_the_option(self):
        with patch.object(approval, "_show_confirmation", return_value=approval._REMEMBER):
            self.assertEqual(approval.confirm_application("打开应用", "应用", "详情", "L2"), "remember")
            self.assertEqual(
                approval.confirm_application("打开应用", "应用", "详情", "L2", allow_remember=False), "deny"
            )
            self.assertFalse(approval.confirm("打开应用", "应用", "详情", "L2"))

    def test_expired_or_cancelled_results_are_denied(self):
        with patch.object(approval, "_show_confirmation", return_value=approval._REMEMBER), \
                patch.object(approval.time, "monotonic", side_effect=(0, 26)):
            self.assertEqual(approval.confirm_application("打开应用", "应用", "详情", "L2"), "deny")
        with patch.object(approval, "_show_confirmation", return_value=approval._APPROVE):
            self.assertEqual(
                approval.confirm_application("打开应用", "应用", "详情", "L2", cancelled=lambda: True), "deny"
            )

    def test_default_tab_stop_is_the_refusal_button(self):
        for remember in (False, True):
            with self.subTest(remember=remember):
                template = approval._dialog_template("fixture", application=True, allow_remember=remember)
                refuse = (0x50010001).to_bytes(4, "little")
                affirmative = (0x50010000).to_bytes(4, "little")
                refusal_offset = template.index(refuse)
                self.assertLess(refusal_offset, template.index(affirmative))
                self.assertEqual(struct.unpack_from("<H", template, refusal_offset + 16)[0], approval._CANCEL)
                self.assertEqual("始终允许此应用".encode("utf-16-le") in template, remember)

    def test_native_commands_require_the_exact_button_and_foreground(self):
        for allowed, foreground, source, event, result in (
            (True, 200, 303, approval._REMEMBER, approval._REMEMBER),
            (True, 100, 303, approval._REMEMBER, approval._CANCEL),
            (True, 200, 302, approval._REMEMBER, approval._CANCEL),
            (True, 200, 0, approval._REMEMBER, approval._CANCEL),
            (False, 200, 303, approval._REMEMBER, approval._CANCEL),
            (True, 200, 304, approval._APPROVE, approval._APPROVE),
            (True, 200, 0, approval._CANCEL, approval._CANCEL),
        ):
            with self.subTest(allowed=allowed, foreground=foreground, source=source, event=event):
                native = Mock()
                native.GetForegroundWindow.side_effect = (100, foreground)
                native.GetDlgItem.side_effect = lambda _, control: {
                    approval._REMEMBER: 303, approval._APPROVE: 304,
                }[control]
                native.EndDialog.return_value = 1

                def dialog(_, template, owner, callback, parameter):
                    callback(200, approval._WM_COMMAND, event, source)
                    if not native.EndDialog.called:
                        callback(200, approval._WM_CLOSE, 0, 0)
                    return native.EndDialog.call_args.args[1]

                native.DialogBoxIndirectParamW.side_effect = dialog
                with patch.object(approval.ctypes, "WinDLL", return_value=native):
                    selected = approval._show_confirmation("fixture", float("inf"), None,
                                                           application=True, allow_remember=allowed)
                self.assertEqual(selected, result)
