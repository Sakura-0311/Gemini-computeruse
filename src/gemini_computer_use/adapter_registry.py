"""Read local, versioned selector cards for a verified application identity."""

import json
import msvcrt
import os
from pathlib import Path
import re
import stat

from .input_devices import ActionRejected


ADAPTER_KEY = r"^[a-z][a-z0-9_-]{0,31}$"
_DIGEST = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_LIMIT = 65536
_FIELDS = {"name": 240, "automation_id": 128, "control_type": 32}


def _unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _load_adapter(path: Path, identity: tuple[str, str], window_class: str) -> dict | None:
    try:
        from .local_tools import _verify_opened_path

        if path.resolve(strict=True) != path.absolute():
            raise ValueError
        attributes = path.lstat()
        if (not stat.S_ISREG(attributes.st_mode)
                or attributes.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError
        with path.open("rb") as handle:
            opened = os.fstat(handle.fileno())
            if ((opened.st_dev, opened.st_ino) != (attributes.st_dev, attributes.st_ino)
                    or not stat.S_ISREG(opened.st_mode)
                    or opened.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise ValueError
            _verify_opened_path(msvcrt.get_osfhandle(handle.fileno()), path.absolute())
            content = handle.read(_LIMIT + 1)
        if len(content) > _LIMIT:
            raise ValueError
        registry = json.loads(content, object_pairs_hook=_unique_keys)
        if set(registry) != {"version", "profiles"} or type(registry["version"]) is not int or registry["version"] != 1:
            raise ValueError
        profiles = registry["profiles"]
        if not isinstance(profiles, list) or len(profiles) > 128:
            raise ValueError
        matched = None
        seen = set()
        for profile in profiles:
            if (not isinstance(profile, dict)
                    or profile.keys() - {"ui_kind"} != {"executable", "sha256", "window_class", "selectors"}
                    or profile.get("ui_kind", "uia") not in ("uia", "self_drawn_ocr")):
                raise ValueError
            executable = Path(profile["executable"])
            digest, kind, entries = profile["sha256"], profile["window_class"], profile["selectors"]
            if (not executable.is_absolute() or executable.drive.startswith("\\") or not _DIGEST.fullmatch(digest)
                    or not isinstance(kind, str) or not 1 <= len(kind) <= 255
                    or not isinstance(entries, dict) or len(entries) > 64):
                raise ValueError
            marker = (os.path.normcase(str(executable)), digest, kind)
            if marker in seen:
                raise ValueError
            seen.add(marker)
            for alias, criteria in entries.items():
                if (not re.fullmatch(ADAPTER_KEY, alias) or not isinstance(criteria, dict)
                        or not criteria or not criteria.keys() <= _FIELDS.keys()
                        or any(not isinstance(value, str) or not 1 <= len(value) <= _FIELDS[name]
                               for name, value in criteria.items())):
                    raise ValueError
            if marker == (os.path.normcase(identity[0]), identity[1], window_class):
                matched = profile
    except FileNotFoundError:
        matched = None
    except (OSError, RuntimeError, ValueError, TypeError, KeyError):
        raise ActionRejected("The local adapter registry is invalid or unavailable.",
                             code="adapter_registry_invalid") from None
    return matched


def load_adapter_selector(
    path: Path, identity: tuple[str, str], window_class: str, key: str,
) -> tuple[str | None, str | None, str | None]:
    profile = _load_adapter(path, identity, window_class)
    if profile is None or key not in profile["selectors"]:
        raise ActionRejected("No current adapter selector is registered for this window.",
                             code="adapter_selector_missing")
    return tuple(profile["selectors"][key].get(name) for name in _FIELDS)


def requires_ocr(path: Path, identity: tuple[str, str], window_class: str) -> bool:
    profile = _load_adapter(path, identity, window_class)
    return profile is not None and profile.get("ui_kind") == "self_drawn_ocr"
