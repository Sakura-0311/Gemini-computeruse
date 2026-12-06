"""Validate startup registration against the local policy and tool catalog."""

import json
from pathlib import Path
import re

from .policy_loader import PolicyError, load_policy
from .state import LocalState


_GROUPS = frozenset({"desktop_core", "background_uia", "browser_isolated", "system_power"})
REAL_TAB_PROFILE = "gemini_v1_real_tab"
REAL_TAB_GROUP = "browser_real_tab"
_ESSENTIAL = frozenset({
    "get_status", "get_audit_log", "emergency_stop", "end_desktop_session",
    "agent_register", "hub_lock", "hub_mail", "hub_task", "hub_dispatch",
})
_COMPACT = frozenset({
    "get_status", "list_windows", "select_window", "observe_window", "read_window_ocr",
    "click_element", "click", "batch_actions", "end_desktop_session",
    "agent_register", "hub_lock", "hub_mail", "hub_task", "hub_dispatch",
})
_OPTIONAL = frozenset({"browser_run", "paste_text", "workspace_read", "workspace_write"})
_TEMPLATE_NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}\Z")


class ToolProfile:
    def __init__(self, name: str, groups: frozenset[str], catalog: dict, template: str,
                 optional: frozenset[str] = frozenset()) -> None:
        self.name = name
        self.groups = groups
        self.catalog = catalog
        self.template = template
        self.optional = optional
        self._seen: set[str] = set()

    @classmethod
    def load(cls, state: LocalState) -> "ToolProfile":
        policy = load_policy()["tool_profiles"]
        profiles = policy.get("profiles")
        default = policy.get("active_profile")
        if not isinstance(profiles, dict) or not isinstance(default, str) or default not in profiles:
            raise PolicyError("Configure a defined active tool profile in policy.json.")
        normalized = {}
        for label, groups in profiles.items():
            if (not isinstance(groups, list) or not groups
                    or any(not isinstance(group, str) or group not in _GROUPS for group in groups)
                    or len(set(groups)) != len(groups)):
                raise PolicyError(f"Invalid tool groups in profile {label!r}.")
            normalized[label] = frozenset(groups)
        if normalized.get("gemini_v1_full") != _GROUPS:
            raise PolicyError("gemini_v1_full must contain the four frozen tool groups.")
        normalized[REAL_TAB_PROFILE] = _GROUPS | {REAL_TAB_GROUP}
        name = state.config.get("tool_profile", default)
        if not isinstance(name, str) or name not in normalized:
            raise PolicyError("The local tool_profile must name a profile declared in policy.json.")
        try:
            catalog = json.loads(Path(__file__).with_name("tool_descriptions.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise PolicyError("The MCP tool description catalog is unavailable.") from error
        if (not isinstance(catalog, dict) or not _ESSENTIAL <= catalog.keys()
                or any(not isinstance(entry, dict) or not isinstance(entry.get("group"), str)
                       or entry["group"] not in _GROUPS | {REAL_TAB_GROUP}
                       or not isinstance(entry.get("description"), str) or not entry["description"].strip()
                       for entry in catalog.values())):
            raise PolicyError("Each MCP tool requires a supported group and a nonempty description.")
        if name != REAL_TAB_PROFILE:
            catalog = {key: entry for key, entry in catalog.items() if entry["group"] != REAL_TAB_GROUP}
        template = state.config.get("tool_description_template", "gemini")
        if not isinstance(template, str) or _TEMPLATE_NAME.fullmatch(template) is None:
            raise PolicyError("tool_description_template requires a simple template name.")
        if template != "gemini":
            path = state.folder / "tool-descriptions" / f"{template}.json"
            try:
                with path.open(encoding="utf-8") as source:
                    content = source.read(131_073)
                if len(content) > 131_072:
                    raise ValueError
                override = json.loads(content)
            except (OSError, ValueError) as error:
                raise PolicyError(f"The local tool description template {template!r} could not be loaded.") from error
            required = {key for key, entry in catalog.items() if entry["group"] != REAL_TAB_GROUP}
            if (not isinstance(override, dict) or not required - _OPTIONAL - {"batch_actions"} <= override.keys()
                    or not override.keys() <= catalog.keys()
                    or any(not isinstance(value, str) or not value.strip() or len(value) > 4096
                           for value in override.values())):
                raise PolicyError("A template must supply a description for every catalog tool.")
            catalog = {tool: {**entry, "description": override.get(tool, entry["description"])}
                       for tool, entry in catalog.items()}
        optional = set()
        if state.config.get("enable_compact_browser") is True and state.config.get("browser_allowed_hosts"):
            optional.add("browser_run")
        if state.config.get("enable_compact_workspace") is True and state.config.get("workspace_mounts"):
            optional.update({"workspace_read", "workspace_write"})
        if (name == "gemini_v1_full" and state.config.get("enable_private_paste_tool") is True
                and state.config.get("enable_clipboard_tools") is True):
            optional.add("paste_text")
        return cls(name, normalized[name], catalog, template, frozenset(optional))

    def entry(self, tool: str) -> dict:
        if tool in self._seen or tool not in self.catalog:
            raise PolicyError(f"Unexpected or duplicate MCP tool registration: {tool}.")
        self._seen.add(tool)
        return self.catalog[tool]

    def enabled(self, tool: str) -> bool:
        if tool in _OPTIONAL:
            return tool in self.optional
        if self.name == "gemini_v1_compact":
            return tool in _COMPACT
        return tool in _ESSENTIAL or self.catalog[tool]["group"] in self.groups

    def verify_registration(self) -> None:
        if self._seen != self.catalog.keys():
            raise PolicyError("The MCP tool catalog does not match the adapter's registered handlers.")
