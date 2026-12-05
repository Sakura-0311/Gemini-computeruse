"""Local-region frame-difference check for low-confidence visual or weak-UIA actions.

Used only on the fallback path when a target window's UI Automation surface is too
sparse to trust a native control identity (see windows.weak_uia_window) and input
was delivered through a visual mark, OCR word location, or grid cell instead of a
verified UIA runtime ID. It never runs on the standard, UIA-verified click path for
a healthy window -- adding it there would slow down the common case for no benefit,
since a healthy window's control-identity check (desktop.py's same_point_target) is
already a stronger signal than a pixel difference.

A caller must treat a negative result (no visible change) only as "the effect could
not be confirmed", never as proof the action failed -- and must treat a positive
result only as "something moved", never as proof the intended action succeeded. The
only safe conclusion from a negative result is: take a fresh read-only observation
before deciding what to do next, and never blindly repeat a write or delete action
on the strength of this check alone.
"""

from io import BytesIO

from PIL import Image, ImageChops


DEFAULT_MARGIN_RATIO = 0.5
DEFAULT_DIFF_THRESHOLD = 24
DEFAULT_CHANGED_PIXEL_RATIO = 0.02
_MIN_ROI_EDGE = 8
_DEFAULT_POINT_HALF_EDGE = 24


def expand_roi(
    rect: tuple[int, int, int, int], bounds: tuple[int, int], *, margin_ratio: float = DEFAULT_MARGIN_RATIO,
) -> tuple[int, int, int, int]:
    """Expand a target rectangle by margin_ratio on each side, clamped to the capture bounds.

    Used when the acted-on target has a known rectangle (a visual mark or OCR word
    box) rather than a single point. The margin keeps the check local -- the point
    of a region check is to ignore unrelated changes elsewhere on screen -- while
    still catching an update that spills slightly outside the original control
    bounds (a dropdown opening below a combo box, for instance).
    """
    left, top, right, bottom = rect
    width_margin = max(1, round((right - left) * margin_ratio))
    height_margin = max(1, round((bottom - top) * margin_ratio))
    max_x, max_y = bounds
    expanded = (
        max(0, left - width_margin), max(0, top - height_margin),
        min(max_x, right + width_margin), min(max_y, bottom + height_margin),
    )
    if expanded[2] - expanded[0] < _MIN_ROI_EDGE or expanded[3] - expanded[1] < _MIN_ROI_EDGE:
        return point_roi((left + right) // 2, (top + bottom) // 2, bounds, half_edge=_MIN_ROI_EDGE // 2)
    return expanded


def point_roi(
    x: int, y: int, bounds: tuple[int, int], *, half_edge: int = _DEFAULT_POINT_HALF_EDGE,
) -> tuple[int, int, int, int]:
    """Build a small ROI centered on a single screen point, for a pixel-coordinate click."""
    max_x, max_y = bounds
    return (
        max(0, x - half_edge), max(0, y - half_edge),
        min(max_x, x + half_edge), min(max_y, y + half_edge),
    )


def roi_changed(
    before_png: bytes, after_png: bytes, roi: tuple[int, int, int, int], *,
    diff_threshold: int = DEFAULT_DIFF_THRESHOLD, changed_pixel_ratio: float = DEFAULT_CHANGED_PIXEL_RATIO,
) -> bool:
    """Return True if the two captures differ meaningfully inside roi, False otherwise.

    Both captures should be taken against the same window geometry; a size mismatch
    or a degenerate ROI is treated as "changed" (never silently claim "no change"
    without ever having looked at comparable pixels).
    """
    left, top, right, bottom = roi
    if right <= left or bottom <= top:
        return True
    with Image.open(BytesIO(before_png)) as before_image, Image.open(BytesIO(after_png)) as after_image:
        if before_image.size != after_image.size:
            return True
        with before_image.convert("L") as before_gray, after_image.convert("L") as after_gray:
            with before_gray.crop(roi) as before_crop, after_gray.crop(roi) as after_crop:
                with ImageChops.difference(before_crop, after_crop) as diff:
                    histogram = diff.histogram()
    total_pixels = (right - left) * (bottom - top)
    if total_pixels <= 0:
        return True
    changed_pixels = sum(count for level, count in enumerate(histogram) if level > diff_threshold)
    return (changed_pixels / total_pixels) >= changed_pixel_ratio


def no_visual_change(
    before_png: bytes, after_png: bytes, roi: tuple[int, int, int, int], **kwargs,
) -> bool:
    """Convenience inverse of roi_changed, named for the call site's intent.

    True means the ROI showed no meaningful pixel change and can prompt the
    caller to observe the target again before deciding whether to act.
    """
    return not roi_changed(before_png, after_png, roi, **kwargs)
