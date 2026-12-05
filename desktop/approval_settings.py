"""Save the connection console's approval selections in its normal startup TOML."""

import json
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
import tomllib

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "src"))
from gemini_computer_use.approval_settings import ApprovalSettings, SCOPES


APPROVAL_KEYS = {"approval_mode", "approval_scopes"}


def preference(config: dict) -> dict:
    if not isinstance(config, dict):
        raise ValueError("Invalid approval settings.")
    settings = ApprovalSettings.from_config(config)
    return {
        "approval_mode": settings.mode,
        "approval_scopes": {key: key in settings.scopes for key in sorted(SCOPES)},
    }


def _without_approval(source: str) -> str:
    """Identify TOML statements without interpreting the text inside multiline values."""
    kept = []
    statement = []
    table = None
    for line in source.splitlines(keepends=True):
        if not statement and (not line.strip() or line.lstrip().startswith("#")):
            kept.append(line)
            continue
        statement.append(line)
        text = "".join(statement)
        try:
            fields = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            continue
        if text.lstrip().startswith("["):
            table = next(iter(fields))
            remove = table in APPROVAL_KEYS
        else:
            remove = table in APPROVAL_KEYS or (table is None and not APPROVAL_KEYS.isdisjoint(fields))
        if not remove:
            kept.append(text)
        statement.clear()
    if statement:
        raise ValueError("Could not locate approval settings in the existing TOML.")
    return "".join(kept)


def _same_settings(first, second) -> bool:
    # Comparing the parsed values detects edits outside the approval fields. NaN
    # is a valid TOML float and its repr is stable even though it compares unequal.
    return repr(first) == repr(second)


def _replace_preference(source: str, selected: dict) -> str:
    previous = tomllib.loads(source)
    retained = {key: value for key, value in previous.items() if key not in APPROVAL_KEYS}
    newline = "\r\n" if "\r\n" in source else "\n"
    scopes = ", ".join(f"{key} = {str(value).lower()}" for key, value in selected["approval_scopes"].items())
    approval = newline.join((f'approval_mode = "{selected["approval_mode"]}"',
                             f"approval_scopes = {{ {scopes} }}", ""))
    body = _without_approval(source) if not APPROVAL_KEYS.isdisjoint(previous) else source
    updated = approval + body
    candidate = tomllib.loads(updated)
    if preference(candidate) != selected or not _same_settings(
        {key: value for key, value in candidate.items() if key not in APPROVAL_KEYS}, retained,
    ):
        raise ValueError("Other settings cannot be preserved in this TOML.")
    return updated


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def save(path: Path, config: dict) -> dict:
    selected = preference(config)
    previous = _read(path)
    source = (previous or b"").decode("utf-8")
    # Leave formatting and bytes alone when the current selections already match.
    if preference(tomllib.loads(source)) == selected:
        return selected
    encoded = _replace_preference(source, selected).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(mode="wb", prefix=".approval-", suffix=".tmp", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        if _read(path) != previous:
            raise OSError("Settings changed while saving.")
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return selected


def main() -> int:
    path = PROJECT / ".state" / "config.toml"
    try:
        if sys.argv[1:] == ["read"]:
            selected = preference(tomllib.loads((_read(path) or b"").decode("utf-8")))
        elif sys.argv[1:] == ["write"]:
            selected = save(path, json.load(sys.stdin))
        else:
            return 2
    except (OSError, ValueError):
        return 1
    print(json.dumps(selected, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
