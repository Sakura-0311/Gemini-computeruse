"""Observe and operate on an authorized Windows window through UI Automation."""

from __future__ import annotations

from _ctypes import COMError
from array import array
import ctypes
import hashlib
from ctypes import wintypes
import os
import time

from .windows import (
    WindowsObservationError,
    WindowsObserver,
    _automation,
    _element_data,
    _foreground,
    _in_window,
    _provider_text,
    _user,
    _validate_ui_limits,
    _winapi,
    _window_identity,
)
from .window_security import uia_target_code


_display_affinity = _winapi(
    _user, "GetWindowDisplayAffinity", wintypes.BOOL, wintypes.HWND, ctypes.POINTER(wintypes.DWORD)
)
_ACTIONS = {
    "expand_collapse": ("UIA_ExpandCollapsePatternId", "IUIAutomationExpandCollapsePattern"),
    "invoke": ("UIA_InvokePatternId", "IUIAutomationInvokePattern"),
    "set_value": ("UIA_ValuePatternId", "IUIAutomationValuePattern"),
    "scroll": ("UIA_ScrollPatternId", "IUIAutomationScrollPattern"),
    "toggle": ("UIA_TogglePatternId", "IUIAutomationTogglePattern"),
}
_WINDOW_FIELDS = ("hwnd", "pid", "process_started", "thread_id", "class_name", "process", "title")
_EXPANSION_WAIT_SECONDS = 0.45
_FOREGROUND_PATTERNS = {
    "TabItem": ("SelectionItem", "Select"),
    "RadioButton": ("SelectionItem", "Select"),
    "ListItem": ("SelectionItem", "Select"),
    "Button": ("Invoke", "Invoke"),
    "MenuItem": ("Invoke", "Invoke"),
    "Hyperlink": ("Invoke", "Invoke"),
    "CheckBox": ("Toggle", "Toggle"),
    "ComboBox": ("ExpandCollapse", "Expand"),
}


def _window(expected: dict) -> dict:
    if (
        not isinstance(expected, dict)
        or not all(expected.get(field) for field in _WINDOW_FIELDS)
        or type(expected["hwnd"]) is not int
        or expected["hwnd"] <= 0
    ):
        raise WindowsObservationError("invalid_window", "A verified target window is required.")
    observer = WindowsObserver()
    current = observer.window_info(expected["hwnd"])
    if current is None or current["minimized"]:
        raise WindowsObservationError("window_unavailable", "The target window is unavailable or minimized.")
    if (
        _window_identity(current) != _window_identity(expected)
        or current["title"] != expected["title"]
        or current["process"] != expected["process"]
    ):
        raise WindowsObservationError("window_changed", "The target window changed.")
    affinity = wintypes.DWORD()
    if _display_affinity(current["hwnd"], ctypes.byref(affinity)) and affinity.value:
        raise WindowsObservationError("sensitive_window", "Windows protects this target window.")
    return current


def _inspect(automation, root, window: dict, max_nodes: int, max_depth: int, *, include_offscreen: bool) -> dict:
    documents = []
    tree, contains_password = WindowsObserver._walk_ui(
        automation, root, window["pid"], max_nodes, max_depth, documents, include_offscreen=include_offscreen,
    )
    document_text, selected_text = None, None
    if documents and not tree["truncated"] and not contains_password:
        try:
            document_text, selected_text = _provider_text(automation, root, documents[0], window)
        except (COMError, OSError):
            pass
    for node in tree["elements"]:
        if node["offscreen"]:
            node.update(name="", automation_id="", runtime_id=[])
    current = _window(window)
    return {
        "window": current,
        **tree,
        "document_text": document_text,
        "selected_text": selected_text,
        "background": _foreground() != current["hwnd"],
    }


def _descriptor(automation, root, element, pid: int, runtime_id: list[int], kind: str) -> dict:
    if not _in_window(automation, root, element, pid):
        raise WindowsObservationError("control_unavailable", "The target control is outside the authorized window.")
    data = _element_data(element, 0)
    if data["runtime_id"] != runtime_id or data["offscreen"] or not data["enabled"]:
        raise WindowsObservationError("control_unavailable", "The target control is unavailable, hidden, or disabled.")
    return {
        "runtime_id": data["runtime_id"],
        "name": data["name"],
        "automation_id": data["automation_id"],
        "control_type": data["control_type"],
        "rect": data["rect"],
        "kind": kind,
    }


def _control(automation, root, uia, pid: int, runtime_id: list[int], kind: str):
    condition = automation.CreatePropertyCondition(uia.UIA_RuntimeIdPropertyId, array("i", runtime_id))
    matches = root.FindAll(uia.TreeScope_Subtree, condition)
    if not matches or matches.Length != 1:
        raise WindowsObservationError("control_unavailable", "Windows could not identify the exact target control.")
    element = matches.GetElement(0)
    descriptor = _descriptor(automation, root, element, pid, runtime_id, kind)
    pattern_id, interface = _ACTIONS[kind]
    raw_pattern = element.GetCurrentPattern(getattr(uia, pattern_id))
    if not raw_pattern:
        raise WindowsObservationError("unsupported_control", "The control does not expose this Windows UI Automation action.")
    pattern = raw_pattern.QueryInterface(getattr(uia, interface))
    if kind == "set_value" and (
        descriptor["control_type"] not in {"Edit", "Document"} or pattern.CurrentIsReadOnly
    ):
        raise WindowsObservationError("unsupported_control", "The control does not expose editable text.")
    if kind == "set_value":
        descriptor.update(_value_state(pattern))
    if kind == "expand_collapse":
        descriptor["state"] = _expansion_state(uia, pattern)
    if kind == "scroll" and not (pattern.CurrentHorizontallyScrollable or pattern.CurrentVerticallyScrollable):
        raise WindowsObservationError("unsupported_control", "The control does not expose a scrollable area.")
    return element, descriptor, pattern


def _foreground_control(automation, root, uia, window, request, *, perform):
    runtime_id = request["runtime_id"]
    condition = automation.CreatePropertyCondition(uia.UIA_RuntimeIdPropertyId, array("i", runtime_id))
    matches = root.FindAll(uia.TreeScope_Subtree, condition)
    if not matches or matches.Length != 1:
        raise WindowsObservationError("control_unavailable", "Windows could not identify the exact target control.")
    element = matches.GetElement(0)
    if not _in_window(automation, root, element, window["pid"], top_level_hwnd=window["hwnd"]):
        raise WindowsObservationError("control_unavailable", "The target control is outside the leased top-level window.")
    descriptor = _descriptor(automation, root, element, window["pid"], runtime_id, "foreground_click")
    binding = _FOREGROUND_PATTERNS.get(descriptor["control_type"])
    pattern = None
    bindings = () if binding is None else (binding,)
    if descriptor["control_type"] == "MenuItem":
        bindings += (("ExpandCollapse", "Expand"),)
    for binding in bindings:
        pattern_name, method = binding
        raw = element.GetCurrentPattern(getattr(uia, f"UIA_{pattern_name}PatternId"))
        if raw:
            pattern = raw.QueryInterface(getattr(uia, f"IUIAutomation{pattern_name}Pattern"))
            break
    descriptor["native"] = pattern is not None
    current = _window(window)
    focus = automation.GetFocusedElement()
    if (_foreground() != window["hwnd"] or current["rect"] != window["rect"]
            or current["dpi"] != window["dpi"] or (focus and focus.CurrentIsPassword)):
        raise WindowsObservationError("control_changed", "Foreground, geometry or protected focus changed.")
    if not perform:
        return descriptor
    if descriptor != request.get("expected"):
        raise WindowsObservationError("control_changed", "The target control changed after approval.")
    if pattern is None:
        raise WindowsObservationError("unsupported_control", "The target no longer exposes the expected action.")
    try:
        getattr(pattern, method)()
    except (COMError, OSError) as error:
        raise WindowsObservationError(
            "action_outcome_unknown", "The control may have received the action. Inspect before repeating it.",
        ) from error
    return {"delivered": True, "method": method}


def _value_state(pattern) -> dict:
    value = pattern.CurrentValue or ""
    # Compare the value across the local approval without returning the old text.
    digest = hashlib.sha256(value.encode("utf-8", errors="surrogatepass")).hexdigest()
    return {"has_value": bool(value), "value_digest": digest}


def _expansion_state(uia, pattern) -> str:
    state = {
        uia.ExpandCollapseState_Collapsed: "collapsed",
        uia.ExpandCollapseState_Expanded: "expanded",
        uia.ExpandCollapseState_PartiallyExpanded: "partially_expanded",
    }.get(pattern.CurrentExpandCollapseState)
    if state is None:
        raise WindowsObservationError("unsupported_control", "The control has no known expandable state.")
    return state


def _arguments(kind: str, args: dict) -> tuple:
    if isinstance(args, dict):
        if kind == "set_value" and args.keys() == {"text"}:
            value = args["text"]
            if isinstance(value, str) and len(value) <= 2048 and "\x00" not in value:
                return (value,)
        elif kind == "scroll" and args.keys() == {"direction", "amount"}:
            if args["direction"] in ("up", "down", "left", "right") and args["amount"] in ("small", "page"):
                return args["direction"], args["amount"]
        elif kind == "expand_collapse" and args.keys() == {"state"}:
            if args["state"] in ("expanded", "collapsed"):
                return (args["state"],)
        elif kind in {"toggle", "invoke"} and not args:
            return ()
    raise WindowsObservationError("invalid_action", "The background action arguments are invalid.")


def _scroll_amounts(uia, pattern, direction: str, amount: str) -> tuple[int, int]:
    horizontal = direction in {"left", "right"}
    if not (pattern.CurrentHorizontallyScrollable if horizontal else pattern.CurrentVerticallyScrollable):
        raise WindowsObservationError("unsupported_control", "The target cannot scroll on the requested axis.")
    if direction in {"up", "left"}:
        step = uia.ScrollAmount_SmallDecrement if amount == "small" else uia.ScrollAmount_LargeDecrement
    else:
        step = uia.ScrollAmount_SmallIncrement if amount == "small" else uia.ScrollAmount_LargeIncrement
    none = uia.ScrollAmount_NoAmount
    return (step, none) if horizontal else (none, step)


def _set_expansion(
    automation, root, uia, window: dict, element, descriptor: dict, pattern, desired: str,
) -> dict:
    before = _foreground()
    changed = descriptor["state"] != desired
    if not changed:
        return {"foreground_changed": False, "changed": False, "state": desired}
    try:
        if desired == "expanded":
            pattern.Expand()
        else:
            pattern.Collapse()
        deadline = time.monotonic() + _EXPANSION_WAIT_SECONDS
        while _expansion_state(uia, pattern) != desired:
            if time.monotonic() >= deadline:
                raise WindowsObservationError("control_changed", "The requested state was not observed.")
            time.sleep(0.025)
        _window(window)
        current = _descriptor(
            automation, root, element, window["pid"], descriptor["runtime_id"], "expand_collapse",
        )
        # Expansion legitimately changes bounds. Verify the control identity,
        # its usable state, and its exact requested state after the provider call.
        if any(current[field] != descriptor[field] for field in ("runtime_id", "name", "automation_id", "control_type")):
            raise WindowsObservationError("control_changed", "The target identity changed.")
        if _expansion_state(uia, pattern) != desired:
            raise WindowsObservationError("control_changed", "The requested state changed again.")
    except (COMError, OSError, WindowsObservationError) as error:
        raise WindowsObservationError(
            "background_action_unknown", "The state change may have reached the app. Inspect the window before retrying.",
        ) from error
    return {"foreground_changed": _foreground() != before, "changed": True, "state": desired}


def _perform(automation, root, uia, window: dict, control: tuple, expected: dict, args: tuple) -> dict:
    element, descriptor, pattern = control
    kind = descriptor["kind"]
    if expected != descriptor:
        raise WindowsObservationError("control_changed", "The target control changed after approval.")
    if kind == "scroll":
        args = _scroll_amounts(uia, pattern, *args)
    current = _descriptor(automation, root, element, window["pid"], descriptor["runtime_id"], kind)
    if kind == "set_value":
        current.update(_value_state(pattern))
    if kind == "expand_collapse":
        current["state"] = _expansion_state(uia, pattern)
    if current != expected:
        raise WindowsObservationError("control_changed", "The target control changed after approval.")
    _window(window)
    if kind == "expand_collapse":
        return _set_expansion(automation, root, uia, window, element, descriptor, pattern, *args)
    before = _foreground()
    try:
        if kind == "invoke":
            pattern.Invoke()
        elif kind == "toggle":
            pattern.Toggle()
        elif kind == "set_value":
            pattern.SetValue(*args)
        elif kind == "scroll":
            pattern.Scroll(*args)
    except (COMError, OSError) as error:
        raise WindowsObservationError(
            "background_action_failed", "Windows could not confirm completion of the target control action."
        ) from error
    return {"foreground_changed": _foreground() != before}


def dispatch(operation: str, request: dict) -> dict:
    """Inspect, describe, or operate on one exact control in the authorized window."""
    foreground = operation in {"foreground_describe", "foreground_click"}
    if (operation not in {"inspect", "describe", "perform"} and not foreground) or not isinstance(request, dict):
        raise WindowsObservationError("invalid_action", "The background operation is invalid.")
    kind = request.get("kind")
    runtime_id = request.get("runtime_id")
    args = ()
    if operation == "inspect":
        max_nodes, max_depth = request.get("max_nodes", 120), request.get("max_depth", 12)
        include_offscreen = request.get("include_offscreen", False)
        _validate_ui_limits(max_nodes, max_depth, include_offscreen)
    else:
        if not foreground and (not isinstance(kind, str) or kind not in _ACTIONS):
            raise WindowsObservationError("invalid_action", "The background action is unsupported.")
        if not isinstance(runtime_id, list) or not 1 <= len(runtime_id) <= 32 or any(
            type(part) is not int or not -(1 << 31) <= part < (1 << 31) for part in runtime_id
        ):
            raise WindowsObservationError("invalid_control", "A valid Windows UI Automation runtime ID is required.")
        if operation == "perform":
            if not isinstance(request.get("expected"), dict):
                raise WindowsObservationError("invalid_control", "A previously verified control is required.")
            args = _arguments(kind, request.get("args"))
    window = _window(request.get("window"))
    denial = uia_target_code(window["pid"], request.get("service_pid", -1), worker_pid=os.getpid())
    if denial:
        raise WindowsObservationError(
            denial, "Windows does not permit UI Automation access to this target process."
        )
    try:
        with _automation(sta=foreground) as automation:
            from comtypes.gen import UIAutomationClient as uia

            # UIA normally moves keyboard focus before Invoke, SetValue, and other patterns.
            automation.AutoSetFocus = False
            root = automation.ElementFromHandle(window["hwnd"])
            if (
                not root
                or root.CurrentNativeWindowHandle != window["hwnd"]
                or root.CurrentProcessId != window["pid"]
                or root.CurrentIsPassword
            ):
                raise WindowsObservationError("window_unavailable", "Windows could not verify the target UI Automation root.")
            if operation == "inspect":
                result = _inspect(automation, root, window, max_nodes, max_depth, include_offscreen=include_offscreen)
            elif foreground:
                result = _foreground_control(automation, root, uia, window, request, perform=operation == "foreground_click")
            else:
                control = _control(automation, root, uia, window["pid"], runtime_id, kind)
                if operation == "describe":
                    _window(window)
                    result = control[1]
                else:
                    result = _perform(automation, root, uia, window, control, request["expected"], args)
                del control
            del root, automation
    except (COMError, ImportError, OSError) as error:
        raise WindowsObservationError("uia_unavailable", "Windows UI Automation could not access the target window.") from error
    return result
