"""Safe GitHub Releases hot-updater with SHA256 verification, detached replacement, and rollback."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener
import zipfile

from . import VERSION
from .oauth import _atomic_write_bytes, default_oauth_clients_path, default_user_data_dir

DEFAULT_GITHUB_REPO = "Sakura-0311/Gemini-computeruse"
_USER_AGENT = "Gemini-ComputerUse-MCP-Updater/1.0"
_VERSION_RE = re.compile(r"^v?(\d+(?:\.\d+)*)(?:[-+].*)?$", re.IGNORECASE)
UPDATE_CHECK_TIMEOUT_SECONDS = 4.0
UPDATE_CHECK_INTERVAL_SECONDS = 24 * 3600
_LOGGER = logging.getLogger(__name__)
SUPPORTED_LOCALES = (
    "zh-CN",
    "zh-TW",
    "en-US",
    "ja-JP",
    "ko-KR",
    "fr-FR",
    "de-DE",
    "it-IT",
    "ru-RU",
)
FALLBACK_LOCALE = "en-US"

# Relative top-level or filename patterns that must NEVER be overwritten or deleted during update.
PRESERVED_TOP_LEVEL_DIRS = frozenset({
    ".state",
    ".venv",
    ".venv-external-attempt",
    "dist",
    "work",
})
PRESERVED_FILENAMES = frozenset({
    "policy.json",
    "mcp-endpoint.json",
    "oauth-clients.json",
    ".env",
})
PRESERVED_SUFFIXES = (".dpapi", ".log", ".key", ".pem", ".sqlite", ".sqlite3", ".db")


@dataclass(frozen=True)
class ReleaseInfo:
    version: str
    tag_name: str
    zip_url: str
    zip_name: str
    sha256_url: str
    html_url: str = ""


def parse_version(version_str: str) -> tuple[int, ...]:
    """Parse a semantic version string (with optional leading 'v') into an integer tuple."""
    match = _VERSION_RE.fullmatch(version_str.strip())
    if not match:
        raise ValueError(f"Invalid version string: {version_str!r}")
    return tuple(int(part) for part in match.group(1).split("."))


def is_newer_version(remote_version: str, local_version: str = VERSION) -> bool:
    """Return True only if remote_version is strictly greater than local_version."""
    remote = parse_version(remote_version)
    local = parse_version(local_version)
    length = max(len(remote), len(local))
    remote_padded = remote + (0,) * (length - len(remote))
    local_padded = local + (0,) * (length - len(local))
    return remote_padded > local_padded


def default_update_log_path() -> Path:
    return (default_user_data_dir() / "update.log").resolve()


def default_update_state_path() -> Path:
    return (default_user_data_dir() / "update-state.json").resolve()


def is_update_check_disabled(state_config: dict | object | None = None, *, user_data_dir: Path | None = None) -> bool:
    """Return True when automatic update checks are disabled by env or config."""
    env_flag = os.environ.get("GEMINI_MCP_DISABLE_UPDATE_CHECK", "").strip().lower()
    if env_flag in {"1", "true", "yes", "on"}:
        return True
    if state_config is not None and hasattr(state_config, "get"):
        if state_config.get("disable_update_check") is True:
            return True
    cfg_path = (user_data_dir or default_user_data_dir()) / "config.toml"
    if cfg_path.is_file():
        try:
            loaded = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
            if loaded.get("disable_update_check") is True:
                return True
        except (OSError, ValueError):
            pass
    return False


def can_trigger_update(control_activity: str) -> tuple[bool, str]:
    """Allow automatic/manual update installation only when control_activity is idle."""
    if control_activity == "idle":
        return True, ""
    return (
        False,
        f"当前服务处于 {control_activity} 状态（存在活跃或未结束的任务），请等待当前任务完成并恢复 idle 后再执行更新。",
    )


def _http_get_with_headers(
    url: str,
    *,
    accept: str = "application/octet-stream",
    timeout: float = 30.0,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    parsed = urlsplit(url)
    if parsed.scheme == "file":
        from urllib.request import url2pathname
        return 200, {}, Path(url2pathname(parsed.path)).read_bytes()
    if parsed.scheme not in {"https", "http"}:
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme!r}")
    req_headers = {"Accept": accept, "User-Agent": _USER_AGENT}
    if headers:
        req_headers.update(headers)
    req = Request(url, headers=req_headers)
    opener = build_opener(ProxyHandler({})) if parsed.hostname in {"127.0.0.1", "localhost"} else build_opener()
    try:
        with opener.open(req, timeout=timeout) as resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return int(resp.status), resp_headers, resp.read()
    except HTTPError as exc:
        if exc.code == 304:
            resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
            return 304, resp_headers, b""
        raise RuntimeError(f"Failed to fetch {url}: HTTP {exc.code}") from exc
    except (URLError, OSError, TimeoutError) as exc:
        raise RuntimeError(f"Failed to fetch {url}: {exc}") from exc


def _http_get_bytes(url: str, *, accept: str = "application/octet-stream", timeout: float = 30.0) -> bytes:
    _, _, body = _http_get_with_headers(url, accept=accept, timeout=timeout)
    return body


def normalize_supported_locale(candidate: str | None) -> str | None:
    """Normalize a locale tag into one of SUPPORTED_LOCALES, or return None."""
    if not candidate or not isinstance(candidate, str):
        return None
    normalized = candidate.strip().replace("_", "-")
    if not normalized:
        return None
    for loc in SUPPORTED_LOCALES:
        if loc.lower() == normalized.lower():
            return loc
    lowered = normalized.lower()
    if lowered.startswith("zh-"):
        if any(tok in lowered for tok in ("hant", "-tw", "-hk", "-mo")):
            return "zh-TW"
        return "zh-CN"
    primary = lowered.split("-", 1)[0]
    primary_map = {
        "zh": "zh-CN",
        "en": "en-US",
        "ja": "ja-JP",
        "ko": "ko-KR",
        "fr": "fr-FR",
        "de": "de-DE",
        "it": "it-IT",
        "ru": "ru-RU",
    }
    return primary_map.get(primary)


def _read_locale_marker(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict):
            return normalize_supported_locale(data.get("locale"))
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    return None


def _detect_os_locale() -> str | None:
    if sys.platform == "win32":
        try:
            import ctypes
            import locale as py_locale

            lang_id = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            win_tag = py_locale.windows_locale.get(lang_id)
            resolved = normalize_supported_locale(win_tag)
            if resolved:
                return resolved
        except Exception:
            pass
    try:
        import locale as py_locale

        lang, _ = py_locale.getlocale()
        resolved = normalize_supported_locale(lang)
        if resolved:
            return resolved
    except Exception:
        pass
    for env_key in ("LC_ALL", "LC_MESSAGES", "LANG"):
        raw = os.environ.get(env_key, "").split(".", 1)[0]
        resolved = normalize_supported_locale(raw)
        if resolved:
            return resolved
    return None


def resolve_active_locale(
    *,
    preferred_locale: str | None = None,
    user_data_dir: Path | None = None,
    install_dir: Path | None = None,
) -> str:
    """Resolve active UI locale using desktop priority: preference -> package-locale -> OS UI -> en-US."""
    explicit = normalize_supported_locale(preferred_locale)
    if explicit:
        return explicit
    data_dir = (user_data_dir or default_user_data_dir()).resolve()
    pref = _read_locale_marker(data_dir / "ui-preferences.json")
    if pref:
        return pref
    pkg_dir = install_dir.resolve() if install_dir is not None else Path(__file__).resolve().parents[2]
    packaged = _read_locale_marker(pkg_dir / "package-locale.json")
    if packaged:
        return packaged
    os_loc = _detect_os_locale()
    if os_loc:
        return os_loc
    return FALLBACK_LOCALE


def _select_zip_asset(assets: list[dict], preferred_locale: str | None) -> dict | None:
    zip_assets = [
        asset for asset in assets
        if isinstance(asset, dict)
        and str(asset.get("name", "")).lower().endswith(".zip")
        and asset.get("browser_download_url")
    ]
    if not zip_assets:
        return None

    candidate_suffixes: list[str] = []
    if preferred_locale:
        candidate_suffixes.append(f"-win64-{preferred_locale.lower()}.zip")
    candidate_suffixes.extend([
        "-win64-en-us.zip",
        "-win64-zh-cn.zip",
        "-win64.zip",
    ])
    for suffix in candidate_suffixes:
        for asset in zip_assets:
            if str(asset.get("name", "")).lower().endswith(suffix):
                return asset
    return zip_assets[0]


def _parse_release_payload(
    data: dict,
    *,
    preferred_locale: str | None = None,
    user_data_dir: Path | None = None,
    install_dir: Path | None = None,
) -> ReleaseInfo:
    if not isinstance(data, dict):
        raise ValueError("Release metadata must be a JSON object.")

    tag_name = str(data.get("tag_name", "")).strip()
    if not tag_name:
        raise ValueError("Release metadata missing tag_name.")
    version = tag_name.lstrip("vV")
    parse_version(version)

    assets = data.get("assets", [])
    if not isinstance(assets, list):
        raise ValueError("Release metadata assets must be a list.")

    active_locale = resolve_active_locale(
        preferred_locale=preferred_locale,
        user_data_dir=user_data_dir,
        install_dir=install_dir,
    )
    zip_asset = _select_zip_asset(assets, active_locale)
    sha_asset = None
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name", ""))
        lower = name.lower()
        if lower == "sha256sums.txt":
            sha_asset = asset
        elif (lower == "sha256sums" or lower.endswith(".sha256")) and (
            sha_asset is None or str(sha_asset.get("name", "")).lower() != "sha256sums.txt"
        ):
            sha_asset = asset

    if zip_asset is None or not zip_asset.get("browser_download_url"):
        raise ValueError("Release does not contain a .zip asset.")
    if sha_asset is None or not sha_asset.get("browser_download_url"):
        raise ValueError("Release does not contain a SHA256SUMS.txt or .sha256 checksum asset.")

    return ReleaseInfo(
        version=version,
        tag_name=tag_name,
        zip_url=str(zip_asset["browser_download_url"]),
        zip_name=str(zip_asset["name"]),
        sha256_url=str(sha_asset["browser_download_url"]),
        html_url=str(data.get("html_url", "")),
    )


def fetch_latest_release(
    *,
    repo: str | None = None,
    release_api_url: str | None = None,
    timeout: float = 15.0,
    preferred_locale: str | None = None,
    user_data_dir: Path | None = None,
    install_dir: Path | None = None,
) -> ReleaseInfo:
    """Query GitHub Releases API (or a custom release JSON URL) for the latest release."""
    target_repo = (repo or os.environ.get("GEMINI_MCP_GITHUB_REPO") or DEFAULT_GITHUB_REPO).strip()
    url = release_api_url or f"https://api.github.com/repos/{target_repo}/releases/latest"
    raw = _http_get_bytes(url, accept="application/vnd.github+json", timeout=timeout)
    data = json.loads(raw.decode("utf-8"))
    return _parse_release_payload(
        data,
        preferred_locale=preferred_locale,
        user_data_dir=user_data_dir,
        install_dir=install_dir,
    )


def _load_update_state(state_path: Path) -> dict:
    if not state_path.is_file():
        return {}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, json.JSONDecodeError):
        return {}


def _save_update_state(state_path: Path, state: dict) -> None:
    try:
        _atomic_write_bytes(state_path, json.dumps(state, ensure_ascii=False, indent=2).encode("utf-8"))
    except OSError:
        pass


def check_release_with_etag(
    *,
    repo: str | None = None,
    release_api_url: str | None = None,
    state_path: Path | None = None,
    timeout: float = UPDATE_CHECK_TIMEOUT_SECONDS,
    local_version: str = VERSION,
    preferred_locale: str | None = None,
    user_data_dir: Path | None = None,
    install_dir: Path | None = None,
) -> dict:
    """Check GitHub Releases using persisted ETag/If-None-Match (304 avoids quota burn)."""
    resolved_state_path = (state_path or default_update_state_path()).resolve()
    cached = _load_update_state(resolved_state_path)
    target_repo = (repo or os.environ.get("GEMINI_MCP_GITHUB_REPO") or DEFAULT_GITHUB_REPO).strip()
    url = release_api_url or f"https://api.github.com/repos/{target_repo}/releases/latest"
    active_locale = resolve_active_locale(
        preferred_locale=preferred_locale,
        user_data_dir=user_data_dir or resolved_state_path.parent,
        install_dir=install_dir,
    )

    req_headers: dict[str, str] = {}
    etag = cached.get("etag")
    if (
        isinstance(etag, str)
        and etag.strip()
        and str(cached.get("locale", "")).lower() == active_locale.lower()
    ):
        req_headers["If-None-Match"] = etag.strip()

    status, resp_headers, body = _http_get_with_headers(
        url, accept="application/vnd.github+json", timeout=timeout, headers=req_headers
    )
    now_ts = int(time.time())
    if status == 304:
        cached["last_checked_at"] = now_ts
        latest_ver = cached.get("latest_version")
        cached["update_available"] = bool(latest_ver and is_newer_version(str(latest_ver), local_version))
        _save_update_state(resolved_state_path, cached)
        return {**cached, "not_modified": True}

    data = json.loads(body.decode("utf-8"))
    release = _parse_release_payload(
        data,
        preferred_locale=active_locale,
        user_data_dir=user_data_dir or resolved_state_path.parent,
        install_dir=install_dir,
    )
    new_etag = resp_headers.get("etag") or etag or ""
    update_available = is_newer_version(release.version, local_version)
    state = {
        "etag": new_etag,
        "locale": active_locale,
        "last_checked_at": now_ts,
        "latest_version": release.version,
        "tag_name": release.tag_name,
        "update_available": update_available,
        "release_url": release.html_url,
        "zip_url": release.zip_url,
        "zip_name": release.zip_name,
        "sha256_url": release.sha256_url,
    }
    _save_update_state(resolved_state_path, state)
    return {**state, "not_modified": False}


class UpdateMonitor:
    """Non-blocking startup + 24h background GitHub Release checker with ETag persistence."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        state_config: dict | object | None = None,
        state_path: Path | None = None,
        user_data_dir: Path | None = None,
        install_dir: Path | None = None,
        preferred_locale: str | None = None,
        repo: str | None = None,
        release_api_url: str | None = None,
        local_version: str = VERSION,
        check_timeout: float = UPDATE_CHECK_TIMEOUT_SECONDS,
        interval_seconds: float = UPDATE_CHECK_INTERVAL_SECONDS,
    ) -> None:
        self._state_path = (state_path or default_update_state_path()).resolve()
        self._user_data_dir = user_data_dir
        self._install_dir = install_dir
        self._preferred_locale = preferred_locale
        self._disabled = (not enabled) or is_update_check_disabled(state_config, user_data_dir=user_data_dir)
        self._repo = repo
        self._release_api_url = release_api_url
        self._local_version = local_version
        self._timeout = min(float(check_timeout), UPDATE_CHECK_TIMEOUT_SECONDS)
        self._interval = max(1.0, float(interval_seconds))
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        cached = _load_update_state(self._state_path)
        latest_ver = cached.get("latest_version")
        try:
            avail = bool(latest_ver and is_newer_version(str(latest_ver), self._local_version))
        except ValueError:
            latest_ver = None
            avail = False
        self._snapshot = {
            "latest_version": latest_ver if isinstance(latest_ver, str) else None,
            "update_available": avail,
            "release_url": cached.get("release_url") if isinstance(cached.get("release_url"), str) else None,
        }

    def start(self) -> None:
        if self._disabled or self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop, name="update-monitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=0.5)

    def check_once_silent(self) -> bool:
        if self._disabled:
            return False
        try:
            state = check_release_with_etag(
                repo=self._repo,
                release_api_url=self._release_api_url,
                state_path=self._state_path,
                timeout=self._timeout,
                local_version=self._local_version,
                preferred_locale=self._preferred_locale,
                user_data_dir=self._user_data_dir,
                install_dir=self._install_dir,
            )
            with self._lock:
                self._snapshot = {
                    "latest_version": state.get("latest_version"),
                    "update_available": bool(state.get("update_available", False)),
                    "release_url": state.get("release_url") or None,
                }
            return True
        except Exception as exc:
            _LOGGER.debug("Silent update check skipped: %s", exc)
            return False

    def _loop(self) -> None:
        self.check_once_silent()
        while not self._stop_event.wait(self._interval):
            self.check_once_silent()

    def status_snapshot(self) -> dict:
        with self._lock:
            return dict(self._snapshot)


def parse_sha256_text(text: str, target_filename: str | None = None) -> str:
    """Extract the 64-char hex SHA256 digest from a .sha256 file."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for line in lines:
        parts = line.split()
        if not parts:
            continue
        digest = parts[0].lower()
        if re.fullmatch(r"[0-9a-f]{64}", digest):
            if len(parts) == 1 or target_filename is None:
                return digest
            listed_name = parts[-1].lstrip("*").rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
            if listed_name == target_filename:
                return digest
    # Fallback to first valid 64-hex digest if filename did not match
    for line in lines:
        parts = line.split()
        if parts and re.fullmatch(r"[0-9a-f]{64}", parts[0].lower()):
            return parts[0].lower()
    raise ValueError("No valid SHA256 digest found in checksum file.")


def verify_file_sha256(file_path: Path, expected_hex: str) -> bool:
    """Verify SHA256 digest of file_path against expected_hex."""
    hasher = sha256()
    with file_path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest().lower() == expected_hex.strip().lower()


def migrate_legacy_oauth_clients(install_dir: Path) -> Path | None:
    """Migrate oauth-clients.json from install_dir or legacy LocalAppData to GeminiComputerUseMCP."""
    target = default_oauth_clients_path()
    local_app_data = os.environ.get("LOCALAPPDATA")
    base = Path(local_app_data) if local_app_data else (Path.home() / "AppData" / "Local")
    candidates = [
        (base / "GeminiComputerUse" / "oauth-clients.json").resolve(),
        install_dir / ".state" / "oauth-clients.json",
        install_dir / "oauth-clients.json",
    ]
    migrated: Path | None = None
    for legacy in candidates:
        if not legacy.is_file() or legacy.resolve() == target:
            continue
        try:
            legacy_data = json.loads(legacy.read_text(encoding="utf-8"))
            legacy_clients = legacy_data.get("clients", []) if isinstance(legacy_data, dict) else []
            if not isinstance(legacy_clients, list) or not legacy_clients:
                continue
            existing_data = {"schema_version": 1, "clients": []}
            if target.is_file():
                existing_data = json.loads(target.read_text(encoding="utf-8"))
            merged: dict[str, dict] = {}
            for item in existing_data.get("clients", []):
                if isinstance(item, dict) and item.get("client_id"):
                    merged[item["client_id"]] = item
            added = False
            for item in legacy_clients:
                if isinstance(item, dict) and item.get("client_id") and item["client_id"] not in merged:
                    merged[item["client_id"]] = item
                    added = True
            if added or not target.is_file():
                payload = {"schema_version": 1, "clients": list(merged.values())}
                _atomic_write_bytes(target, json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))
                migrated = target
        except (OSError, ValueError, json.JSONDecodeError):
            pass
    return migrated


def _extract_release_zip(zip_path: Path, dest_dir: Path) -> Path:
    """Safely extract zip_path into dest_dir (preventing zip-slip) and return the payload root."""
    dest_resolved = dest_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            member_path = (dest_resolved / info.filename).resolve()
            if member_path != dest_resolved and not member_path.is_relative_to(dest_resolved):
                raise ValueError(f"Unsafe path in release archive: {info.filename!r}")
        zf.extractall(dest_resolved)

    entries = [p for p in dest_resolved.iterdir()]
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return dest_resolved


def download_and_stage_release(release: ReleaseInfo, *, staging_root: Path | None = None) -> tuple[Path, Path]:
    """Download release zip + sha256, verify checksum, and extract to a staging directory.

    Returns (staging_dir, extracted_payload_dir). Cleans up staging_dir on any error.
    """
    base = staging_root or Path(tempfile.gettempdir())
    staging_dir = (base / f"gcu-update-{release.version}-{secrets.token_hex(6)}").resolve()
    staging_dir.mkdir(parents=True, exist_ok=True)
    try:
        zip_path = staging_dir / release.zip_name
        sha_text = _http_get_bytes(release.sha256_url, accept="text/plain", timeout=15).decode("utf-8")
        expected_sha = parse_sha256_text(sha_text, release.zip_name)

        zip_bytes = _http_get_bytes(release.zip_url, timeout=120)
        zip_path.write_bytes(zip_bytes)

        if not verify_file_sha256(zip_path, expected_sha):
            raise ValueError(f"SHA256 verification failed for {release.zip_name}.")

        extract_root = staging_dir / "extracted"
        extract_root.mkdir(parents=True, exist_ok=True)
        payload_dir = _extract_release_zip(zip_path, extract_root)
        return staging_dir, payload_dir
    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise


def _build_worker_script(
    *,
    target_pid: int,
    install_dir: Path,
    payload_dir: Path,
    staging_dir: Path,
    backup_dir: Path,
    log_path: Path,
    restart_exe: str | None,
    restart_args: list[str],
    wait_timeout_seconds: int = 30,
) -> str:
    preserved_dirs_ps = ", ".join(f"'{d}'" for d in sorted(PRESERVED_TOP_LEVEL_DIRS))
    preserved_files_ps = ", ".join(f"'{f}'" for f in sorted(PRESERVED_FILENAMES))
    preserved_suffixes_ps = ", ".join(f"'{s}'" for s in PRESERVED_SUFFIXES)
    def _quote_ps_arg(arg: str) -> str:
        escaped = arg.replace('"', '\\"').replace("'", "''")
        return f"'\"" + escaped + "\"'"

    restart_args_ps = ", ".join(_quote_ps_arg(a) for a in restart_args)
    restart_exe_ps = "'" + restart_exe.replace("'", "''") + "'" if restart_exe else "''"

    return f"""$ErrorActionPreference = 'Stop'
$TargetPid = {target_pid}
$InstallDir = '{str(install_dir).replace("'", "''")}'
$PayloadDir = '{str(payload_dir).replace("'", "''")}'
$StagingDir = '{str(staging_dir).replace("'", "''")}'
$BackupDir = '{str(backup_dir).replace("'", "''")}'
$LogPath = '{str(log_path).replace("'", "''")}'
$RestartExe = {restart_exe_ps}
$RestartArgs = @({restart_args_ps})
$TimeoutSec = {wait_timeout_seconds}
$PreservedDirs = @({preserved_dirs_ps})
$PreservedFiles = @({preserved_files_ps})
$PreservedSuffixes = @({preserved_suffixes_ps})

New-Item -ItemType Directory -Force -Path (Split-Path -Parent $LogPath) | Out-Null
function Write-Log([string]$Msg) {{
    $ts = (Get-Date).ToString('yyyy-MM-ddTHH:mm:ssK')
    Add-Content -LiteralPath $LogPath -Value "[$ts] $Msg" -Encoding UTF8
}}

function Test-Preserved([string]$RelPath) {{
    $norm = $RelPath.Replace('/', '\\').TrimStart('\\')
    $parts = $norm.Split('\\')
    if ($parts.Count -gt 0 -and ($PreservedDirs -contains $parts[0])) {{ return $true }}
    $leaf = $parts[$parts.Count - 1]
    if ($PreservedFiles -contains $leaf) {{ return $true }}
    foreach ($suf in $PreservedSuffixes) {{
        if ($leaf.EndsWith($suf, [System.StringComparison]::OrdinalIgnoreCase)) {{ return $true }}
    }}
    return $false
}}

Write-Log "Updater started (TargetPid=$TargetPid, InstallDir=$InstallDir)"
$TargetExe = [IO.Path]::GetFullPath((Join-Path $InstallDir 'Gemini MCP.exe'))
function Get-InstallExeProcs() {{
    try {{
        return @(Get-CimInstance Win32_Process -Filter "Name = 'Gemini MCP.exe'" -ErrorAction SilentlyContinue | Where-Object {{
            $_.ExecutablePath -and [string]::Equals([IO.Path]::GetFullPath($_.ExecutablePath), $TargetExe, [StringComparison]::OrdinalIgnoreCase)
        }})
    }} catch {{ return @() }}
}}
function Copy-WithRetry([string]$Src, [string]$Dst, [int]$MaxAttempts = 5, [int]$DelayMs = 200) {{
    for ($attempt = 1; $attempt -le $MaxAttempts; $attempt++) {{
        try {{
            Copy-Item -LiteralPath $Src -Destination $Dst -Force
            return
        }} catch {{
            if ($attempt -ge $MaxAttempts) {{ throw }}
            Write-Log "WARN: Copy retry $attempt/$MaxAttempts for $Dst ($($_.Exception.Message))"
            Start-Sleep -Milliseconds $DelayMs
        }}
    }}
}}

# 1. Wait for target process and same-path Gemini MCP.exe workers to exit cleanly
$deadline = (Get-Date).AddSeconds($TimeoutSec)
while ($true) {{
    $proc = Get-Process -Id $TargetPid -ErrorAction SilentlyContinue
    $sameExeProcs = @(Get-InstallExeProcs)
    if (-not $proc -and $sameExeProcs.Count -eq 0) {{ break }}
    if ((Get-Date) -gt $deadline) {{
        Write-Log "ERROR: Timed out waiting for PID $TargetPid or Gemini MCP.exe ($($sameExeProcs.Count) running); aborting update."
        exit 2
    }}
    Start-Sleep -Milliseconds 250
}}
Start-Sleep -Milliseconds 300

# 2. Backup existing files that will be overwritten, then apply update with rollback on failure
New-Item -ItemType Directory -Force -Path $BackupDir | Out-Null
$copiedFiles = New-Object System.Collections.Generic.List[string]
$backedUpFiles = New-Object System.Collections.Generic.List[string]

try {{
    $sourceFiles = Get-ChildItem -LiteralPath $PayloadDir -Recurse -File
    foreach ($src in $sourceFiles) {{
        $rel = $src.FullName.Substring($PayloadDir.Length).TrimStart('\\', '/')
        if (Test-Preserved $rel) {{
            Write-Log "Skipped preserved path: $rel"
            continue
        }}
        $dst = Join-Path $InstallDir $rel
        if (Test-Path -LiteralPath $dst) {{
            $bak = Join-Path $BackupDir $rel
            New-Item -ItemType Directory -Force -Path (Split-Path -Parent $bak) | Out-Null
            Copy-Item -LiteralPath $dst -Destination $bak -Force
            $backedUpFiles.Add($rel)
        }}
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $dst) | Out-Null
        Copy-WithRetry $src.FullName $dst
        $copiedFiles.Add($rel)
    }}
    Write-Log "Applied $($copiedFiles.Count) updated file(s); backed up $($backedUpFiles.Count) file(s)."

    if ($RestartExe) {{
        Write-Log "Relaunching: $RestartExe $($RestartArgs -join ' ')"
        if ($RestartArgs.Count -gt 0) {{
            Start-Process -FilePath $RestartExe -ArgumentList $RestartArgs -WorkingDirectory $InstallDir | Out-Null
        }} else {{
            Start-Process -FilePath $RestartExe -WorkingDirectory $InstallDir | Out-Null
        }}
    }}
    Write-Log "Update completed successfully."
}} catch {{
    Write-Log "ERROR: Update failed ($($_.Exception.Message)). Rolling back..."
    foreach ($rel in $copiedFiles) {{
        $dst = Join-Path $InstallDir $rel
        $bak = Join-Path $BackupDir $rel
        try {{
            if (Test-Path -LiteralPath $bak) {{
                Copy-WithRetry $bak $dst
            }} elseif (Test-Path -LiteralPath $dst) {{
                Remove-Item -LiteralPath $dst -Force -ErrorAction SilentlyContinue
            }}
        }} catch {{
            Write-Log "WARN: Rollback error for ${{rel}}: $($_.Exception.Message)"
        }}
    }}
    Write-Log "Rollback finished."
    exit 1
}} finally {{
    Remove-Item -LiteralPath $StagingDir -Recurse -Force -ErrorAction SilentlyContinue
}}
"""


def spawn_detached_updater(
    *,
    install_dir: Path,
    staging_dir: Path,
    payload_dir: Path,
    target_pid: int | None = None,
    log_path: Path | None = None,
    restart_exe: str | None = None,
    restart_args: list[str] | None = None,
    wait_timeout_seconds: int = 30,
) -> subprocess.Popen:
    """Launch a detached PowerShell updater that replaces files after target_pid exits."""
    pid = os.getpid() if target_pid is None else target_pid
    resolved_install = install_dir.resolve()
    migrate_legacy_oauth_clients(resolved_install)

    backup_dir = staging_dir / "backup"
    worker_path = staging_dir / "update-worker.ps1"
    resolved_log = (log_path or default_update_log_path()).resolve()
    script_text = _build_worker_script(
        target_pid=pid,
        install_dir=resolved_install,
        payload_dir=payload_dir.resolve(),
        staging_dir=staging_dir.resolve(),
        backup_dir=backup_dir.resolve(),
        log_path=resolved_log,
        restart_exe=restart_exe,
        restart_args=restart_args or [],
        wait_timeout_seconds=wait_timeout_seconds,
    )
    worker_path.write_text(script_text, encoding="utf-8-sig")

    creationflags = 0
    if sys.platform == "win32":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200
        )

    return subprocess.Popen(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(worker_path),
        ],
        cwd=str(resolved_log.parent),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=creationflags,
    )
