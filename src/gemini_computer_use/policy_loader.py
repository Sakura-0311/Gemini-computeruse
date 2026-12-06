"""Frozen policy loading, path-boundary validation and redaction."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any

__all__ = ["PolicyError", "load_policy", "validate_path", "redact_text"]

SCHEMA_VERSION = "1.1.1"
REQUIRED_POLICY_PRECEDENCE = "most_restrictive_wins"

_REQUIRED_SECTIONS = (
    "schema_version",
    "policy_precedence",
    "global_guardrails",
    "clients_and_sessions",
    "audit_and_redaction",
    "filesystem_scope",
    "clipboard_and_env_policy",
    "powershell_policy",
    "browser_policy",
    "tool_profiles",
)

_REQUIRED_FILESYSTEM_FIELDS = (
    "workspace_root",
    "mounted_read_write_roots",
    "mounted_read_only_roots",
    "hard_deny_paths",
)

_TRAVERSAL = re.compile(r"(?:^|[\\/])\.\.(?:[\\/]|$)")
_NULL_BYTE = "\x00"


class PolicyError(ValueError):
    """Raised when policy is invalid or a path violates the policy boundary."""


def _missing(container: Any, key: str) -> bool:
    if not isinstance(container, dict) or key not in container:
        return True
    value = container[key]
    if value is None:
        return True
    return isinstance(value, (str, list, dict, tuple, set)) and len(value) == 0


def _expand(value: str) -> str:
    """Expand environment variables and the user home before any path logic."""
    return os.path.expandvars(os.path.expanduser(value))


def _as_path(value: str, workspace_root: Path) -> Path:
    expanded = _expand(value)
    candidate = Path(expanded)
    if not candidate.is_absolute():
        candidate = workspace_root / candidate
    return candidate


def load_policy(path: str | Path | None = None) -> dict[str, Any]:
    """Load and strictly validate policy.json. Fails closed on any defect."""
    if path is not None:
        policy_path = Path(path)
    else:
        repo_policy = Path(__file__).resolve().parents[2] / "policy.json"
        policy_path = repo_policy if repo_policy.is_file() else Path(__file__).with_name("default_policy.json")
    try:
        data = json.loads(policy_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise PolicyError(f"cannot load policy file {policy_path.name}: {error}") from error
    if not isinstance(data, dict):
        raise PolicyError("policy root must be a JSON object")

    for section in _REQUIRED_SECTIONS:
        if _missing(data, section):
            raise PolicyError(f"missing required policy field: {section}")
        if section not in {"schema_version", "policy_precedence"} and not isinstance(data[section], dict):
            raise PolicyError(f"policy section {section} must be an object")
    if data["schema_version"] != SCHEMA_VERSION:
        raise PolicyError(f"schema_version must be {SCHEMA_VERSION}, got {data['schema_version']!r}")
    if data["policy_precedence"] != REQUIRED_POLICY_PRECEDENCE:
        raise PolicyError(
            f"policy_precedence must be {REQUIRED_POLICY_PRECEDENCE!r}, "
            f"got {data['policy_precedence']!r}"
        )

    filesystem = data["filesystem_scope"]
    for field in _REQUIRED_FILESYSTEM_FIELDS:
        if field not in filesystem or filesystem[field] is None:
            raise PolicyError(f"missing required filesystem_scope field: {field}")
    if not isinstance(filesystem["workspace_root"], str) or not filesystem["workspace_root"].strip():
        raise PolicyError("filesystem_scope.workspace_root must be a string")
    for field in ("mounted_read_write_roots", "mounted_read_only_roots", "hard_deny_paths"):
        values = filesystem[field]
        if not isinstance(values, list) or any(not isinstance(item, str) or not item.strip() for item in values):
            raise PolicyError(f"filesystem_scope.{field} must be an array of strings")
    if not filesystem["hard_deny_paths"]:
        raise PolicyError("filesystem_scope.hard_deny_paths must not be empty")

    patterns = data["audit_and_redaction"].get("redaction_patterns")
    if not isinstance(patterns, list) or not patterns:
        raise PolicyError("audit_and_redaction.redaction_patterns must be a non-empty array")
    for index, item in enumerate(patterns):
        if not isinstance(item, dict) or not isinstance(item.get("pattern"), str):
            raise PolicyError(f"redaction_patterns[{index}] must define a string pattern")
        try:
            re.compile(item["pattern"])
        except re.error as error:
            raise PolicyError(f"invalid redaction pattern at index {index}: {error}") from error
        replacement = item.get("replacement", "<REDACTED>")
        if not isinstance(replacement, str):
            raise PolicyError(f"redaction_patterns[{index}].replacement must be a string")

    return data


def _resolved_roots(policy: dict[str, Any]) -> tuple[Path, list[Path], list[Path], list[Path]]:
    filesystem = policy["filesystem_scope"]
    workspace = _as_path(filesystem["workspace_root"], Path(filesystem["workspace_root"]))
    workspace = workspace.resolve(strict=False)
    writable = [
        _as_path(item, workspace).resolve(strict=False)
        for item in filesystem["mounted_read_write_roots"]
    ]
    readonly = [
        _as_path(item, workspace).resolve(strict=False)
        for item in filesystem["mounted_read_only_roots"]
    ]
    denied = [
        _as_path(item, workspace).resolve(strict=False)
        for item in filesystem["hard_deny_paths"]
    ]
    return workspace, writable, readonly, denied


def validate_path(path: str | Path, mode: str = "read", policy: dict[str, Any] | None = None) -> Path:
    """Normalize, resolve and authorize a path against the loaded policy.

    Rejects ``..`` traversal, symlink/junction escape, hard-denied locations and
    anything outside the workspace or the mounted roots allowed for ``mode``.
    Returns the resolved absolute path on success.
    """
    if mode not in ("read", "write"):
        raise PolicyError(f"mode must be 'read' or 'write', got {mode!r}")
    policy = policy if policy is not None else load_policy()
    workspace, writable, readonly, denied = _resolved_roots(policy)

    raw = _expand(str(path))
    if not raw or _NULL_BYTE in raw:
        raise PolicyError("path must be a non-empty string without NUL bytes")
    if _TRAVERSAL.search(raw):
        raise PolicyError(f"path traversal is not allowed: {path!s}")

    candidate = _as_path(raw, workspace)
    try:
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError) as error:
        raise PolicyError(f"cannot resolve path {path!s}: {error}") from error

    for root in denied:
        if resolved.is_relative_to(root):
            raise PolicyError(f"path is in a hard-denied location: {resolved}")

    allowed = [workspace, *writable, *readonly] if mode == "read" else [workspace, *writable]
    if not any(resolved.is_relative_to(root) for root in allowed):
        raise PolicyError(f"path is outside the allowed {mode} roots: {resolved}")
    return resolved


def redact_text(text: str, policy: dict[str, Any] | None = None) -> str:
    """Replace secrets in ``text`` using audit_and_redaction.redaction_patterns."""
    if not isinstance(text, str):
        raise PolicyError("redact_text expects a string")
    policy = policy if policy is not None else load_policy()
    result = text
    for item in policy["audit_and_redaction"]["redaction_patterns"]:
        result = re.sub(
            item["pattern"],
            item.get("replacement", "<REDACTED>"),
            result,
        )
    return result
