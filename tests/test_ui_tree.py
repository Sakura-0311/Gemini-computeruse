import unittest
from types import SimpleNamespace
from unittest.mock import patch

from gemini_computer_use.windows import WindowsObservationError, WindowsObserver, _in_window, _validate_ui_limits


class Element:
    CurrentProcessId = 17
    CurrentControlType = 50000
    CurrentAutomationId = ""
    CurrentBoundingRectangle = SimpleNamespace(left=1, top=2, right=10, bottom=12)
    CurrentIsEnabled = True
    CurrentHasKeyboardFocus = False

    def __init__(self, name, *children, offscreen=False, password=False, document=False):
        self.name = name
        self.CurrentIsOffscreen = offscreen
        self.CurrentIsPassword = password
        if document:
            self.CurrentControlType = 50030
        self.first_child = children[0] if children else None
        self.next_sibling = None
        for left, right in zip(children, children[1:]):
            left.next_sibling = right

    @property
    def CurrentName(self):
        return self.name

    def GetRuntimeId(self):
        return [len(self.name)]


class OffscreenElement(Element):
    @property
    def CurrentName(self):
        raise AssertionError("Filtering must skip expensive offscreen metadata")


def automation_for(root):
    return SimpleNamespace(
        ControlViewWalker=SimpleNamespace(
            GetFirstChildElement=lambda item: item.first_child,
            GetNextSiblingElement=lambda item: item.next_sibling,
        ),
        CompareElements=lambda left, right: left is right,
        ElementFromHandle=lambda hwnd: root,
    )


class UiTreeTests(unittest.TestCase):
    def test_exact_match_ancestry_stays_inside_the_leased_top_level_and_process(self):
        root = SimpleNamespace(CurrentProcessId=17, CurrentIsPassword=False, CurrentNativeWindowHandle=100)
        child = SimpleNamespace(CurrentProcessId=17, CurrentIsPassword=False, CurrentNativeWindowHandle=101, parent=root)
        popup = SimpleNamespace(CurrentProcessId=17, CurrentIsPassword=False, CurrentNativeWindowHandle=200, parent=root)
        virtual_child = SimpleNamespace(CurrentProcessId=17, CurrentIsPassword=False, CurrentNativeWindowHandle=0, parent=popup)
        foreign = SimpleNamespace(CurrentProcessId=42, CurrentIsPassword=False, CurrentNativeWindowHandle=102, parent=root)
        protected = SimpleNamespace(CurrentProcessId=17, CurrentIsPassword=True, CurrentNativeWindowHandle=101, parent=root)
        automation = SimpleNamespace(
            RawViewWalker=SimpleNamespace(GetParentElement=lambda element: element.parent),
            CompareElements=lambda left, right: left is right,
        )
        with patch("gemini_computer_use.windows._ancestor", side_effect=lambda hwnd, _: 100 if hwnd < 200 else hwnd):
            self.assertTrue(_in_window(automation, root, child, 17, top_level_hwnd=100))
            for outside in (popup, virtual_child, foreign, protected):
                with self.subTest(outside=outside):
                    self.assertFalse(_in_window(automation, root, outside, 17, top_level_hwnd=100))
            nested = child
            for _ in range(32):
                nested = SimpleNamespace(CurrentProcessId=17, CurrentIsPassword=False,
                                         CurrentNativeWindowHandle=0, parent=nested)
            self.assertIsNone(_in_window(automation, root, nested, 17, top_level_hwnd=100))

    def test_filter_retains_visible_descendant_and_original_depth(self):
        hidden = OffscreenElement("hidden", Element("visible child"), offscreen=True)
        root = Element("root", hidden, Element("visible sibling"))
        result, password = WindowsObserver._walk_ui(automation_for(root), root, 17, 30, 3)
        self.assertFalse(password)
        self.assertFalse(result["truncated"])
        self.assertEqual(
            [(node["name"], node["depth"], node["parent_index"]) for node in result["elements"]],
            [("root", 0, None), ("visible sibling", 1, 0), ("visible child", 2, 0)],
        )

    def test_max_depth_applies_before_descending_through_a_hidden_container(self):
        root = Element("root", Element("hidden", Element("child"), offscreen=True))
        result, _ = WindowsObserver._walk_ui(automation_for(root), root, 17, 40, 1)
        self.assertTrue(result["truncated"])
        self.assertEqual([node["name"] for node in result["elements"]], ["root"])
        result, _ = WindowsObserver._walk_ui(automation_for(root), root, 17, 40, 2, include_offscreen=True)
        self.assertEqual([node["name"] for node in result["elements"]], ["root", "hidden", "child"])
        self.assertTrue(result["elements"][1]["offscreen"])
        self.assertFalse(result["truncated"])

    def test_depth_or_a_hidden_password_prevents_document_text(self):
        protected = OffscreenElement("password", Element("protected descendant"), offscreen=True, password=True)
        document = Element("document", protected, document=True)
        root = Element("root", document)
        observer = WindowsObserver()
        with (
            patch("gemini_computer_use.windows._scoped_focus", return_value=document),
            patch("gemini_computer_use.windows._focus_metadata",
                  return_value={"password": False, "offscreen": False}),
            patch("gemini_computer_use.windows._provider_text") as read,
        ):
            for depth, truncated in [(1, True), (3, False)]:
                with self.subTest(depth=depth):
                    state = observer._inspect_state_ui(automation_for(root), {"hwnd": 1, "pid": 17}, 40, depth)
                    self.assertEqual(state["truncated"], truncated)
                    self.assertIsNone(state["document_text"])
                    self.assertIsNone(state["selected_text"])
                    self.assertEqual([node["name"] for node in state["elements"]], ["root", "document"])
            read.assert_not_called()

    def test_mcp_depth_range_is_accepted_and_bounds_are_strict(self):
        _validate_ui_limits(10, 0)
        _validate_ui_limits(300, 18, True)
        for value in ((True, 0, False), (300, True, False), (301, 12, False), (10, 19, False), (10, 0, 1)):
            with self.subTest(value=value), self.assertRaises(WindowsObservationError):
                _validate_ui_limits(*value)
