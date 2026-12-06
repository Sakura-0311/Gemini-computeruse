"""Pure .NET C# two-stage NCC template matching worker and path/coordinate helpers."""

from __future__ import annotations

from contextlib import ExitStack, suppress
import json
import logging
import msvcrt
import os
from pathlib import Path
import stat
from struct import Struct
import subprocess
import threading
import time

from .input_devices import ActionRejected
from .ocr_worker import _read_packet, _write_packet
from .worker_job import guard_worker

_LOGGER = logging.getLogger(__name__)

_ALLOWED_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".bmp"})
_MAX_TEMPLATE_BYTES = 8_000_000
_MAX_IMAGE_BYTES = 16_000_000
_MAX_JOBS = 64
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_READ = 0x80000000
_OPEN_REPARSE = 0x00200000
_HEADER_SIZE = Struct("!I")


class TemplateMatchError(RuntimeError):
    """A template matching error safe to surface to callers/logs."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def default_matcher_executable() -> Path:
    return (Path(__file__).resolve().parents[2] / "Gemini MCP.exe").resolve()


def _default_protected_dirs() -> tuple[Path, ...]:
    paths: list[Path] = [Path(__file__).resolve().parents[2] / ".state"]
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        base = Path(local_app_data)
        paths.extend((base / "GeminiComputerUse", base / "GeminiComputerUse-FullAccess", base / "GeminiComputerUseV2"))
    policy_home = os.environ.get("GEMINI_CU_HOME")
    if policy_home and Path(policy_home).is_absolute():
        paths.append(Path(policy_home))
    return tuple(paths)


def validate_template_path(template_path: str, *, protected_dirs: tuple[Path, ...] = ()) -> bytes:
    """Validate and safely read a local template image without traversal or symlink escape."""
    from .full_access_files import _single_link, fixed_path
    from .local_tools import _close_file, _open_delete, _verify_opened_path

    path = fixed_path(template_path)
    if path.suffix.casefold() not in _ALLOWED_EXTENSIONS:
        raise ActionRejected(
            "Template image must be a .png, .jpg, .jpeg, or .bmp file.",
            code="FILE_PATH_DENIED",
        )
    resolved_candidate = path.resolve(strict=False)
    for protected in (*_default_protected_dirs(), *protected_dirs):
        try:
            resolved_protected = protected.resolve(strict=False)
        except OSError:
            continue
        if resolved_candidate == resolved_protected or resolved_candidate.is_relative_to(resolved_protected):
            raise ActionRejected(
                "Template image cannot be read from a protected directory.",
                code="FILE_PATH_DENIED",
            )

    try:
        handle = _open_delete(str(path), _READ, 1, None, 3, _OPEN_REPARSE, None)
    except OSError as exc:
        raise ActionRejected("Template image could not be opened.", code="FILE_PATH_DENIED") from exc
    if not handle or handle == -1:
        raise ActionRejected("Template image could not be opened.", code="FILE_PATH_DENIED")

    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_BINARY | os.O_RDONLY | os.O_NOINHERIT)
    except BaseException:
        _close_file(handle)
        raise

    with ExitStack() as cleanup:
        stream = cleanup.enter_context(os.fdopen(descriptor, "rb"))
        try:
            _verify_opened_path(handle, path)
            info = os.fstat(descriptor)
            if (
                not stat.S_ISREG(info.st_mode)
                or (info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
                or not _single_link(handle, info)
            ):
                raise ActionRejected(
                    "Redirected, nonregular, or multiply linked template files are unavailable.",
                    code="FILE_PATH_DENIED",
                )
            if not 1 <= info.st_size <= _MAX_TEMPLATE_BYTES:
                raise ActionRejected(
                    "Template image size exceeds the allowed limit.",
                    code="template_invalid",
                )
            data = stream.read(_MAX_TEMPLATE_BYTES + 1)
        except OSError as exc:
            raise ActionRejected("Template image could not be verified.", code="FILE_PATH_DENIED") from exc

    if not 1 <= len(data) <= _MAX_TEMPLATE_BYTES:
        raise ActionRejected("Template image size exceeds the allowed limit.", code="template_invalid")
    return data


def validate_scales(scales: list[float] | tuple[float, ...] | None) -> list[float]:
    if scales is None:
        return [1.0]
    if not isinstance(scales, (list, tuple)) or not 1 <= len(scales) <= 5:
        raise ActionRejected("template_scales must contain between 1 and 5 scale factors.", code="template_invalid")
    cleaned: list[float] = []
    for item in scales:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise ActionRejected("template_scales values must be numeric.", code="template_invalid")
        val = float(item)
        if not 0.5 <= val <= 2.0:
            raise ActionRejected("template_scales entries must stay within [0.5, 2.0].", code="template_invalid")
        cleaned.append(val)
    return cleaned


def map_match_coordinates(raw: dict, metadata: dict) -> dict:
    """Map capture-pixel match bbox/center to screen pixels and normalized_1000 coordinates."""
    matched = bool(raw.get("matched", False))
    score = float(raw.get("score", 0.0) or 0.0)
    scale = float(raw.get("scale", 1.0) or 1.0)
    elapsed_ms = float(raw.get("elapsed_ms", 0.0) or 0.0)

    if not matched or not raw.get("bbox") or not raw.get("center_capture"):
        return {
            "matched": False,
            "score": score,
            "scale": scale,
            "bbox": None,
            "pixel": None,
            "normalized_1000": None,
            "elapsed_ms": elapsed_ms,
        }

    cap_size = raw.get("capture_size") or [metadata.get("width", 0), metadata.get("height", 0)]
    cap_w = max(1, int(cap_size[0]))
    cap_h = max(1, int(cap_size[1]))

    rect = metadata.get("rect")
    if not rect or len(rect) != 4:
        rect = [0, 0, cap_w, cap_h]
    rect_left, rect_top, rect_right, rect_bottom = (int(v) for v in rect)
    rect_w = max(1, rect_right - rect_left)
    rect_h = max(1, rect_bottom - rect_top)

    c_left, c_top, c_right, c_bottom = (int(v) for v in raw["bbox"])
    cx, cy = (int(v) for v in raw["center_capture"])

    screen_left = rect_left + (c_left * rect_w) // cap_w
    screen_top = rect_top + (c_top * rect_h) // cap_h
    screen_right = rect_left + (c_right * rect_w + cap_w - 1) // cap_w
    screen_bottom = rect_top + (c_bottom * rect_h + cap_h - 1) // cap_h

    screen_x = min(rect_right - 1, max(rect_left, rect_left + (cx * rect_w + cap_w // 2) // cap_w))
    screen_y = min(rect_bottom - 1, max(rect_top, rect_top + (cy * rect_h + cap_h // 2) // cap_h))

    norm_x = min(1000, max(0, round((screen_x - rect_left) * 1000 / max(1, rect_w - 1))))
    norm_y = min(1000, max(0, round((screen_y - rect_top) * 1000 / max(1, rect_h - 1))))

    return {
        "matched": True,
        "score": score,
        "scale": scale,
        "bbox": [screen_left, screen_top, screen_right, screen_bottom],
        "capture_bbox": [c_left, c_top, c_right, c_bottom],
        "pixel": [screen_x, screen_y],
        "normalized_1000": [norm_x, norm_y],
        "elapsed_ms": elapsed_ms,
    }


class TemplateMatcherWorker:
    """Persistent bounded C# .NET NCC matcher worker process inside WorkerJob."""

    def __init__(
        self,
        executable: Path | None = None,
        *,
        timeout_seconds: float = 10.0,
        idle_seconds: float = 45.0,
    ) -> None:
        self._executable = (executable or default_matcher_executable()).resolve()
        self._timeout = timeout_seconds
        self._idle_seconds = idle_seconds
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._process: subprocess.Popen | None = None
        self._timer: threading.Timer | None = None
        self._jobs = 0

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _dispose(self) -> None:
        self._cancel_timer()
        process, self._process = self._process, None
        self._jobs = 0
        if process is None:
            return
        with suppress(OSError):
            if process.stdin is not None:
                process.stdin.close()
        with suppress(OSError):
            if process.stdout is not None:
                process.stdout.close()
        if process.poll() is None:
            with suppress(OSError):
                process.kill()
        with suppress(OSError, subprocess.TimeoutExpired):
            process.wait(timeout=2)

    def _schedule_idle(self) -> None:
        self._cancel_timer()
        timer = threading.Timer(self._idle_seconds, self._idle_close)
        timer.daemon = True
        self._timer = timer
        timer.start()

    def _idle_close(self) -> None:
        with self._lock:
            if self._process is not None:
                self._dispose()

    def close(self) -> None:
        self._closed.set()
        with self._lock:
            self._dispose()

    def _ensure_process(self) -> subprocess.Popen:
        if self._process is not None and self._process.poll() is None and self._jobs < _MAX_JOBS:
            return self._process
        self._dispose()
        if not self._executable.is_file():
            raise TemplateMatchError("template_matcher_unavailable", "The local .NET template matcher binary was not found.")
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        process = subprocess.Popen(
            [str(self._executable), "--template-worker"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
        try:
            guard_worker(process)
        except OSError:
            with suppress(OSError, subprocess.TimeoutExpired):
                process.wait(timeout=2)
            raise
        self._process = process
        self._jobs = 0
        return process

    def match(
        self,
        image: bytes,
        template: bytes,
        *,
        threshold: float = 0.80,
        scales: list[float] | None = None,
        cancelled=None,
    ) -> dict:
        if not isinstance(image, bytes) or not 1 <= len(image) <= _MAX_IMAGE_BYTES or not image.startswith(_PNG_SIGNATURE):
            raise TemplateMatchError("template_invalid", "Target observation must be a bounded PNG image.")
        if not isinstance(template, bytes) or not 1 <= len(template) <= _MAX_TEMPLATE_BYTES:
            raise TemplateMatchError("template_invalid", "Template image must be bounded.")
        if not 0.0 <= threshold <= 1.0:
            raise TemplateMatchError("template_invalid", "Template threshold must be in [0.0, 1.0].")
        valid_scales = validate_scales(scales)

        with self._lock:
            if self._closed.is_set():
                raise TemplateMatchError("operation_cancelled", "Template matcher worker is closed.")
            self._cancel_timer()
            if cancelled is not None and cancelled():
                raise TemplateMatchError("operation_cancelled", "Template matching was cancelled.")

            process = self._ensure_process()
            header = json.dumps({
                "image_len": len(image),
                "template_len": len(template),
                "threshold": threshold,
                "scales": valid_scales,
            }).encode("utf-8")
            packet = _HEADER_SIZE.pack(len(header)) + header + image + template

            result_box: list[bytes | BaseException] = []

            def worker_io() -> None:
                try:
                    assert process.stdin is not None and process.stdout is not None
                    _write_packet(process.stdin, packet)
                    reply = _read_packet(process.stdout, 1_048_576)
                    if reply is None:
                        raise EOFError("Template matcher exited unexpectedly.")
                    result_box.append(reply)
                except BaseException as exc:
                    result_box.append(exc)

            io_thread = threading.Thread(target=worker_io, daemon=True)
            io_thread.start()
            deadline = time.monotonic() + self._timeout
            while io_thread.is_alive():
                if cancelled is not None and cancelled():
                    self._dispose()
                    raise TemplateMatchError("operation_cancelled", "Template matching was interrupted.")
                if time.monotonic() >= deadline:
                    self._dispose()
                    raise TemplateMatchError("template_match_timeout", "Template matching timed out.")
                io_thread.join(0.02)

            if not result_box:
                self._dispose()
                raise TemplateMatchError("template_match_failed", "Template matcher returned no response.")
            outcome = result_box[0]
            if isinstance(outcome, BaseException):
                self._dispose()
                raise TemplateMatchError("template_match_failed", str(outcome)) from outcome

            try:
                parsed = json.loads(outcome.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._dispose()
                raise TemplateMatchError("template_match_failed", "Template matcher returned invalid JSON.") from exc

            if parsed.get("error"):
                raise TemplateMatchError("template_invalid", str(parsed["error"]))

            self._jobs += 1
            self._schedule_idle()
            return parsed
