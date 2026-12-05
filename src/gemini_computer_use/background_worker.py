"""Bound Windows accessibility calls in a disposable local process."""

from collections.abc import Callable
from contextlib import redirect_stdout, suppress
import json
import logging
import re
import subprocess
import sys
from threading import Event, Thread
import time

from .worker_job import WorkerJob, start_python_worker

_LOGGER = logging.getLogger(__name__)

_FOREGROUND_READS = {"foreground_inspect", "foreground_state"}
_FOREGROUND_CONTROL = {"foreground_describe", "foreground_click"}
_OPERATIONS = {"inspect", "describe", "perform"} | _FOREGROUND_READS | _FOREGROUND_CONTROL
_REQUEST_LIMIT = 32_768
_RESPONSE_LIMIT = 524_288
_TIMEOUT_SECONDS = 5.5
_CHECK_INTERVAL = 0.1
_UNKNOWN_ACTION = "The background action may have reached the app. Inspect the window before retrying."


class BackgroundError(RuntimeError):
    """A sanitized background UI Automation failure."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _encode(data: dict) -> bytes:
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def _failure(operation: str, code: str, message: str) -> BackgroundError:
    if operation == "foreground_click":
        return BackgroundError("action_outcome_unknown", "The control may have received the action. Inspect before repeating it.")
    if operation == "perform":
        return BackgroundError("background_action_unknown", _UNKNOWN_ACTION)
    return BackgroundError(code, message)


def _check_cancelled(cancelled: Callable[[], bool | None] | None) -> None:
    if cancelled is not None and cancelled():
        raise BackgroundError("background_cancelled", "The background request was cancelled.")


def request_background(
    operation: str,
    request: dict,
    cancelled: Callable[[], bool | None] | None = None,
) -> dict:
    """Run one approved provider call with bounded I/O and a local deadline."""
    if not isinstance(operation, str) or operation not in _OPERATIONS or not isinstance(request, dict):
        raise BackgroundError("background_request", "The background request is invalid.")
    try:
        payload = _encode({"operation": operation, "request": request})
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise BackgroundError("background_request", "The background request cannot be encoded.") from None
    if len(payload) > _REQUEST_LIMIT:
        raise BackgroundError("background_request", "The background request is too large.")

    _check_cancelled(cancelled)
    deadline = time.monotonic() + (4 if operation in _FOREGROUND_CONTROL else _TIMEOUT_SECONDS)
    try:
        job = WorkerJob()
        process = start_python_worker("gemini_computer_use.background_worker")
        try:
            job.add_process(process.pid)
        except OSError:
            with suppress(OSError):
                process.kill()
            raise
    except OSError:
        raise BackgroundError("background_start", "The local background worker could not start.") from None

    finished = Event()
    output = None

    def exchange() -> None:
        nonlocal output
        try:
            with process.stdin as pipe:
                pipe.write(payload)
        except OSError:
            pass
        try:
            with process.stdout as pipe:
                output = pipe.read(_RESPONSE_LIMIT + 1)
        except OSError:
            pass
        finally:
            finished.set()

    reader = Thread(target=exchange, name="background-worker-pipe", daemon=True)
    try:
        reader.start()
        while True:
            try:
                _check_cancelled(cancelled)
            except Exception:
                if operation in {"perform", "foreground_click"}:
                    raise _failure(operation, "background_cancelled", "The worker was cancelled.") from None
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _failure(operation, "background_timeout", "The window did not answer in time.")
            if finished.wait(min(remaining, _CHECK_INTERVAL)):
                if output is not None and len(output) > _RESPONSE_LIMIT:
                    raise _failure(operation, "background_response", "The window returned too much accessibility data.")
                if process.poll() is not None:
                    break
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=min(remaining, _CHECK_INTERVAL))
    finally:
        try:
            if process.poll() is None:
                # Ask the per-call Job to reap the process (and any descendant it may
                # have spawned) and confirm the tree cleared before falling back to a
                # direct kill, the same escalation ShellPool already uses for shell_run.
                confirmed = False
                with suppress(OSError):
                    job.terminate()
                try:
                    confirmed = job.wait_for_exit(1.0)
                except OSError:
                    confirmed = False
                if not confirmed:
                    with suppress(OSError):
                        process.kill()
                    with suppress(subprocess.TimeoutExpired):
                        process.wait(timeout=1)
                    if process.poll() is None:
                        _LOGGER.warning("Background worker pid=%s did not confirm exit.", process.pid)
        finally:
            # Always release the Job's own handle, confirmed or not -- terminate()
            # and wait_for_exit() never close it themselves, only stop() does.
            with suppress(OSError):
                job.stop()

    try:
        if process.returncode != 0 or not output:
            raise ValueError
        envelope = json.loads(output)
        if set(envelope) == {"result"} and isinstance(envelope["result"], dict):
            return envelope["result"]
        if set(envelope) == {"error"}:
            code, message = (envelope["error"][field] for field in ("code", "message"))
            if (isinstance(code, str) and re.fullmatch(r"[a-z0-9_]{1,64}", code)
                    and isinstance(message, str) and 0 < len(message) <= 320 and message.isprintable()):
                raise BackgroundError(code, message)
        raise ValueError
    except (KeyError, TypeError, ValueError, RecursionError):
        raise _failure(operation, "background_response", "The background worker returned an invalid response.") from None


def _error(code: str, message: str) -> dict:
    return {"error": {"code": code, "message": message}}


def _child_request(payload: bytes) -> dict:
    try:
        if len(payload) > _REQUEST_LIMIT:
            raise ValueError
        envelope = json.loads(payload)
        operation, request = envelope["operation"], envelope["request"]
        if operation not in _OPERATIONS or not isinstance(request, dict):
            raise ValueError
    except (KeyError, TypeError, ValueError, RecursionError):
        return _error("background_request", "The background request is invalid.")

    try:
        from .background_uia import dispatch
        from .windows import WindowsObservationError, WindowsObserver, _window_identity
    except Exception:
        return _error("background_start", "The local background worker could not initialize.")
    try:
        if operation in _FOREGROUND_READS:
            observer = WindowsObserver()
            expected = request["window"]
            hwnd = expected["hwnd"]
            current = observer._target(hwnd)
            if _window_identity(current) != _window_identity(expected) or current["title"] != expected["title"]:
                raise WindowsObservationError("window_changed", "The approved window changed before its state was read.")
            read = observer._inspect_ui_native if operation == "foreground_inspect" else observer._inspect_state_native
            result = read(hwnd, request["max_nodes"], request["max_depth"],
                          include_offscreen=request.get("include_offscreen", False))
            if observer._target(hwnd) != current:
                raise WindowsObservationError("window_changed", "The approved window changed while its state was read.")
        else:
            result = dispatch(operation, request)
        if not isinstance(result, dict):
            raise TypeError
        return {"result": result}
    except WindowsObservationError as error:
        return _error(error.code, str(error))
    except Exception:
        failure = _failure(operation, "background_provider", "The window's accessibility provider did not respond.")
        return _error(failure.code, str(failure))


def main() -> int:
    from .windows import enable_per_monitor_dpi

    enable_per_monitor_dpi()
    protocol_stdout = sys.stdout.buffer
    with redirect_stdout(sys.stderr):
        payload = sys.stdin.buffer.read(_REQUEST_LIMIT + 1)
        response = _child_request(payload)
        try:
            encoded = _encode(response)
        except (TypeError, ValueError, UnicodeError, RecursionError):
            return 2
        if len(encoded) > _RESPONSE_LIMIT:
            return 2
    protocol_stdout.write(encoded)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
