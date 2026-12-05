"""Run verified local OCR in a bounded private child process."""

from contextlib import redirect_stdout, suppress
from hashlib import file_digest
from itertools import islice
import json
import logging
from math import ceil, floor, isfinite
import os
from pathlib import Path
from struct import Struct
import subprocess
import sys
import threading
import time

_LOGGER = logging.getLogger(__name__)

_MODELS = {
    "Det": ("PP-OCRv6_det_small.onnx", "090f04abcd9d9a7498bc4ebf677e4cb9bdce1fe4197ddb7e529f1ef44e1ff94f"),
    "Rec": ("PP-OCRv6_rec_small.onnx", "6f327246b50388f3c176ae304bd95767ea6dc0c9ae92153ef8cbe210b3c14884"),
}
_IMAGE_SIZE_LIMIT = 8_000_000
_RESPONSE_SIZE_LIMIT = 512_000
_MAX_JOBS = 32
_FRAME_SIZE = Struct("!I")
_MAX_RECOGNITION_LINES = 24
_MAX_OUTPUT_WORDS = 150
_ROW_Y_THRESHOLD = 10  # Match the reading order of RapidOCR 3.10.0.
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_NETWORK_EVENTS = {
    "socket.connect", "socket.sendto", "socket.getaddrinfo", "socket.gethostbyname",
    "socket.gethostbyaddr", "socket.getnameinfo",
}


class OcrWorkerError(RuntimeError):
    """A local OCR failure suitable for a client or audit without image data."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _read_packet(stream, limit: int) -> bytes | None:
    header = stream.read(_FRAME_SIZE.size)
    if not header:
        return None
    if len(header) != _FRAME_SIZE.size:
        raise ValueError("Truncated OCR frame header.")
    size, = _FRAME_SIZE.unpack(header)
    if not 0 < size <= limit:
        raise ValueError("Invalid OCR frame size.")
    packet = stream.read(size)
    if len(packet) != size:
        raise ValueError("Truncated OCR frame.")
    return packet


def _write_packet(stream, packet: bytes) -> None:
    stream.write(_FRAME_SIZE.pack(len(packet)))
    stream.write(packet)
    stream.flush()


def _valid_image(image: bytes) -> bool:
    return isinstance(image, bytes) and len(image) <= _IMAGE_SIZE_LIMIT and image.startswith(_PNG_SIGNATURE)


class OcrWorker:
    """Reuse only verified model sessions, with one private image request at a time."""

    def __init__(self, timeout_seconds: float = 16, idle_seconds: float = 45):
        if not 0 < timeout_seconds <= 60 or not 0 < idle_seconds <= 120:
            raise ValueError("Invalid OCR worker lifetime.")
        self._timeout = timeout_seconds
        self._idle_seconds = idle_seconds
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._process: subprocess.Popen | None = None
        self._job = None
        self._timer: threading.Timer | None = None
        self._jobs = 0

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _dispose(self) -> None:
        self._cancel_timer()
        process = self._process
        job, self._job = self._job, None
        self._jobs = 0
        if process is None:
            return
        try:
            if process.poll() is None:
                # Try the worker's own Job first so a lingering grandchild is reaped
                # along with it, confirming the whole tree cleared before falling
                # back to a direct kill (same escalation ShellPool already uses).
                confirmed = False
                if job is not None:
                    with suppress(OSError):
                        job.terminate()
                    try:
                        confirmed = job.wait_for_exit(2.0)
                    except OSError:
                        confirmed = False
                if not confirmed:
                    with suppress(OSError):
                        process.kill()
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        # Retain the handle and prevent a second worker from starting
                        # if Windows cannot immediately report the previous child's exit.
                        self._closed.set()
                        _LOGGER.warning("OCR worker pid=%s did not confirm exit.", process.pid)
                        raise OcrWorkerError(
                            "ocr_failed", "Local OCR worker shutdown could not be confirmed.",
                        ) from None
        finally:
            # Always release the Job's own handle, confirmed or not -- terminate()
            # and wait_for_exit() never close it themselves, only stop() does.
            if job is not None:
                with suppress(OSError):
                    job.stop()
        self._process = None
        for stream in (process.stdin, process.stdout):
            with suppress(OSError):
                stream.close()

    def _expire(self) -> None:
        with self._lock:
            if self._timer is threading.current_thread():
                with suppress(OcrWorkerError):
                    self._dispose()

    def close(self) -> None:
        self._closed.set()
        with self._lock:
            self._dispose()

    def _check_cancelled(self, cancelled) -> None:
        if self._closed.is_set() or (cancelled is not None and cancelled()):
            raise OcrWorkerError("ocr_cancelled", "Local OCR was cancelled.")

    def recognize(self, png: bytes, *, cancelled=None) -> dict:
        from .worker_job import WorkerJob, start_python_worker

        if not _valid_image(png):
            raise OcrWorkerError("ocr_failed", "Local OCR received an invalid image.")
        deadline = time.monotonic() + self._timeout
        with self._lock:
            try:
                self._check_cancelled(cancelled)
                if time.monotonic() >= deadline:
                    raise OcrWorkerError("ocr_timeout", "Local OCR timed out.")
                self._cancel_timer()
                if self._process is None or self._process.poll() is not None:
                    self._dispose()
                    job = WorkerJob()
                    process = start_python_worker("gemini_computer_use.ocr_worker", "--serve", str(os.getpid()))
                    try:
                        job.add_process(process.pid)
                    except OSError:
                        with suppress(OSError):
                            process.kill()
                        raise
                    self._job = job
                    self._process = process
                outcome = self._exchange(self._process, png, deadline, cancelled)
            except (OSError, ValueError) as error:
                self._dispose()
                raise OcrWorkerError("ocr_failed", "Local OCR could not process the image.") from error
            except BaseException:
                self._dispose()
                raise
            self._jobs += 1
            if self._jobs >= _MAX_JOBS:
                self._dispose()
            else:
                self._timer = threading.Timer(self._idle_seconds, self._expire)
                self._timer.daemon = True
                self._timer.start()
            return outcome

    def _exchange(self, process, image: bytes, deadline: float, cancelled) -> dict:
        ready = threading.Event()
        response = None

        def exchange() -> None:
            nonlocal response
            try:
                _write_packet(process.stdin, image)
                response = _read_packet(process.stdout, _RESPONSE_SIZE_LIMIT)
            except (OSError, ValueError):
                pass
            finally:
                ready.set()

        thread = threading.Thread(target=exchange, name="local-ocr-pipe", daemon=True)
        thread.start()
        while True:
            self._check_cancelled(cancelled)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise OcrWorkerError("ocr_timeout", "Local OCR timed out.")
            if ready.wait(min(remaining, 0.05)):
                self._check_cancelled(cancelled)
                if time.monotonic() >= deadline:
                    raise OcrWorkerError("ocr_timeout", "Local OCR timed out.")
                break
        if response is None:
            raise ValueError("OCR child did not return a frame.")
        outcome = json.loads(response)
        if outcome == {"error": "ocr_unavailable"}:
            raise OcrWorkerError("ocr_unavailable", "The bundled OCR engine or its models are unavailable.")
        if not isinstance(outcome, dict) or set(outcome) != {"words", "truncated", "detected_lines", "recognized_lines"}:
            raise ValueError("Invalid OCR response.")
        return outcome


def _require_offline(event: str, _arguments: tuple) -> None:
    if event in _NETWORK_EVENTS:
        raise PermissionError("The local OCR worker does not use the network.")


def _model_paths(directory: Path) -> dict[str, str]:
    paths = {}
    for stage, (filename, digest) in _MODELS.items():
        path = directory / filename
        with path.open("rb") as model:
            if file_digest(model, "sha256").hexdigest() != digest:
                raise ValueError("Bundled OCR model checksum mismatch.")
        paths[f"{stage}.model_path"] = str(path)
    return paths


def _reading_order(boxes) -> list[int]:
    sorted_by_y = sorted(range(len(boxes)), key=lambda index: boxes[index][0][1])
    positioned = []
    row = 0
    previous_y = None
    for index in sorted_by_y:
        x, y = boxes[index][0]
        if previous_y is not None and y - previous_y >= _ROW_Y_THRESHOLD:
            row += 1
        positioned.append((row, x, index))
        previous_y = y
    positioned.sort(key=lambda item: item[:2])
    return [index for _, _, index in positioned]


class _BoundedDetector:
    """Select paired RapidOCR detections before its crop and recognition stages."""

    def __init__(self, detector):
        self.detector = detector
        self.detected_lines = 0
        # The pinned detector sorts its boxes but leaves scores in the previous
        # order. Keep both raw, then sort and slice them using the same indices.
        detector.sorted_boxes = lambda boxes: boxes

    def __call__(self, image):
        result = self.detector(image)
        self.detected_lines = len(result)
        if result.boxes is not None:
            if result.scores is None or len(result.scores) != self.detected_lines:
                raise ValueError("OCR detector returned mismatched boxes and scores.")
            indices = _reading_order(result.boxes)[:_MAX_RECOGNITION_LINES]
            result.boxes = result.boxes[indices]
            result.scores = [result.scores[index] for index in indices]
        return result


def _recognitions(result):
    if getattr(result, "txts", None) is None or result.boxes is None or result.scores is None:
        return
    words = (
        (text, float(score), points)
        for line in (result.word_results or ())
        for text, score, points in line
        if points is not None and text.strip()
    )
    matches = list(islice(words, _MAX_OUTPUT_WORDS + 1))
    if not matches:
        matches = list(zip(result.txts, result.scores, result.boxes))
    for text, score, points in matches:
        if not isfinite(score):
            continue
        xs, ys = zip(*points)
        yield [text[:160], float(score), [floor(min(xs)), floor(min(ys)), ceil(max(xs)), ceil(max(ys))]]


def _load_engine():
    try:
        import cv2
        import onnxruntime
        import rapidocr

        models = _model_paths(Path(rapidocr.__file__).resolve().parent / "models")
    except (ImportError, OSError, ValueError) as error:
        raise OcrWorkerError("ocr_unavailable", "The bundled OCR engine or its models are unavailable.") from error

    cv2.setNumThreads(1)
    onnxruntime.disable_telemetry_events()

    class BoundedRapidOCR(rapidocr.RapidOCR):
        bounded_detector: _BoundedDetector | None = None

        def _load_det_model(self):
            if self.bounded_detector is None:
                self.bounded_detector = _BoundedDetector(super()._load_det_model())
            return self.bounded_detector

    engine = BoundedRapidOCR(params={
        **models,
        "Global.log_level": "error",
        "Global.use_cls": False,
        "Global.return_word_box": True,
        "Det.limit_type": "max",
        "Det.limit_side_len": 1080,
        "Det.max_candidates": 150,
        "EngineConfig.onnxruntime.intra_op_num_threads": 2,
        "EngineConfig.onnxruntime.inter_op_num_threads": 1,
    })
    # Materialize both sessions now so a later request never reads an unchecked
    # model from disk, including after a first frame containing no text.
    engine._load_det_model()
    engine._load_rec_model()
    return engine


def _recognize_image(engine, image: bytes) -> dict:
    if engine.bounded_detector:
        engine.bounded_detector.detected_lines = 0
    result = engine(image)
    words = list(_recognitions(result))
    detected_lines = engine.bounded_detector.detected_lines if engine.bounded_detector else 0
    lines = getattr(result, "txts", None)
    return {
        "words": words[:_MAX_OUTPUT_WORDS],
        "truncated": detected_lines > _MAX_RECOGNITION_LINES or len(words) > _MAX_OUTPUT_WORDS,
        "detected_lines": detected_lines,
        "recognized_lines": len(lines) if lines is not None else 0,
    }


def _serve(source, result) -> int:
    engine = None
    for _ in range(_MAX_JOBS):
        image = _read_packet(source, _IMAGE_SIZE_LIMIT)
        if image is None:
            return 0
        if not _valid_image(image):
            return 3
        try:
            if engine is None:
                engine = _load_engine()
            reply = json.dumps(_recognize_image(engine, image), allow_nan=False).encode("ascii")
        except OcrWorkerError:
            _write_packet(result, b'{"error":"ocr_unavailable"}')
            return 2
        if len(reply) > _RESPONSE_SIZE_LIMIT:
            return 3
        _write_packet(result, reply)
        del image, reply
    return 0


def _watch_parent(pid: int) -> None:
    """Exit on parent death even outside the public launcher's cleanup job."""
    from ctypes import WinDLL, wintypes

    kernel = WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    parent = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE only.
    if not parent:
        raise OSError("Local OCR parent is unavailable.")

    def wait() -> None:
        kernel.WaitForSingleObject(parent, 0xFFFFFFFF)
        os._exit(4)

    threading.Thread(target=wait, name="local-ocr-owner", daemon=True).start()


def main() -> int:
    from .windows import enable_per_monitor_dpi

    enable_per_monitor_dpi()
    sys.addaudithook(_require_offline)
    source, result = sys.stdin.buffer, sys.stdout.buffer
    try:
        # Keep dependency diagnostics off the pipe. The parent sinks stderr.
        with redirect_stdout(sys.stderr):
            if len(sys.argv) == 3 and sys.argv[1] == "--serve":
                _watch_parent(int(sys.argv[2]))
                return _serve(source, result)
            if sys.argv[1:]:
                return 3
            image = source.read(_IMAGE_SIZE_LIMIT + 1)
            if not _valid_image(image):
                return 3
            try:
                reply = _recognize_image(_load_engine(), image)
            except OcrWorkerError:
                return 2
            result.write(json.dumps(reply, allow_nan=False).encode("ascii"))
            return 0
    except Exception:
        # Child errors never print screenshots, recognized text, or arguments.
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
