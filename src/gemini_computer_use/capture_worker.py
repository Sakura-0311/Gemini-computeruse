"""Capture an authorized HWND in a bounded private helper."""

from contextlib import redirect_stdout, suppress
from importlib.util import find_spec
from io import BytesIO
import json
import logging
import os
import subprocess
import sys
import threading
import time

from PIL import Image

from .ocr_worker import _read_packet, _watch_parent, _write_packet
from .worker_job import WorkerJob, start_python_worker

_LOGGER = logging.getLogger(__name__)

_INPUT_LIMIT = 4_096
_HEADER_LIMIT = 4_096
_PNG_LIMIT = 8_000_000
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_MAX_JOBS = 256
_WGC_UNSUPPORTED = (
    "The Graphics Capture API is not supported on this platform.",
    "Toggling cursor capture is not supported by the Graphics Capture API on this platform.",
    "Capturing secondary windows is not supported by the Graphics Capture API on this platform.",
)


def wgc_available() -> bool:
    return sys.getwindowsversion().build >= 18362 and find_spec("windows_capture") is not None


def request_capture(window: dict, *, wgc: bool, client_only: bool = False) -> tuple[bytes, dict]:
    from .windows import WindowsObservationError

    try:
        result = subprocess.run(
            [sys.executable, "-m", "gemini_computer_use.capture_worker"],
            input=json.dumps({"window": window, "wgc": wgc, "client_only": client_only}).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=6,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        raise WindowsObservationError("capture_timeout", "The window capture timed out. Refresh the window state.") from None
    except OSError:
        raise WindowsObservationError("capture_failed", "The local window capture worker could not start.") from None
    return _decode(result.stdout if result.returncode == 0 else b"", window, wgc, client_only)


def _decode(data: bytes, window: dict, wgc: bool, client_only: bool) -> tuple[bytes, dict]:
    from .windows import WindowsObservationError

    try:
        header, separator, png = data.partition(b"\n")
        if not separator or len(header) > _HEADER_LIMIT or len(png) > _PNG_LIMIT:
            raise ValueError
        reply = json.loads(header)
        if set(reply) == {"code", "message"} and not png:
            if not isinstance(reply["code"], str) or not isinstance(reply["message"], str):
                raise ValueError
            raise WindowsObservationError(reply["code"], reply["message"])
        if set(reply) != {"metadata"} or not isinstance(reply["metadata"], dict) or not png.startswith(_PNG_SIGNATURE):
            raise ValueError
        metadata = reply["metadata"]
        client_scope = not wgc or client_only
        expected_backend = "windows_graphics_capture" if wgc else "pillow"
        if client_only and metadata.get("capture_fallback") in {"capture_geometry", "capture_unavailable"}:
            expected_backend = "pillow"
        if (
            metadata.get("hwnd") != window["hwnd"] or metadata.get("dpi") != window["dpi"]
            or metadata.get("scope") != ("window_client" if client_scope else "window_frame")
            or metadata.get("backend") != expected_backend
        ):
            raise ValueError
        return png, metadata
    except (KeyError, ValueError, TypeError):
        raise WindowsObservationError("capture_failed", "The window capture worker returned invalid data.") from None


class CaptureWorker:
    """Reuse imports across captures. Each request still creates a fresh HWND-scoped WGC session."""

    def __init__(self, cancelled=None) -> None:
        self.cancelled = cancelled
        self._lock = threading.Lock()
        self._process: subprocess.Popen | None = None
        self._job: WorkerJob | None = None
        self._closed = threading.Event()
        self._jobs = 0

    def _start(self) -> None:
        if self._process is not None and self._process.poll() is None:
            return
        self._dispose()
        if self._closed.is_set():
            raise OSError("Previous capture worker is still shutting down.")
        job = WorkerJob()
        process = start_python_worker("gemini_computer_use.capture_worker", "--stream", str(os.getpid()))
        try:
            job.add_process(process.pid)
        except OSError:
            with suppress(OSError):
                process.kill()
            raise
        self._job = job
        self._process = process

    def _dispose(self) -> None:
        if (process := self._process) is None:
            return
        job, self._job = self._job, None
        try:
            if process.poll() is None:
                # Ask the worker's own Job to reap the process (and anything it may
                # have spawned) and confirm the tree actually cleared before falling
                # back to a direct kill -- a plain kill() can leave a grandchild
                # behind that the Job's kill-on-close would have caught.
                confirmed = False
                if job is not None:
                    with suppress(OSError):
                        job.terminate()
                    try:
                        confirmed = job.wait_for_exit(1.0)
                    except OSError:
                        confirmed = False
                if not confirmed:
                    with suppress(OSError):
                        process.kill()
                    try:
                        process.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        self._closed.set()
                        _LOGGER.warning("Capture worker pid=%s did not confirm exit.", process.pid)
                        return
        finally:
            # Always release the Job's own handle, confirmed or not -- terminate()
            # and wait_for_exit() never close it themselves, only stop() does.
            if job is not None:
                with suppress(OSError):
                    job.stop()
        self._process = None
        self._jobs = 0
        for stream in (process.stdin, process.stdout):
            with suppress(OSError):
                stream.close()

    def close(self) -> None:
        self._closed.set()
        with self._lock:
            self._dispose()

    def warm(self) -> None:
        """Start loading capture dependencies without requesting a frame."""
        with self._lock, suppress(OSError):
            if not self._closed.is_set():
                self._start()

    def capture(self, window: dict, *, wgc: bool, client_only: bool = False) -> tuple[bytes, dict]:
        from .windows import WindowsObservationError

        with self._lock:
            deadline = time.monotonic() + 6
            ready = threading.Event()
            reply = None
            if self._closed.is_set() or (self.cancelled is not None and self.cancelled()):
                raise WindowsObservationError("capture_cancelled", "The window capture was cancelled.")
            try:
                self._start()
                process = self._process
                request = json.dumps({"window": window, "wgc": wgc, "client_only": client_only}).encode("utf-8")

                def exchange() -> None:
                    nonlocal reply
                    try:
                        _write_packet(process.stdin, request)
                        reply = _read_packet(process.stdout, _HEADER_LIMIT + 1 + _PNG_LIMIT)
                    except (OSError, ValueError):
                        pass
                    finally:
                        ready.set()

                thread = threading.Thread(target=exchange, name="window-capture-pipe", daemon=True)
                thread.start()
                while True:
                    if self._closed.is_set() or (self.cancelled is not None and self.cancelled()):
                        raise WindowsObservationError("capture_cancelled", "The window capture was cancelled.")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise WindowsObservationError("capture_timeout", "The window capture timed out. Refresh the window state.")
                    if ready.wait(min(0.025, remaining)):
                        break
                if self._closed.is_set() or (self.cancelled is not None and self.cancelled()):
                    raise WindowsObservationError("capture_cancelled", "The window capture was cancelled.")
                if reply is None:
                    raise OSError("No frame.")
            except OSError as error:
                self._dispose()
                raise WindowsObservationError("capture_failed", "The local window capture worker failed.") from error
            except BaseException:
                self._dispose()
                raise
            self._jobs += 1
            if self._jobs >= _MAX_JOBS:
                self._dispose()
            try:
                return _decode(reply, window, wgc, client_only)
            except WindowsObservationError as error:
                if error.code == "capture_failed":
                    self._dispose()
                raise


def _client_crop(frame: list[int], client: list[int], frame_size: tuple[int, int]) -> tuple[int, int, int, int] | None:
    if (frame[2] - frame[0], frame[3] - frame[1]) != frame_size:
        return None
    left, top, right, bottom = client
    if not (frame[0] <= left < right <= frame[2] and frame[1] <= top < bottom <= frame[3]):
        return None
    return left - frame[0], top - frame[1], right - frame[0], bottom - frame[1]


def _wgc_frame(
    hwnd: int, geometry: tuple[list[int], list[int]] | None = None,
) -> tuple[bytes, tuple[int, int], tuple[int, int]]:
    from .windows import WindowsObservationError

    try:
        from windows_capture import WindowsCapture
    except ImportError:
        raise WindowsObservationError("capture_unavailable", "Windows Graphics Capture is unavailable.") from None
    if sys.getwindowsversion().build < 18362:
        raise WindowsObservationError("capture_unavailable", "This version of Windows cannot capture a specific HWND.")

    # Use the HWND entry point only. Keep Windows' capture border setting and
    # exclude secondary windows on Windows versions that expose that option.
    secondary = {"secondary_window": False} if sys.getwindowsversion().build >= 26100 else {}
    capture = WindowsCapture(window_hwnd=hwnd, cursor_capture=False, **secondary)
    png = None
    size = original_size = (0, 0)
    geometry_unverified = False

    @capture.event
    def on_frame_arrived(frame, control):
        nonlocal png, size, original_size, geometry_unverified
        try:
            width, height = frame.width, frame.height
            if min(width, height) <= 0 or width * height > 40_000_000:
                return
            frame_size = (width, height)
            crop = _client_crop(*geometry, frame_size) if geometry is not None else None
            if geometry is not None and crop is None:
                geometry_unverified = True
                return
            with Image.frombytes("RGB", frame_size, frame.frame_buffer.tobytes(), "raw", "BGRX") as screenshot:
                if crop is None:
                    png, size, original_size = _encode_wgc_image(screenshot)
                else:
                    with screenshot.crop(crop) as client:
                        png, size, original_size = _encode_wgc_image(client)
        finally:
            control.stop()

    @capture.event
    def on_closed():
        pass

    try:
        capture.start()
    except Exception as error:
        # windows-capture 2.0.1 exposes these WinRT capability errors as plain
        # Python exceptions. Other failures do not justify switching backends.
        if str(error).endswith(_WGC_UNSUPPORTED):
            raise WindowsObservationError("capture_unavailable", "Windows Graphics Capture is unsupported.") from None
        raise
    if geometry_unverified:
        raise WindowsObservationError("capture_geometry", "Windows could not verify the captured client area's pixel geometry.")
    if png is None or len(png) > _PNG_LIMIT:
        raise WindowsObservationError("capture_blank", "Windows did not return a usable target frame.")
    return png, size, original_size


def _encode_wgc_image(image: Image.Image) -> tuple[bytes | None, tuple[int, int], tuple[int, int]]:
    original_size = image.size
    if not image.getbbox():
        return None, image.size, original_size
    image.thumbnail((1536, 1536), Image.Resampling.LANCZOS)
    encoded = BytesIO()
    image.save(encoded, "PNG", compress_level=3)
    return encoded.getvalue(), image.size, original_size


def _capture(payload: bytes) -> tuple[bytes, dict]:
    from .windows import WindowsObservationError, WindowsObserver, _client_bounds, _extended_frame_bounds

    if len(payload) > _INPUT_LIMIT:
        raise ValueError("Capture request is too large.")
    request = json.loads(payload)
    expected = request["window"]
    hwnd = expected["hwnd"]
    wgc = request["wgc"]
    client_only = request.get("client_only", False)
    if type(hwnd) is not int or hwnd <= 0 or type(wgc) is not bool or type(client_only) is not bool:
        raise ValueError("Invalid capture request.")
    observer = WindowsObserver()
    target = observer._capture_target if wgc and not client_only else observer._target
    before = target(hwnd)
    if before != expected:
        raise WindowsObservationError("window_changed", "The approved window changed before capture.")
    if not wgc:
        return observer._screenshot_native(hwnd, expected=before)
    observer._verify_wgc_protection(before, foreground=client_only)
    frame_rect = _extended_frame_bounds(hwnd)
    client_rect = None
    try:
        if client_only:
            if frame_rect is None:
                raise WindowsObservationError("capture_geometry", "Windows did not report the window frame bounds.")
            client_rect = _client_bounds(hwnd)
        geometry = (frame_rect, client_rect) if client_only else None
        png, size, original_size = _wgc_frame(hwnd, geometry)
    except WindowsObservationError as error:
        if not client_only or error.code not in {"capture_geometry", "capture_unavailable"}:
            raise
        if target(hwnd) != before:
            raise WindowsObservationError("window_changed", "The approved window changed before the client capture fallback.")
        png, metadata = observer._screenshot_native(hwnd, expected=before)
        observer._verify_wgc_protection(before, foreground=True)
        return png, {**metadata, "capture_fallback": error.code}
    observer._verify_wgc_protection(before, foreground=client_only)
    if target(hwnd) != before:
        raise WindowsObservationError("window_changed", "The approved window changed while it was captured.")
    if frame_rect != _extended_frame_bounds(hwnd) or (client_only and client_rect != _client_bounds(hwnd)):
        raise WindowsObservationError("window_changed", "The approved window geometry changed while it was captured.")
    return png, observer._wgc_metadata(before, size, original_size, frame_rect=frame_rect, client_rect=client_rect)


def _response(payload: bytes) -> bytes:
    from .windows import WindowsObservationError

    png = b""
    try:
        png, metadata = _capture(payload)
        reply = {"metadata": metadata}
    except WindowsObservationError as error:
        reply = {"code": error.code, "message": str(error)}
    except Exception:
        reply = {"code": "capture_failed", "message": "Windows could not capture the approved window."}
    return json.dumps(reply, ensure_ascii=False).encode("utf-8") + b"\n" + png


def main() -> None:
    from .windows import enable_per_monitor_dpi

    enable_per_monitor_dpi()
    stdout = sys.stdout.buffer
    stdin = sys.stdin.buffer
    with redirect_stdout(sys.stderr):
        if len(sys.argv) == 3 and sys.argv[1] == "--stream":
            _watch_parent(int(sys.argv[2]))
            from .windows import COMError, _automation

            # Import providers without observing any window. A later request
            # still creates a fresh native capture session and checks its HWND.
            if wgc_available():
                with suppress(ImportError):
                    import windows_capture
            with suppress(COMError, OSError, ImportError):
                with _automation():
                    pass
            while (request := _read_packet(stdin, _INPUT_LIMIT)) is not None:
                _write_packet(stdout, _response(request))
        else:
            stdout.write(_response(stdin.read(_INPUT_LIMIT + 1)))


if __name__ == "__main__":
    main()
