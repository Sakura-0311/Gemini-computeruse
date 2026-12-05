"""Startup-only approval mode and MCP permission scopes."""

from dataclasses import dataclass


SCOPES = frozenset({
    "window_grants", "app_launch", "clipboard_read", "clipboard_write",
    "destructive_delete", "sensitive_actions", "browser", "shell", "filesystem",
})


@dataclass(frozen=True, slots=True)
class ApprovalSettings:
    mode: str = "interactive"
    scopes: frozenset[str] = frozenset()

    @classmethod
    def from_config(cls, config) -> "ApprovalSettings":
        mode = config.get("approval_mode", "interactive")
        if mode not in ("interactive", "scope_only"):
            raise ValueError('approval_mode must be "interactive" or "scope_only".')
        scopes = config.get("approval_scopes", {})
        if not isinstance(scopes, dict) or any(
            name not in SCOPES or type(selected) is not bool for name, selected in scopes.items()
        ):
            raise ValueError("approval_scopes must contain known scope names with boolean values.")
        return cls(mode, frozenset(name for name, selected in scopes.items() if selected))

    @property
    def scope_only(self) -> bool:
        return self.mode == "scope_only"
