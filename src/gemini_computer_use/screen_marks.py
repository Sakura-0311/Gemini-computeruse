"""Mark controls on a copy of an authorized screenshot."""

from io import BytesIO
from math import ceil, floor

from PIL import Image, ImageDraw, ImageFont


_CONTROLS = {
    "Button", "CheckBox", "ComboBox", "Edit", "Hyperlink", "ListItem", "MenuItem",
    "RadioButton", "Slider", "Spinner", "SplitButton", "TabItem", "TreeItem", "ToggleSwitch",
}
_MAX_MARKS = 24


def _is_effective_control(element: dict) -> bool:
    """True for an on-screen, enabled, non-password control uia_marks would also keep."""
    return (
        not element.get("offscreen") and not element.get("password") and element.get("enabled", True)
        and bool(element.get("runtime_id"))
        and (element.get("control_type") in _CONTROLS or bool(element.get("editable")))
    )


def count_effective_controls(elements) -> int:
    """Count usable interactive controls in a UIA element list.

    Uses the exact same predicate as uia_marks, so a window judged "weak UIA" (see
    windows.weak_uia_window) by this count is judged on the same terms as what the
    visual annotation path would have marked anyway -- the two never disagree about
    what counts as a usable control.
    """
    return sum(1 for element in elements if _is_effective_control(element))


def _capture_rect(rect, metadata, *, physical: bool) -> tuple[int, int, int, int] | None:
    if not isinstance(rect, (list, tuple)) or len(rect) != 4:
        return None
    left, top, right, bottom = rect
    if physical:
        bounds, scale = metadata.get("rect"), metadata.get("pixel_to_screen_scale")
        if not bounds or not scale or min(scale) <= 0:
            return None
        x, y = bounds[:2]
        left, top = (left - x) / scale[0], (top - y) / scale[1]
        right, bottom = (right - x) / scale[0], (bottom - y) / scale[1]
    width, height = metadata["width"], metadata["height"]
    result = max(0, floor(left)), max(0, floor(top)), min(width, ceil(right)), min(height, ceil(bottom))
    if result[2] - result[0] < 3 or result[3] - result[1] < 3:
        return None
    return result


def uia_marks(metadata: dict) -> list[dict]:
    marks = []
    seen = set()
    for element in (metadata.get("accessibility") or {}).get("elements", ()):
        if not _is_effective_control(element):
            continue
        rect = _capture_rect(element.get("rect"), metadata, physical=True)
        if rect is None or rect in seen:
            continue
        seen.add(rect)
        marks.append({"rect": rect, "label": element.get("name") or element.get("automation_id") or "",
                      "runtime_id": element["runtime_id"]})
        if len(marks) == _MAX_MARKS:
            break
    return marks


def ocr_marks(metadata: dict, ocr: dict) -> list[dict]:
    physical = ocr.get("coordinate_space") == "screen_physical_pixels"
    marks = []
    seen = set()
    for word in ocr.get("words", ()):
        rect = _capture_rect(word.get("rect"), metadata, physical=physical)
        if rect is None or rect in seen or not word.get("text"):
            continue
        seen.add(rect)
        marks.append({"rect": rect, "label": word["text"]})
        if len(marks) == _MAX_MARKS:
            break
    return marks


def annotate_capture(data: bytes, metadata: dict, marks: list[dict], source: str) -> tuple[bytes, dict]:
    """Draw numbered boxes in capture pixels, retaining physical coordinates for input."""
    with Image.open(BytesIO(data), formats=["PNG"]) as original, original.convert("RGB") as image:
        width, height = image.size
        if not marks:
            source = "grid"
            columns, rows = min(3, width), min(3, height)
            marks = [
                {"rect": (width * column // columns, height * row // rows,
                          width * (column + 1) // columns, height * (row + 1) // rows)}
                for row in range(rows) for column in range(columns)
            ]
        draw = ImageDraw.Draw(image)
        font = ImageFont.load_default(size=15)
        tags = []
        entries = []
        for index, mark in enumerate(marks, 1):
            left, top, right, bottom = mark["rect"]
            draw.rectangle((left, top, right - 1, bottom - 1), outline="#fbcc35", width=2)
            label = str(index)
            _, _, text_width, text_bottom = draw.textbbox((0, 0), label, font=font)
            tag_width, tag_height = text_width + 6, text_bottom + 5
            anchors = [(left, top - tag_height), (left, top), (right - tag_width, top), (left, bottom)]
            for x, y in anchors:
                label_x = max(0, min(x, width - tag_width))
                label_y = max(0, min(y, height - tag_height))
                tag = (label_x, label_y, label_x + tag_width - 1, label_y + tag_height - 1)
                if not any(tag[0] <= old[2] and tag[2] >= old[0] and tag[1] <= old[3] and tag[3] >= old[1]
                           for old, _ in tags):
                    break
            tags.append((tag, label))
            item = {**mark, "id": index}
            if metadata.get("input_ready") and metadata.get("pixel_to_screen_scale") and metadata.get("rect"):
                x0, y0, x1, y1 = metadata["rect"]
                sx, sy = metadata["pixel_to_screen_scale"]
                item["screen_point"] = [
                    min(x1 - 1, x0 + round((left + right) * sx / 2)),
                    min(y1 - 1, y0 + round((top + bottom) * sy / 2)),
                ]
            entries.append(item)
        for tag, label in tags:
            draw.rectangle(tag, fill="#121820")
            draw.text((tag[0] + 3, tag[1] + 1), label, fill="white", font=font)
        with BytesIO() as output:
            image.save(output, "PNG", compress_level=3)
            return output.getvalue(), {"source": source, "coordinate_space": "capture_pixels", "items": entries}
