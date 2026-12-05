"""Dispatch browser leases by server-owned kind."""

from dataclasses import dataclass
from secrets import compare_digest


@dataclass(frozen=True)
class IsolatedLease:
    token: str
    task: str
    transport: object
    kind = "isolated"


class BrowserExecutors:
    def __init__(self, isolated, real_tab):
        self._executors = {"isolated": isolated, "real_tab": real_tab}

    def resolve(self, record, token, transport):
        if (record is None or record.transport != transport
                or not compare_digest(record.token.encode(), token.encode())):
            return None
        return self._executors[record.kind]
