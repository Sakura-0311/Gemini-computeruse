"""Run one isolated browser session inside a disposable child process.

Why this exists: the Playwright driver sometimes refuses to attach on the second
and later session of a long-lived worker process. It exits with code 5 and writes
nothing at all, so no retry can help and the only known cure was restarting the
worker. Owning the browser in a child that is spawned per session removes that
path by construction: every session gets a process that has never started a
driver before.

The child speaks one JSON object per line on stdin and answers on stdout. It never
writes anything else there, so a stray log line can never corrupt the protocol.
"""

from __future__ import annotations

def _early_record(message: str) -> None:
    """Write a breadcrumb before anything can fail, using only builtins.

    This single line is what separates two very different failures: if it is missing,
    the interpreter never started and the machine refused the process; if it is
    present, Python ran and the fault is in this module.
    """
    try:
        import os as _os
        import tempfile as _tempfile
        import time as _time

        folder = _os.path.join(_tempfile.gettempdir(), "gemini-computer-use")
        _os.makedirs(folder, exist_ok=True)
        with open(_os.path.join(folder, "browser-host-startup.log"), "a", encoding="utf-8") as handle:
            handle.write(f"{_time.strftime('%H:%M:%S')} pid={_os.getpid()} {message}\n")
    except BaseException:  # noqa: BLE001 - diagnostics must never break startup
        pass


_early_record("module loaded")

import argparse
import base64
import json
import logging
import os
import secrets
import sys
from typing import Any, Iterable, TextIO


from .browser import BrowserError, IsolatedBrowser


_MARKER = "__bytes__"
_MAX_MESSAGE = 400

_HANDSHAKE = ("allowed_hosts", "channel", "headless", "upstream_proxy", "download_root",
              "download_boundary", "timeout_ms")


_STARTUP_LOG = "browser-host-startup.log"
_BIND_METHODS = {"bind_role", "bind_label", "bind_ref"}
_BINDING_METHODS = {"click_role", "type_label", "click_ref", "type_ref", "release_target"}


def _record(message: str) -> None:
    """Leave a breadcrumb the parent can read even if the pipes never worked."""
    try:
        import tempfile
        import time
        from pathlib import Path

        folder = Path(tempfile.gettempdir()) / "gemini-computer-use"
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / _STARTUP_LOG).open("a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%H:%M:%S')} pid={os.getpid()} {message}\n")
    except Exception:  # noqa: BLE001 - diagnostics must never break startup
        pass


def _encode(value: Any) -> Any:
    """Make a result safe for JSON, carrying binary payloads as base64."""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {_MARKER: base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, dict):
        return {str(key): _encode(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_encode(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _decode(value: Any) -> Any:
    if isinstance(value, dict):
        if list(value) == [_MARKER]:
            return base64.b64decode(value[_MARKER])
        return {key: _decode(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_decode(item) for item in value]
    return value


def _status(browser: Any) -> dict[str, Any]:
    upstream = getattr(browser, "upstream_proxy", None)
    return {
        "running": bool(getattr(browser, "running", False)),
        "verified": bool(getattr(browser, "verified", False)),
        "headless": getattr(browser, "headless", None),
        "channel": getattr(browser, "channel", None),
        "default_headless": getattr(browser, "default_headless", None),
        "driver_pid": getattr(browser, "_driver_pid", None),
        "upstream_proxy": list(upstream) if upstream else None,
    }


def _reply(sink: TextIO, payload: dict[str, Any]) -> None:
    """Write one reply, falling back to ASCII if the stream cannot encode the text.

    A page in Arabic used to take the whole session down here: the inherited console
    code page could not encode the sentence and the write raised. A reply that is
    merely escaped is always better than a session that disappears.
    """
    line = json.dumps(payload, ensure_ascii=False) + "\n"
    try:
        sink.write(line)
    except UnicodeEncodeError:
        sink.write(json.dumps(payload, ensure_ascii=True) + "\n")
    sink.flush()


def _failure(identifier: Any, message: str, code: str | None, unknown: bool = False) -> dict[str, Any]:
    return {
        "id": identifier,
        "ok": False,
        "error": {"message": message[:_MAX_MESSAGE], "code": code, "outcome_unknown": unknown},
    }


def serve(browser: Any, source: TextIO, sink: TextIO) -> int:
    """Answer calls until the parent closes the pipe or asks for shutdown.

    Everything the parent may reach is a plain public method on the browser, so the
    dispatcher is deliberately dumb: no dynamic attribute access beyond the method
    lookup, and no way to reach a private helper.
    """
    # Playwright handles and CDP sessions belong to this process. Preserve the
    # exact target across approval using an opaque token on the parent pipe.
    bindings = {}
    for line in source:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except ValueError:
            _reply(sink, _failure(None, "The browser host received malformed JSON.", "browser_host_protocol"))
            continue
        if not isinstance(request, dict):
            _reply(sink, _failure(None, "The browser host expects a JSON object.", "browser_host_protocol"))
            continue

        identifier = request.get("id")
        method = request.get("method")
        arguments = _decode(request.get("args") or {})

        if method == "status":
            _reply(sink, {"id": identifier, "ok": True, "value": _encode(_status(browser))})
            continue
        if method == "shutdown":
            try:
                browser.close()
            except Exception:  # noqa: BLE001 - shutdown must always succeed
                logging.getLogger(__name__).debug("browser close failed during shutdown", exc_info=True)
            _reply(sink, {"id": identifier, "ok": True, "value": {"state": "closed"}})
            return 0

        if not isinstance(method, str) or method.startswith("_") or not hasattr(browser, method):
            _reply(sink, _failure(identifier, "The browser host does not offer that operation.", "browser_host_protocol"))
            continue
        action = getattr(browser, method)
        if not callable(action) or not isinstance(arguments, dict):
            _reply(sink, _failure(identifier, "The browser host received an unusable request.", "browser_host_protocol"))
            continue

        try:
            if method in _BINDING_METHODS and arguments.get("binding") is not None:
                token = arguments["binding"]
                if not isinstance(token, str) or token not in bindings:
                    raise BrowserError("The browser target binding is unavailable.", code="browser_target_changed")
                arguments["binding"] = bindings.pop(token) if method == "release_target" else bindings[token]
            value = action(**arguments)
            if method in _BIND_METHODS:
                token = secrets.token_urlsafe(18)
                bindings[token] = value
                value = token
        except BrowserError as error:
            _reply(sink, _failure(identifier, str(error), error.code, error.outcome_unknown))
        except TypeError as error:
            _reply(sink, _failure(identifier, f"The browser host rejected the arguments: {error}", "browser_host_protocol"))
        except Exception as error:  # noqa: BLE001 - report, never take the host down
            logging.getLogger(__name__).warning("browser host call failed", exc_info=True)
            _reply(sink, _failure(identifier, str(error) or type(error).__name__, "browser_failed"))
        else:
            _reply(sink, {"id": identifier, "ok": True, "value": _encode(value)})

    try:
        browser.close()
    except Exception:  # noqa: BLE001 - the parent is already gone
        pass
    return 0


class _StubBrowser:
    """A browser-shaped double used to test the host plumbing without Chrome.

    It only exists so the protocol, timeout, crash and shutdown paths can be tested
    for real; it never touches a page and is reachable only through an explicit flag.
    """

    def __init__(self, allowed_hosts: Iterable[str] = (), *, headless: bool = False,
                 channel: str | None = None, upstream_proxy: Any = None) -> None:
        self.allowed_hosts = frozenset(allowed_hosts)
        self.channel = channel
        self.default_headless = headless
        self.upstream_proxy = upstream_proxy
        self._running = False
        self.verified = False

    @property
    def running(self) -> bool:
        return self._running

    @property
    def headless(self) -> bool | None:
        return self.default_headless if self._running else None

    def start(self, profile: Any = None, *, headless: bool | None = None) -> dict[str, str]:
        self._running = True
        return {"state": "ready"}

    def close(self) -> dict[str, str]:
        self._running = False
        self.verified = False
        return {"state": "closed"}

    def navigate(self, url: str) -> dict[str, str]:
        if not self._running:
            raise BrowserError("The isolated browser is not running.", code="browser_not_running")
        return {"url": url, "title": "stub"}

    def text_matches(self, text: str, appear: bool, timeout_ms: int) -> bool:
        if not self._running:
            raise BrowserError("The isolated browser is not running.", code="browser_not_running")
        return (text.casefold() in "ready") == appear

    def blob(self) -> bytes:
        return b"\x00stub\xff"

    def echo(self, value: Any = None) -> Any:
        return {"echo": value}

    def slow(self, seconds: float = 5.0) -> dict[str, str]:
        import time

        time.sleep(max(0.0, float(seconds)))
        return {"state": "slow"}

    def explode(self) -> None:
        raise RuntimeError("stub exploded")

    def halt(self) -> None:
        """Exit immediately, which is how a silent driver death looks to the parent."""
        raise SystemExit(7)


def _build_browser(spec: dict[str, Any], *, stub: bool) -> Any:
    allowed = spec.get("allowed_hosts") or []
    if not isinstance(allowed, list):
        raise ValueError("The host allowlist must be a list.")
    headless = spec.get("headless") is True
    channel = spec.get("channel")
    upstream = spec.get("upstream_proxy")
    if stub:
        return _StubBrowser(allowed, headless=headless, channel=channel, upstream_proxy=upstream)
    from pathlib import Path

    root = spec.get("download_root")
    boundary = spec.get("download_boundary")
    return IsolatedBrowser(
        allowed,
        Path(root) if root else None,
        timeout_ms=int(spec.get("timeout_ms", 10_000)),
        headless=headless,
        channel=channel,
        download_boundary=Path(boundary) if boundary else None,
        upstream_proxy=upstream,
    )


def main(argv: list[str] | None = None) -> int:
    _record("entered " + " ".join(sys.argv[1:]))
    parser = argparse.ArgumentParser(prog="gemini-computer-use-browser-host")
    parser.add_argument("--stub", action="store_true", help="serve a stub browser for plumbing tests")
    parser.add_argument("--stall", type=float, default=0.0,
                        help="delay the ready reply, used to test the parent handshake deadline")
    options = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s browser-host %(levelname)s %(message)s")
    # The parent always speaks UTF-8; the inherited console code page must not decide
    # whether a page in another script can be returned.
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    hello = sys.stdin.readline()
    if not hello.strip():
        _reply(sys.stdout, {"ready": False, "error": "The browser host received no configuration."})
        return 2
    try:
        spec = json.loads(hello)
    except ValueError:
        _reply(sys.stdout, {"ready": False, "error": "The browser host received malformed configuration."})
        return 2
    unknown = set(spec) - set(_HANDSHAKE) if isinstance(spec, dict) else set()
    if unknown:
        _reply(sys.stdout, {"ready": False, "error": "The browser host received unknown configuration."})
        return 2

    _record("configuration parsed")
    # Own a kill-on-close Job in this child so the Playwright driver and the browser it
    # launches are reaped with us. The parent kills only this process, so without a Job
    # here the driver and Chrome would be orphaned every time a session ends abruptly.
    if os.name == "nt":
        try:
            from .worker_job import WorkerJob, current_job

            job = WorkerJob()
            job.add_process(os.getpid())
            current_job.set(job)
            _record("own job attached")
        except OSError as error:
            _record("own job unavailable: " + repr(error)[:200])
    try:
        browser = _build_browser(spec, stub=options.stub)
    except Exception as error:  # noqa: BLE001 - the parent needs the reason, not a traceback
        _record("build failed: " + repr(error)[:300])
        _reply(sys.stdout, {"ready": False, "error": str(error)[:400] or type(error).__name__})
        return 2

    if options.stall > 0:
        import time

        time.sleep(options.stall)
    _record("ready")
    _reply(sys.stdout, {"ready": True, "stub": options.stub})
    return serve(browser, sys.stdin, sys.stdout)



if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except BaseException:
        import traceback

        _record("crashed: " + traceback.format_exc()[-800:])
        raise
