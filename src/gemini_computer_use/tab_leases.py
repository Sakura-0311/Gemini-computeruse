"""In-memory authorization for the Chromium companion tab."""

from dataclasses import dataclass, replace
import math
import secrets
from threading import RLock
import time


class TabError(RuntimeError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


BROWSER_IMAGES = {"chrome.exe": "chrome", "msedge.exe": "edge"}


@dataclass(frozen=True)
class BrowserIdentity:
    family: str
    image: str
    pid: int
    started: int


@dataclass(frozen=True)
class TabLease:
    token: str
    task: str
    transport: object
    window_lease: str
    origin: str
    expires: float
    mcp_session: str | None = None
    browser: BrowserIdentity | None = None
    tab: int | None = None
    document: str | None = None
    connection: str | None = None
    generation: int = 0
    disconnected: float | None = None
    kind: str = "real_tab"


class TabLeases:
    def __init__(self, clock=time.monotonic):
        self.lock = RLock()
        self.clock = clock
        self.lease = None
        self.pairing = None
        self.stopped = False

    def offer(self, task, transport, window_lease, origin, expires, mcp_session=None, *, browser=None):
        with self.lock:
            if self.stopped:
                raise TabError("emergency_stop")
            self._expire()
            if self.lease:
                raise TabError("tab_lease_busy")
            now = self.clock()
            if expires <= now:
                raise TabError("tab_lease_revoked")
            self.lease = TabLease(secrets.token_urlsafe(24), task, transport, window_lease, origin,
                                  min(expires, now + 300), mcp_session=mcp_session, browser=browser)
            self.pairing = secrets.token_urlsafe(16), now + 60
            return self.pairing[0]

    def _expire(self):
        lease = self.lease
        now = self.clock()
        if lease and (now >= lease.expires
                      or (lease.disconnected is not None and now - lease.disconnected >= 5)
                      or (self.pairing and now >= self.pairing[1])):
            self.revoke()

    def claim(self, pairing, connection, tab, origin, document, *, browser=None):
        with self.lock:
            self._expire()
            lease = self.lease
            if (not lease or not self.pairing or origin != lease.origin
                    or lease.browser != browser
                    or not secrets.compare_digest(pairing.encode(), self.pairing[0].encode())):
                raise TabError("tab_pairing_denied")
            self.pairing = None
            self.lease = replace(lease, connection=connection, tab=tab, document=document, generation=1)
            return self.lease

    def resume(self, token, connection, tab, origin, document, *, browser=None):
        with self.lock:
            self._expire()
            lease = self.lease
            if (not lease or lease.disconnected is None or lease.browser != browser or (token, tab, origin, document)
                    != (lease.token, lease.tab, lease.origin, lease.document)):
                raise TabError("tab_lease_revoked")
            self.lease = replace(lease, connection=connection, generation=lease.generation + 1,
                                 disconnected=None)
            return self.lease

    def current(self, connection=None):
        with self.lock:
            self._expire()
            lease = self.lease
            if (not lease or lease.connection is None or lease.disconnected is not None
                    or (connection is not None and lease.connection != connection)):
                raise TabError("tab_lease_revoked")
            return lease

    def owned(self, token, transport, mcp_session):
        with self.lock:
            self._expire()
            lease = self.lease
            if (lease is None or lease.transport != transport or lease.mcp_session != mcp_session
                    or not secrets.compare_digest(lease.token.encode(), token.encode())):
                raise TabError("tab_lease_revoked")
            return lease

    def document_changed(self, connection, tab, origin, document=None):
        with self.lock:
            lease = self.current(connection)
            if tab != lease.tab or origin != lease.origin:
                self.revoke(connection=connection)
                raise TabError("tab_lease_revoked")
            if document is not None and lease.document is not None:
                raise TabError("tab_protocol_error")
            self.lease = replace(lease, document=document, generation=lease.generation + 1)
            return self.lease

    def disconnect(self, connection):
        with self.lock:
            if self.lease and self.lease.connection == connection and self.lease.disconnected is None:
                self.lease = replace(self.lease, disconnected=self.clock())

    def revoke(self, *, transport=None, task=None, connection=None, mcp_session=None, stop=False):
        with self.lock:
            self.stopped |= stop
            lease = self.lease
            if lease and ((transport is None or lease.transport == transport)
                          and (task is None or lease.task == task)
                          and (connection is None or lease.connection == connection)
                          and (mcp_session is None or lease.mcp_session == mcp_session)):
                self.lease = self.pairing = None


def physical_point(rect, viewport, point):
    """Map a verified top-level CSS viewport into its physical UIA rectangle."""
    try:
        left, top, right, bottom = rect
        width, height, dpr, scale, offset_x, offset_y = viewport
        x, y = point
        if not all(type(value) in (int, float) and math.isfinite(value)
                   for value in (*rect, *viewport, *point)):
            raise ValueError
        if (scale != 1 or offset_x != 0 or offset_y != 0 or not 0.5 <= dpr <= 8
                or not 0 <= x < width or not 0 <= y < height
                or abs((right - left) - width * dpr) > max(2, dpr)
                or abs((bottom - top) - height * dpr) > max(2, dpr)):
            raise ValueError
        px, py = round(left + x * dpr), round(top + y * dpr)
        if not left <= px < right or not top <= py < bottom:
            raise ValueError
        return px, py
    except (TypeError, ValueError, OverflowError):
        raise TabError("viewport_unverified") from None
