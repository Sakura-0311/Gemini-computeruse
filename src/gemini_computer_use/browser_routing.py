"""Startup-only browser routes and conservative navigation classifications."""

import re
from types import MappingProxyType
from urllib.parse import urlsplit

from .browser import BrowserError, _hostname


PROFILE_NAME = re.compile(r"[a-z0-9_-]{1,32}")


class BrowserRoutes:
    def __init__(self, configured, allowed_hosts):
        hosts = frozenset(_hostname(host) for host in allowed_hosts) if configured else frozenset()
        if not isinstance(configured, dict):
            raise ValueError("browser_domain_routes must be a TOML table.")
        routes = {}
        for host, route in configured.items():
            if (not isinstance(host, str) or host not in hosts or not isinstance(route, str)
                    or not PROFILE_NAME.fullmatch(route)):
                raise ValueError("A browser route requires an exact allowed DNS host and a valid route or profile name.")
            routes[host] = route
        self.routes = MappingProxyType(routes)

    def get(self, url):
        try:
            parsed = urlsplit(url)
            if (parsed.scheme == "https" and parsed.username is None and parsed.password is None
                    and parsed.port in {None, 443}):
                return self.routes.get(_hostname(parsed.hostname or ""))
        except (BrowserError, ValueError):
            pass
        return None
