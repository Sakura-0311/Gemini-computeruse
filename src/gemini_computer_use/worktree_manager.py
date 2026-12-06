"""Managed per-repo git worktree isolation with path validation and per-repo locking."""

from __future__ import annotations

import asyncio
from hashlib import sha256
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import threading
import time
from typing import Any

from .oauth import default_user_data_dir

_GIT_REF_RE = re.compile(r"^(?!-)[A-Za-z0-9][A-Za-z0-9._/@^{}~-]{0,127}$")
_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_GIT_TIMEOUT_SECONDS = 30.0


def default_worktrees_root(base_dir: Path | None = None) -> Path:
    override = os.environ.get("GEMINI_MCP_WORKTREES_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    parent = base_dir.resolve() if base_dir is not None else default_user_data_dir().resolve()
    return (parent / "worktrees").resolve()


def _creation_flags() -> int:
    if os.name == "nt":
        return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return 0


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("GIT_OPTIONAL_LOCKS", "0")
    return env


def _protected_roots(worktrees_root: Path) -> tuple[Path, ...]:
    roots: list[Path] = [worktrees_root]
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        lad = Path(local_app_data).resolve()
        for name in (
            "GeminiComputerUseMCP",
            "GeminiComputerUse-FullAccess",
            "GeminiComputerUse",
            "GeminiComputerUseV2",
        ):
            roots.append((lad / name).resolve())
    for env_key in ("SystemRoot", "WINDIR", "ProgramFiles", "ProgramFiles(x86)", "ProgramData"):
        val = os.environ.get(env_key, "").strip()
        if val:
            roots.append(Path(val).resolve())
    policy_home = os.environ.get("GEMINI_CU_HOME", "").strip()
    if policy_home and Path(policy_home).is_absolute():
        roots.append(Path(policy_home).resolve())
    return tuple(roots)


def _has_reparse_point(path: Path) -> bool:
    if os.name != "nt":
        return False
    for node in (*reversed(path.parents), path):
        try:
            attrs = node.lstat().st_file_attributes
        except OSError:
            continue
        if attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return True
    return False


def validate_repo_path(raw_path: str, *, worktrees_root: Path | None = None) -> Path:
    text = (raw_path or "").strip()
    if not text:
        raise ValueError("repo_path must not be empty.")
    candidate = Path(text).expanduser()
    if not candidate.is_absolute():
        raise ValueError(f"repo_path must be an absolute path (got {raw_path!r}).")
    if _has_reparse_point(candidate):
        raise ValueError("Redirected or reparse-point repo_path directories are not allowed.")
    resolved = candidate.resolve(strict=True)
    if not resolved.is_dir():
        raise ValueError(f"repo_path is not an existing directory: {resolved}")
    if len(resolved.parts) <= 1:
        raise ValueError("Filesystem drive roots cannot be used as repo_path.")
    wt_root = (worktrees_root or default_worktrees_root()).resolve()
    for protected in _protected_roots(wt_root):
        if resolved == protected or resolved.is_relative_to(protected):
            raise ValueError(f"Protected directory cannot be used as repo_path: {resolved}")

    proc = _run_git_sync(["rev-parse", "--show-toplevel"], cwd=resolved)
    if proc.returncode != 0 or not proc.stdout.strip():
        detail = (proc.stderr or proc.stdout or "").strip()
        raise ValueError(f"repo_path is not a valid Git repository: {detail or resolved}")
    return resolved


def validate_base_ref(base_ref: str | None) -> str | None:
    if base_ref is None:
        return None
    cleaned = base_ref.strip()
    if not cleaned:
        return None
    if ".." in cleaned or "\\" in cleaned or any(ch.isspace() for ch in cleaned) or not _GIT_REF_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid Git base_ref: {base_ref!r}")
    return cleaned


def _repo_slug(repo_path: Path) -> str:
    stem = _SAFE_SLUG_RE.sub("-", repo_path.name).strip("-.") or "repo"
    digest = sha256(str(repo_path).lower().encode("utf-8", errors="replace")).hexdigest()[:8]
    return f"{stem[:36]}-{digest}"


def _run_git_sync(args: list[str], *, cwd: Path, timeout_s: float = _GIT_TIMEOUT_SECONDS) -> subprocess.CompletedProcess[str]:
    git_exe = shutil.which("git") or "git"
    return subprocess.run(
        [git_exe, *args],
        cwd=str(cwd),
        env=_git_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
        shell=False,
        creationflags=_creation_flags(),
    )


class WorktreeManager:
    """Thread-safe / asyncio-safe git worktree lifecycle manager."""

    def __init__(self, worktrees_root: Path | None = None) -> None:
        self.worktrees_root = default_worktrees_root() if worktrees_root is None else worktrees_root.resolve()
        self.worktrees_root.mkdir(parents=True, exist_ok=True)
        self._guard = threading.Lock()
        self._repo_locks: dict[str, asyncio.Lock] = {}

    def _get_repo_lock(self, repo_path: Path) -> asyncio.Lock:
        key = str(repo_path.resolve()).lower()
        with self._guard:
            lock = self._repo_locks.get(key)
            if lock is None:
                lock = asyncio.Lock()
                self._repo_locks[key] = lock
            return lock

    def _create_worktree_sync(self, repo_path: Path, task_id: str, base_ref: str | None) -> tuple[Path, str]:
        safe_task = _SAFE_SLUG_RE.sub("-", task_id).strip("-.")
        if not safe_task:
            raise ValueError("Invalid task_id for worktree.")
        target_dir = (self.worktrees_root / _repo_slug(repo_path) / safe_task).resolve()
        target_dir.parent.mkdir(parents=True, exist_ok=True)
        branch_name = f"agent/{safe_task}"

        if target_dir.exists() and (target_dir / ".git").exists():
            return target_dir, branch_name

        if target_dir.exists():
            shutil.rmtree(target_dir, ignore_errors=False)

        _run_git_sync(["worktree", "prune"], cwd=repo_path)

        # Check whether the branch already exists locally; reuse or attach cleanly.
        branch_check = _run_git_sync(["show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"], cwd=repo_path)
        if branch_check.returncode == 0:
            cmd = ["worktree", "add", str(target_dir), branch_name]
        else:
            cmd = ["worktree", "add", "-b", branch_name, str(target_dir)]
            if base_ref:
                cmd.append(base_ref)
        proc = _run_git_sync(cmd, cwd=repo_path)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "git worktree add failed").strip()
            raise RuntimeError(f"WORKTREE_CREATE_FAILED: {detail}")
        return target_dir, branch_name

    async def create_worktree_async(
        self, *, repo_path: str, task_id: str, base_ref: str | None = None,
    ) -> dict[str, str]:
        validated_repo = validate_repo_path(repo_path, worktrees_root=self.worktrees_root)
        validated_ref = validate_base_ref(base_ref)
        lock = self._get_repo_lock(validated_repo)
        async with lock:
            target_dir, branch_name = await asyncio.to_thread(
                self._create_worktree_sync, validated_repo, task_id, validated_ref,
            )
        return {
            "repo_path": str(validated_repo),
            "worktree_path": str(target_dir),
            "branch_name": branch_name,
        }

    def inspect_status_sync(self, worktree_path: Path) -> list[str]:
        if not worktree_path.is_dir():
            return []
        proc = _run_git_sync(["status", "--short"], cwd=worktree_path)
        if proc.returncode != 0:
            return []
        return [line.rstrip() for line in proc.stdout.splitlines() if line.strip()]

    def _cleanup_worktree_sync(
        self, repo_path: Path, worktree_path: Path, branch_name: str, *, force: bool = False,
    ) -> dict[str, Any]:
        if worktree_path.is_dir():
            porcelain = _run_git_sync(["status", "--porcelain"], cwd=worktree_path)
            if porcelain.returncode == 0:
                dirty_lines = [line.rstrip() for line in porcelain.stdout.splitlines() if line.strip()]
                if dirty_lines and not force:
                    return {
                        "ok": False,
                        "cleaned": False,
                        "error_code": "WORKTREE_DIRTY",
                        "worktree_path": str(worktree_path),
                        "dirty_files": dirty_lines,
                        "reason": f"Worktree has {len(dirty_lines)} uncommitted change(s); commit/discard them or pass force=true.",
                    }
            args = ["worktree", "remove"]
            if force:
                args.append("--force")
            args.append(str(worktree_path))
            proc = _run_git_sync(args, cwd=repo_path)
            if proc.returncode != 0 and worktree_path.exists():
                if not force:
                    detail = (proc.stderr or proc.stdout or "").strip()
                    return {
                        "ok": False,
                        "cleaned": False,
                        "error_code": "WORKTREE_DIRTY",
                        "worktree_path": str(worktree_path),
                        "reason": detail or "git worktree remove refused without force=true.",
                    }
                shutil.rmtree(worktree_path, ignore_errors=True)
        _run_git_sync(["worktree", "prune"], cwd=repo_path)
        if branch_name:
            branch_flag = "-D" if force else "-d"
            _run_git_sync(["branch", branch_flag, branch_name], cwd=repo_path)
        return {
            "ok": True,
            "cleaned": True,
            "worktree_path": str(worktree_path),
            "branch_name": branch_name,
        }

    async def cleanup_worktree_async(
        self, *, repo_path: str, worktree_path: str, branch_name: str, force: bool = False,
    ) -> dict[str, Any]:
        repo = Path(repo_path).resolve()
        wt = Path(worktree_path).resolve()
        lock = self._get_repo_lock(repo)
        async with lock:
            if not repo.is_dir():
                if wt.is_dir():
                    if not force:
                        return {
                            "ok": False,
                            "cleaned": False,
                            "error_code": "WORKTREE_DIRTY",
                            "worktree_path": str(wt),
                            "reason": "Parent repository missing; pass force=true to remove leftover worktree.",
                        }
                    shutil.rmtree(wt, ignore_errors=True)
                return {"ok": True, "cleaned": True, "worktree_path": str(wt), "branch_name": branch_name}
            return await asyncio.to_thread(
                self._cleanup_worktree_sync, repo, wt, branch_name, force=force,
            )
