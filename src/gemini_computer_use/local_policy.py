"""Owner-managed approvals layered on top of existing application policy."""

from dataclasses import dataclass
import json
import os
from pathlib import Path, PureWindowsPath
import re

_HOSTNAME = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")


@dataclass(frozen=True)
class LocalPolicy:
    mode: str = "prompt"
    auto_approve_processes: frozenset[str] = frozenset()
    session_grant_for_unknown_process: bool = False
    allowed_write_dirs: frozenset[Path] = frozenset()
    auto_approve_browser_start: bool = False
    browser_allowed_domains: frozenset[str] = frozenset()

    def auto_approves_browser_start(self, hosts: list[str] | set[str] | tuple[str, ...]) -> bool:
        """True only when every host the run needs is inside the static allow list."""
        requested = {host.strip().casefold() for host in hosts if isinstance(host, str) and host.strip()}
        return bool(
            self.auto_approve_browser_start and requested and requested <= self.browser_allowed_domains
        )


def service_policy_path(state: Path) -> Path:
    if configured := os.environ.get("GEMINI_CU_HOME"):
        path = Path(configured)
        if not path.is_absolute():
            raise ValueError("GEMINI_CU_HOME must be an absolute local path.")
        return path / "policy.json"
    existing = state / "policy.json"
    if existing.is_file():
        return existing
    unified = Path(os.environ["LOCALAPPDATA"]) / "GeminiComputerUseMCP" / "policy.json"
    if unified.is_file():
        return unified
    legacy = Path(os.environ["LOCALAPPDATA"]) / "GeminiComputerUse" / "policy.json"
    if legacy.is_file():
        return legacy
    return unified


def initialize_policy(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as target:
            json.dump({
                "version": 1,
                "local_approval_mode": "policy_auto",
                "auto_approve_processes": ["Notepad.exe", "explorer.exe", "chrome.exe", "msedge.exe", "Code.exe"],
                "session_grant_for_unknown_process": True,
                "allowed_write_dirs": [],
                "auto_approve_browser_start": False,
                "browser_allowed_domains": [],
            }, target, indent=2)
            target.write("\n")
    except FileExistsError:
        pass


def load_local_policy(path: Path) -> LocalPolicy:
    try:
        with path.open("rb") as source:
            raw = source.read(32769)
        if len(raw) > 32768:
            return LocalPolicy()
        data = json.loads(raw.decode("utf-8-sig"))
        if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
            return LocalPolicy()
        if data.get("local_approval_mode") != "policy_auto":
            return LocalPolicy()
        apps = data.get("auto_approve_processes", [])
        roots = data.get("allowed_write_dirs", [])
        session = data.get("session_grant_for_unknown_process", False)
        if (not isinstance(apps, list) or not isinstance(roots, list) or type(session) is not bool
                or not all(isinstance(name, str) and name.casefold().endswith(".exe")
                           and PureWindowsPath(name).name == name and "*" not in name and "?" not in name for name in apps)
                or not all(isinstance(root, str) and PureWindowsPath(root).is_absolute()
                           and ".." not in PureWindowsPath(root).parts for root in roots)):
            return LocalPolicy()
        # The prompt-free start switch is optional and stays off unless both keys are well formed.
        auto_start = data.get("auto_approve_browser_start", False)
        domains = data.get("browser_allowed_domains", [])
        if (type(auto_start) is not bool or not isinstance(domains, list)
                or not all(isinstance(domain, str) and _HOSTNAME.fullmatch(domain.strip().casefold())
                           for domain in domains)):
            auto_start, domains = False, []
        return LocalPolicy("policy_auto", frozenset(name.casefold() for name in apps),
                           session, frozenset(Path(root) for root in roots),
                           auto_start, frozenset(domain.strip().casefold() for domain in domains))
    except (OSError, ValueError):
        return LocalPolicy()
