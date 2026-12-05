"""Build scoped Windows input batches without using the clipboard."""

import ctypes as ct
from ctypes import wintypes as wt
from dataclasses import dataclass

from .foreground_guard import ForegroundGuard, input_target
from .phase_timing import timed


class ActionRejected(RuntimeError):
    """A policy or input safety check rejected an operation."""

    def __init__(self, message: str, *, code: str | None = None, outcome_unknown: bool = False):
        super().__init__(message)
        self.code = code
        self.outcome_unknown = outcome_unknown


class MouseInput(ct.Structure):
    _fields_ = [
        ("dx", wt.LONG), ("dy", wt.LONG), ("data", wt.DWORD),
        ("flags", wt.DWORD), ("time", wt.DWORD), ("extra", ct.c_size_t),
    ]


class KeyInput(ct.Structure):
    _fields_ = [
        ("key", wt.WORD), ("scan", wt.WORD), ("flags", wt.DWORD),
        ("time", wt.DWORD), ("extra", ct.c_size_t),
    ]


class InputData(ct.Union):
    _fields_ = [("mouse", MouseInput), ("key", KeyInput)]


class Input(ct.Structure):
    _fields_ = [("type", wt.DWORD), ("data", InputData)]


user32 = ct.WinDLL("user32", use_last_error=True)
user32.GetAsyncKeyState.argtypes = [ct.c_int]
user32.GetAsyncKeyState.restype = wt.SHORT
user32.SetPhysicalCursorPos.argtypes = [ct.c_int, ct.c_int]
user32.SetPhysicalCursorPos.restype = wt.BOOL
user32.ShowWindowAsync.argtypes = [wt.HWND, ct.c_int]
user32.ShowWindowAsync.restype = wt.BOOL
user32.SendInput.argtypes = [wt.UINT, ct.POINTER(Input), ct.c_int]
user32.SendInput.restype = wt.UINT

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
KEY_EXTENDED = 0x0001
KEY_UP = 0x0002
KEY_UNICODE = 0x0004
MOUSE_MOVE = 0x0001
MOUSE_WHEEL = 0x0800
MOUSE_HWHEEL = 0x1000
MOUSE_MOVE_NOCOALESCE = 0x2000
MOUSE_VIRTUAL_DESKTOP = 0x4000
MOUSE_ABSOLUTE = 0x8000
WHEEL_DELTA = 120

MOUSE_BUTTONS = {
    "left": (0x0002, 0x0004),
    "right": (0x0008, 0x0010),
    "middle": (0x0020, 0x0040),
}
NUMPAD_KEYS = {
    **{f"numpad_{digit}": 0x60 + digit for digit in range(10)},
    "numpad_multiply": 0x6A, "numpad_add": 0x6B, "numpad_subtract": 0x6D,
    "numpad_decimal": 0x6E, "numpad_divide": 0x6F, "numpad_enter": 0x0D,
}
PUNCTUATION_KEYS = {"comma": 0xBC, "period": 0xBE, "slash": 0xBF, "minus": 0xBD, "equal": 0xBB}
KEYS = {
    "tab": 0x09, "enter": 0x0D, "escape": 0x1B, "backspace": 0x08,
    "space": 0x20, "page_up": 0x21, "page_down": 0x22, "end": 0x23, "home": 0x24,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28, "delete": 0x2E,
    **NUMPAD_KEYS, **PUNCTUATION_KEYS,
}
EXTENDED_KEYS = {
    "page_up", "page_down", "end", "home", "left", "up", "right", "down", "delete", "numpad_divide", "numpad_enter",
}
MODIFIER_KEYS = {"ctrl": 0xA2, "shift": 0xA0}
KEY_ALIASES = {
    "control": "ctrl", "control_l": "ctrl", "control_r": "ctrl", "ctrl_l": "ctrl", "ctrl_r": "ctrl",
    "shift_l": "shift", "shift_r": "shift", "return": "enter", "esc": "escape",
    "pageup": "page_up", "pagedown": "page_down", "prior": "page_up", "next": "page_down",
    **{name.replace("numpad_", "kp_"): name for name in NUMPAD_KEYS},
}
SHIFTED_PUNCTUATION = {"less": "comma", "greater": "period", "question": "slash", "underscore": "minus", "plus": "equal"}
SELECTION_KEYS = {"left", "right", "up", "down", "home", "end", "page_up", "page_down"}
DOCUMENT_MOVEMENT_KEYS = {"left", "right", "home", "end"}
SHORTCUTS = {
    ("shift",): SELECTION_KEYS | {"tab"} | PUNCTUATION_KEYS.keys(),
    ("ctrl",): DOCUMENT_MOVEMENT_KEYS | {"a", "f", "s", "y", "z", "backspace", "delete"},
    ("ctrl", "shift"): DOCUMENT_MOVEMENT_KEYS | {"z"},
}
BROWSER_SHORTCUTS = {
    ("ctrl",): {"l", "r", "t", "w", "tab", "page_up", "page_down"},
    ("ctrl", "shift"): {"tab"},
}
PHYSICAL_INPUTS = {
    0x01, 0x02, 0x04, 0x05, 0x06,  # mouse buttons
    0x10, 0x11, 0x12, 0x5B, 0x5C,  # Shift, Ctrl, Alt, Windows
}


def mouse_event(flags: int, data: int = 0) -> Input:
    return _mouse_input(flags, data=data)


def _mouse_input(flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> Input:
    return Input(INPUT_MOUSE, InputData(mouse=MouseInput(dx, dy, data & 0xFFFFFFFF, flags, 0, 0)))


def key_event(key: int, scan: int, flags: int) -> Input:
    return Input(INPUT_KEYBOARD, InputData(key=KeyInput(key, scan, flags, 0, 0)))


def _inject(events: list[Input]) -> int:
    inputs = (Input * len(events))(*events)
    return user32.SendInput(len(inputs), inputs, ct.sizeof(Input))


def _releases_for(delivered: list[Input]) -> list[Input]:
    pending = {}
    for event in delivered:
        if event.type == INPUT_KEYBOARD:
            key = event.data.key
            identity = (INPUT_KEYBOARD, key.key, key.scan, key.flags & ~KEY_UP)
            if key.flags & KEY_UP:
                pending.pop(identity, None)
            else:
                pending[identity] = key_event(key.key, key.scan, key.flags | KEY_UP)
        elif event.type == INPUT_MOUSE:
            for down, up in MOUSE_BUTTONS.values():
                identity = (INPUT_MOUSE, down)
                if event.data.mouse.flags & down:
                    pending[identity] = mouse_event(up)
                if event.data.mouse.flags & up:
                    pending.pop(identity, None)
    return list(reversed(pending.values()))


@timed("action_ms")
def send_input(events: list[Input]) -> None:
    if not events:
        raise ActionRejected("The input operation produced no events.")
    injected_keys = {
        event.data.key.key for event in events
        if event.type == INPUT_KEYBOARD and event.data.key.key
    }
    if any(user32.GetAsyncKeyState(key) & 0x8000 for key in PHYSICAL_INPUTS | injected_keys):
        raise ActionRejected("Release the keys and mouse buttons before retrying.", code="physical_input_active")
    target = input_target.get()
    if target is None:
        delivered = _inject(events)
        if delivered != len(events):
            _release_delivered(events[:delivered])
            if not delivered:
                raise ActionRejected("Windows did not deliver any of the requested input.", code="input_not_delivered")
            raise ActionRejected(
                "Windows delivered only part of the input. Observe the window before retrying.",
                code="input_outcome_unknown", outcome_unknown=True,
            )
        return

    delivered = 0
    try:
        with ForegroundGuard(target.rect) as guard:
            batches = _guarded_batches(events, target.chunk)
            for index, batch in enumerate(batches):
                _guard_ready(guard, delivered)
                target.validate()
                _guard_ready(guard, delivered)
                physical_keys = PHYSICAL_INPUTS - {1} if target.chunk == "drag" and delivered else PHYSICAL_INPUTS
                if any(user32.GetAsyncKeyState(key) & 0x8000 for key in physical_keys):
                    raise ActionRejected("Local input interrupted this action.", code="user_takeover",
                                         outcome_unknown=bool(delivered))
                accepted = _inject(batch) if target.commit is None else target.commit(lambda: _inject(batch))
                delivered += accepted
                if accepted != len(batch):
                    raise ActionRejected("Windows did not deliver a complete input batch.",
                                         code="input_outcome_unknown" if delivered else "input_not_delivered",
                                         outcome_unknown=bool(delivered))
                if index + 1 < len(batches):
                    guard.interrupted.wait(0.004)
                if guard.interrupted.is_set():
                    _guard_ready(guard, delivered)
    except Exception as error:
        if delivered:
            _release_delivered(events[:delivered])
            if isinstance(error, ActionRejected) and error.outcome_unknown:
                raise
            raise ActionRejected("The input was interrupted after it started. Observe the window first.",
                                 code="input_outcome_unknown", outcome_unknown=True) from error
        if isinstance(error, OSError):
            raise ActionRejected("The local foreground guard is unavailable. No input was sent.",
                                 code="foreground_guard_unavailable") from error
        raise


def _guard_ready(guard, delivered: int) -> None:
    if guard.interrupted.is_set():
        raise ActionRejected("The local user took over foreground input.", code="user_takeover",
                             outcome_unknown=bool(delivered))
    if not guard.healthy:
        raise OSError("The foreground guard stopped.")


def _release_delivered(delivered: list[Input]) -> None:
    releases = _releases_for(delivered)
    if releases:
        cleaned = _inject(releases)
        if cleaned < len(releases):
            _inject(releases[cleaned:])


def _guarded_batches(events: list[Input], mode: str | None) -> list[list[Input]]:
    if mode == "drag":
        return [events[index:index + 4] for index in range(0, len(events), 4)]
    if mode != "text":
        return [events]
    batches = []
    start = 0
    for index, event in enumerate(events):
        key = event.data.key
        if (index + 1 - start >= 16 and key.flags & KEY_UP
                and not (key.flags & KEY_UNICODE and 0xD800 <= key.scan <= 0xDBFF)):
            batches.append(events[start:index + 1])
            start = index + 1
    if start < len(events):
        batches.append(events[start:])
    return batches


def button_events(button: str, count: int = 1) -> list[Input]:
    if button not in MOUSE_BUTTONS or type(count) is not int or count not in {1, 2}:
        raise ActionRejected("Choose left, right, or middle mouse button and one or two clicks.")
    down, up = MOUSE_BUTTONS[button]
    return [mouse_event(flag) for _ in range(count) for flag in (down, up)]


def scroll_events(horizontal_steps: int = 0, vertical_steps: int = 0) -> list[Input]:
    steps = (horizontal_steps, vertical_steps)
    if any(type(value) is not int or abs(value) > 30 for value in steps) or not any(steps):
        raise ActionRejected("Choose a nonzero wheel movement within 30 steps on either axis.")
    return [
        mouse_event(flag, value * WHEEL_DELTA)
        for flag, value in zip((MOUSE_HWHEEL, MOUSE_WHEEL), steps) if value
    ]


def _key_pair(key: int, flags: int = 0) -> list[Input]:
    return [key_event(key, 0, flags), key_event(key, 0, flags | KEY_UP)]


def text_events(text: str) -> list[Input]:
    """Convert literal text to Unicode input and LF to an explicit Enter pair."""
    text = text.replace("\r\n", "\n")
    if not text or any(character != "\n" and not character.isprintable() for character in text):
        raise ActionRejected("Provide printable text with optional line breaks.")
    events = []
    for character in text:
        if character == "\n":
            events.extend(_key_pair(KEYS["enter"]))
            continue
        encoded = character.encode("utf-16-le")
        for position in range(0, len(encoded), 2):
            unit = int.from_bytes(encoded[position:position + 2], "little")
            events.extend((key_event(0, unit, KEY_UNICODE), key_event(0, unit, KEY_UNICODE | KEY_UP)))
    return events


@dataclass(frozen=True)
class KeyChord:
    main: str
    modifiers: tuple[str, ...]

    @property
    def name(self) -> str:
        return "+".join((*self.modifiers, self.main))

    @property
    def needs_entry_target(self) -> bool:
        return self.main in NUMPAD_KEYS or self.main in PUNCTUATION_KEYS


def parse_key(value: str) -> KeyChord:
    names = [part.strip().lower().replace(" ", "_") for part in value.split("+")]
    names = [KEY_ALIASES.get(part, part) for part in names]
    main, modifiers = names[-1], names[:-1]
    if len(set(modifiers)) != len(modifiers) or any(part not in MODIFIER_KEYS for part in modifiers):
        raise ActionRejected("This key combination is outside the allowed application shortcuts.")
    if main in SHIFTED_PUNCTUATION:
        if modifiers and modifiers != ["shift"]:
            raise ActionRejected("Use one supported punctuation key without a command modifier.")
        main, modifiers = SHIFTED_PUNCTUATION[main], ["shift"]
    return KeyChord(main, tuple(sorted(modifiers)))


def key_sequence(key_or_chord: str | KeyChord, *, browser: bool = False, approved_paste: bool = False) -> list[Input]:
    chord = parse_key(key_or_chord) if isinstance(key_or_chord, str) else key_or_chord
    main, modifiers = chord.main, chord.modifiers
    if not modifiers:
        if main not in KEYS:
            raise ActionRejected("Choose one supported navigation key or application shortcut.")
        return _key_pair(KEYS[main], KEY_EXTENDED if main in EXTENDED_KEYS else 0)
    allowed = main in SHORTCUTS.get(modifiers, set())
    allowed = allowed or (approved_paste and main == "v" and modifiers == ("ctrl",))
    if not allowed and not (browser and main in BROWSER_SHORTCUTS.get(modifiers, set())):
        raise ActionRejected("This key combination is outside the allowed application shortcuts.")
    key = KEYS[main] if main in KEYS else ord(main.upper())
    flags = KEY_EXTENDED if main in EXTENDED_KEYS else 0
    return [
        *(key_event(MODIFIER_KEYS[modifier], 0, 0) for modifier in modifiers),
        *_key_pair(key, flags),
        *(key_event(MODIFIER_KEYS[modifier], 0, KEY_UP) for modifier in reversed(modifiers)),
    ]


def _normalize_coordinate(position: int, first: int, end: int) -> int:
    size = end - first
    offset = position - first
    if not 0 <= offset < size:
        raise ActionRejected("The drag path leaves the physical virtual desktop.")
    if offset == 0:
        return 0
    if offset == size - 1:
        return 65535
    return (offset * 65536 + 32768) // size


def drag_events(points: list[tuple[int, int]], virtual_rect: list[int]) -> list[Input]:
    if not 2 <= len(points) <= 512 or all(point == points[0] for point in points):
        raise ActionRejected("Choose a drag path with two to 512 points and visible movement.")
    left, top, right, bottom = virtual_rect
    flags = MOUSE_MOVE | MOUSE_MOVE_NOCOALESCE | MOUSE_ABSOLUTE | MOUSE_VIRTUAL_DESKTOP
    moves = [
        _mouse_input(flags, _normalize_coordinate(x, left, right), _normalize_coordinate(y, top, bottom))
        for x, y in points
    ]
    down, up = button_events("left")
    return [moves[0], down, *moves[1:], up]
