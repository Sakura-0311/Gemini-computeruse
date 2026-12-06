"""Controlled local CLI adapter dispatcher with Job Object containment and log streaming."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import threading
import time
from typing import Any

from .coordination import CoordinationHub
from .oauth import default_user_data_dir
from .worker_job import WorkerJob
from .worktree_manager import validate_repo_path

STANDARD_ADAPTERS = frozenset({"codex", "claude", "agy", "gemini"})
DEFAULT_MAX_CONCURRENT_WORKERS = 3
DEFAULT_DISPATCH_TIMEOUT_SECONDS = 300
MAX_DISPATCH_TIMEOUT_SECONDS = 3600

_FORBIDDEN_EXECUTABLE_NAMES = frozenset({
    "cmd", "cmd.exe",
    "powershell", "powershell.exe",
    "pwsh", "pwsh.exe",
    "bash", "bash.exe",
    "sh", "sh.exe",
    "wscript", "wscript.exe",
    "cscript", "cscript.exe",
    "mshta", "mshta.exe",
    "python", "python.exe",
    "pythonw", "pythonw.exe",
    "node", "node.exe",
})

_ADAPTER_ALLOWED_STEMS = {
    "codex": ("codex",),
    "claude": ("claude",),
    "agy": ("agy", "antigravity"),
    "gemini": ("gemini",),
}

_DEFAULT_ARGS_TEMPLATE = {
    "codex": ["exec", "--skip-git-repo-check", "{prompt}"],
    "claude": ["-p", "{prompt}", "--output-format", "text"],
    "agy": ["chat", "{prompt}"],
    "gemini": ["-p", "{prompt}"],
}

_SENSITIVE_ENV_KEYS = frozenset({
    "GEMINI_MCP_LOCAL_TOKEN",
    "GEMINI_MCP_TOKEN",
})


def default_dispatch_logs_dir(base_dir: Path | None = None) -> Path:
    override = os.environ.get("GEMINI_MCP_DISPATCH_LOGS_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    parent = base_dir.resolve() if base_dir is not None else default_user_data_dir().resolve()
    return (parent / "dispatch-logs").resolve()


def default_dispatch_adapters_path(base_dir: Path | None = None) -> Path:
    override = os.environ.get("GEMINI_MCP_DISPATCH_ADAPTERS_PATH", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    parent = base_dir.resolve() if base_dir is not None else default_user_data_dir().resolve()
    return (parent / "dispatch-adapters.json").resolve()


def _creation_flags() -> int:
    if os.name == "nt":
        return (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        )
    return 0


def _taskkill_tree(pid: int | None) -> None:
    if pid is None or pid <= 0:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(int(pid)), "/T", "/F"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10.0,
            shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        )
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


@dataclass
class _ActiveRun:
    run_id: str
    adapter: str
    worker_agent_id: str
    task_id: str | None
    created_by: str
    worktree_path: str | None
    log_path: Path
    proc: subprocess.Popen[bytes]
    job: WorkerJob
    started_at: float
    timeout_s: int
    log_file: Any
    cancel_reason: str | None = None
    done_event: threading.Event = field(default_factory=threading.Event)


class CliDispatcher:
    """Spawns and tracks whitelisted CLI agent worker processes in isolated Job Objects."""

    def __init__(
        self,
        hub: CoordinationHub,
        *,
        logs_dir: Path | None = None,
        adapters_path: Path | None = None,
        max_concurrent_workers: int | None = None,
        _test_adapter_overrides: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.hub = hub
        base_dir = hub.db_path.parent
        self.logs_dir = default_dispatch_logs_dir(base_dir) if logs_dir is None else logs_dir.resolve()
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.adapters_path = (
            default_dispatch_adapters_path(base_dir) if adapters_path is None else adapters_path.resolve()
        )
        self._explicit_max_workers = max_concurrent_workers
        self._test_adapter_overrides: dict[str, dict[str, Any]] = dict(_test_adapter_overrides or {})
        self._lock = threading.RLock()
        self._active_runs: dict[str, _ActiveRun] = {}

    def set_test_adapter_overrides(self, overrides: dict[str, dict[str, Any]] | None) -> None:
        """Internal test hook for routing whitelisted adapters to local Python test scripts."""
        with self._lock:
            self._test_adapter_overrides = dict(overrides or {})

    def _load_config(self) -> tuple[int, dict[str, dict[str, Any]]]:
        max_workers = DEFAULT_MAX_CONCURRENT_WORKERS
        adapters_cfg: dict[str, dict[str, Any]] = {}
        if self.adapters_path.is_file():
            try:
                raw = json.loads(self.adapters_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    if "max_concurrent_workers" in raw:
                        max_workers = max(1, min(int(raw["max_concurrent_workers"]), 16))
                    raw_adapters = raw.get("adapters")
                    if isinstance(raw_adapters, dict):
                        for key, entry in raw_adapters.items():
                            if key in STANDARD_ADAPTERS and isinstance(entry, dict):
                                adapters_cfg[key] = entry
            except (OSError, ValueError, TypeError):
                pass
        if self._explicit_max_workers is not None:
            max_workers = max(1, min(int(self._explicit_max_workers), 16))
        return max_workers, adapters_cfg

    @staticmethod
    def _validate_production_executable(adapter: str, exe_candidate: str) -> Path:
        path = Path(exe_candidate).expanduser().resolve()
        if not path.is_file():
            raise ValueError(f"Configured executable for {adapter!r} does not exist: {path}")
        name_lower = path.name.lower()
        stem_lower = path.stem.lower()
        if name_lower in _FORBIDDEN_EXECUTABLE_NAMES or stem_lower in _FORBIDDEN_EXECUTABLE_NAMES:
            raise ValueError(f"Forbidden shell/interpreter executable for adapter {adapter!r}: {path.name}")
        if os.name == "nt" and path.suffix.lower() not in {".exe", ".com"}:
            raise ValueError(f"Adapter executable on Windows must be .exe or .com (got {path.name}).")
        allowed_stems = _ADAPTER_ALLOWED_STEMS[adapter]
        if not any(stem_lower == s or stem_lower.startswith(f"{s}-") or stem_lower.startswith(f"{s}_") for s in allowed_stems):
            raise ValueError(f"Executable {path.name!r} does not match whitelisted adapter {adapter!r}.")
        return path

    def _resolve_adapter_argv(
        self, adapter: str, prompt: str, *, adapters_cfg: dict[str, dict[str, Any]],
    ) -> list[str]:
        clean_adapter = (adapter or "").strip().lower()
        if clean_adapter not in STANDARD_ADAPTERS:
            raise ValueError(
                f"Unsupported adapter {adapter!r}. Only {sorted(STANDARD_ADAPTERS)} are permitted."
            )

        with self._lock:
            test_override = self._test_adapter_overrides.get(clean_adapter)

        if test_override is not None:
            exe = str(test_override["executable"])
            args_prefix = [str(item) for item in test_override.get("args_prefix", ())]
            return [exe, *args_prefix, prompt]

        entry = adapters_cfg.get(clean_adapter, {})
        explicit_exe = entry.get("executable")
        if explicit_exe:
            resolved_exe = self._validate_production_executable(clean_adapter, str(explicit_exe))
        else:
            found = None
            for candidate in _ADAPTER_ALLOWED_STEMS[clean_adapter]:
                hit = shutil.which(f"{candidate}.exe") or shutil.which(candidate)
                if hit:
                    found = hit
                    break
            if not found:
                raise FileNotFoundError(
                    f"CLI executable for adapter {clean_adapter!r} was not found on PATH or in dispatch-adapters.json."
                )
            resolved_exe = self._validate_production_executable(clean_adapter, found)

        raw_template = entry.get("args_template")
        if isinstance(raw_template, list) and all(isinstance(x, str) and x for x in raw_template):
            args: list[str] = []
            replaced = False
            for token in raw_template:
                if "{prompt}" in token:
                    args.append(token.replace("{prompt}", prompt))
                    replaced = True
                else:
                    args.append(token)
            if not replaced:
                args.append(prompt)
        else:
            args = [prompt if token == "{prompt}" else token for token in _DEFAULT_ARGS_TEMPLATE[clean_adapter]]

        return [str(resolved_exe), *args]

    def _running_count(self) -> int:
        with self._lock:
            return sum(1 for r in self._active_runs.values() if not r.done_event.is_set())

    def spawn(
        self,
        *,
        adapter: str,
        prompt: str,
        caller_agent_id: str,
        task_id: str | None = None,
        cwd: str | None = None,
        timeout_s: int = DEFAULT_DISPATCH_TIMEOUT_SECONDS,
        worker_agent_id: str | None = None,
    ) -> dict[str, Any]:
        clean_adapter = (adapter or "").strip().lower()
        if clean_adapter not in STANDARD_ADAPTERS:
            raise ValueError(
                f"Unsupported adapter {adapter!r}. Only {sorted(STANDARD_ADAPTERS)} are permitted."
            )
        clean_prompt = prompt if isinstance(prompt, str) else str(prompt)
        if not clean_prompt.strip():
            raise ValueError("prompt must not be empty.")
        budget = max(5, min(int(timeout_s), MAX_DISPATCH_TIMEOUT_SECONDS))

        max_workers, adapters_cfg = self._load_config()
        if self.hub._emergency_stopped:
            return {
                "ok": False,
                "error_code": "EMERGENCY_STOP",
                "reason": "Emergency stop is active; CLI dispatching is disabled until restart.",
            }

        running = self._running_count()
        if running >= max_workers:
            return {
                "ok": False,
                "error_code": "CONCURRENCY_LIMIT",
                "running_count": running,
                "max_concurrent_workers": max_workers,
                "reason": f"Concurrency limit reached ({running}/{max_workers} active workers).",
            }

        bound_worktree: str | None = None
        task_title: str | None = None
        task_creator: str | None = None
        resolved_cwd: Path

        if task_id:
            ready, blocking, task = self.hub.check_task_ready(task_id)
            if task is None:
                return {
                    "ok": False,
                    "error_code": "TASK_NOT_FOUND",
                    "task_id": task_id,
                    "reason": f"Task {task_id!r} does not exist.",
                }
            if not ready:
                return {
                    "ok": False,
                    "error_code": "DEPENDENCIES_UNMET",
                    "task_id": task_id,
                    "blocking_task_ids": blocking,
                    "reason": f"Task {task_id} has unmet dependencies: {', '.join(blocking)}.",
                }
            task_title = task["title"]
            task_creator = task["created_by"]
            if task.get("worktree_path"):
                bound_worktree = str(task["worktree_path"])
                resolved_cwd = Path(bound_worktree).resolve()
                if not resolved_cwd.is_dir():
                    return {
                        "ok": False,
                        "error_code": "WORKTREE_MISSING",
                        "task_id": task_id,
                        "reason": f"Bound worktree directory missing: {resolved_cwd}",
                    }
            elif cwd:
                resolved_cwd = self._validate_spawn_cwd(cwd)
            elif task.get("repo_path"):
                resolved_cwd = self._validate_spawn_cwd(task["repo_path"])
            else:
                resolved_cwd = self.hub.db_path.parent
        else:
            resolved_cwd = self._validate_spawn_cwd(cwd) if cwd else self.hub.db_path.parent

        try:
            argv = self._resolve_adapter_argv(clean_adapter, clean_prompt, adapters_cfg=adapters_cfg)
        except FileNotFoundError as exc:
            return {
                "ok": False,
                "error_code": "ADAPTER_UNAVAILABLE",
                "adapter": clean_adapter,
                "reason": str(exc),
            }

        run_id = f"run-{secrets.token_hex(6)}"
        assigned_worker_id = (worker_agent_id or f"{clean_adapter}-{run_id}").strip()
        log_path = (self.logs_dir / f"{run_id}.log").resolve()

        env = {k: v for k, v in os.environ.items() if k not in _SENSITIVE_ENV_KEYS}
        env["GEMINI_MCP_AGENT_ID"] = assigned_worker_id
        env["GEMINI_MCP_TASK_ID"] = task_id or ""
        env["GEMINI_MCP_WORKTREE"] = bound_worktree or ""
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        job = WorkerJob()
        log_file = open(log_path, "wb")
        try:
            proc = subprocess.Popen(
                argv,
                cwd=str(resolved_cwd),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                shell=False,
                creationflags=_creation_flags(),
            )
            if proc.poll() is None:
                try:
                    job.add_process(proc.pid)
                except OSError:
                    if proc.poll() is None:
                        raise
        except Exception:
            log_file.close()
            job.stop()
            raise

        started_at = time.time()
        self.hub.record_dispatch_run(
            run_id=run_id,
            task_id=task_id,
            adapter=clean_adapter,
            agent_id=assigned_worker_id,
            created_by=caller_agent_id,
            pid=proc.pid,
            cwd=str(resolved_cwd),
            log_path=str(log_path),
            started_at=started_at,
        )
        if task_id:
            self.hub.update_task(task_id=task_id, agent_id=assigned_worker_id, status="in_progress")

        active = _ActiveRun(
            run_id=run_id,
            adapter=clean_adapter,
            worker_agent_id=assigned_worker_id,
            task_id=task_id,
            created_by=task_creator or caller_agent_id,
            worktree_path=bound_worktree,
            log_path=log_path,
            proc=proc,
            job=job,
            started_at=started_at,
            timeout_s=budget,
            log_file=log_file,
        )
        with self._lock:
            self._active_runs[run_id] = active

        watcher = threading.Thread(
            target=self._watch_run,
            args=(active, task_title),
            name=f"dispatch-{run_id}",
            daemon=True,
        )
        watcher.start()

        return {
            "ok": True,
            "run_id": run_id,
            "task_id": task_id,
            "adapter": clean_adapter,
            "worker_agent_id": assigned_worker_id,
            "pid": proc.pid,
            "cwd": str(resolved_cwd),
            "worktree_path": bound_worktree,
            "log_path": str(log_path),
            "status": "running",
        }

    def _validate_spawn_cwd(self, raw_cwd: str) -> Path:
        text = (raw_cwd or "").strip()
        if not text:
            return self.hub.db_path.parent
        candidate = Path(text).expanduser().resolve(strict=True)
        if not candidate.is_dir():
            raise ValueError(f"cwd must be an existing directory: {candidate}")
        # Reuse repo protection logic for OS/root folders while allowing explicit worktree dirs.
        if len(candidate.parts) <= 1:
            raise ValueError("Filesystem drive roots cannot be used as dispatch cwd.")
        for env_key in ("SystemRoot", "WINDIR", "ProgramFiles", "ProgramFiles(x86)", "ProgramData"):
            val = os.environ.get(env_key, "").strip()
            if val:
                sys_dir = Path(val).resolve()
                if candidate == sys_dir or candidate.is_relative_to(sys_dir):
                    raise ValueError(f"System directory cannot be used as dispatch cwd: {candidate}")
        return candidate

    @staticmethod
    def _terminate_run(active: _ActiveRun) -> None:
        try:
            active.job.stop()
        except Exception:
            pass
        if active.proc.poll() is None:
            _taskkill_tree(active.proc.pid)
        try:
            active.proc.wait(timeout=2.0)
        except Exception:
            pass

    def _watch_run(self, active: _ActiveRun, task_title: str | None) -> None:
        status = "done"
        exit_code: int | None = None
        try:
            try:
                exit_code = active.proc.wait(timeout=active.timeout_s)
                if active.cancel_reason:
                    status = "canceled"
                else:
                    status = "done" if exit_code == 0 else "failed"
            except subprocess.TimeoutExpired:
                status = "timed_out"
                self._terminate_run(active)
                exit_code = active.proc.returncode
        finally:
            try:
                active.log_file.flush()
            except Exception:
                pass
            try:
                active.log_file.close()
            except Exception:
                pass
            try:
                active.job.stop()
            except Exception:
                pass

            changed_files: list[str] = []
            if active.worktree_path:
                try:
                    changed_files = self.hub.worktree_manager.inspect_status_sync(Path(active.worktree_path))
                except Exception:
                    changed_files = []

            summary = (
                f"adapter={active.adapter} status={status} exit_code={exit_code}"
                + (f" reason={active.cancel_reason}" if active.cancel_reason else "")
            )
            self.hub.update_dispatch_run(
                run_id=active.run_id,
                status=status,
                exit_code=exit_code,
                summary=summary,
                finished_at=time.time(),
            )

            try:
                body_lines = [
                    f"run_id: {active.run_id}",
                    f"adapter: {active.adapter}",
                    f"status: {status}",
                    f"exit_code: {exit_code}",
                    f"log_path: {active.log_path}",
                ]
                if active.task_id:
                    body_lines.append(f"task_id: {active.task_id}")
                if active.worktree_path:
                    body_lines.append(f"worktree_path: {active.worktree_path}")
                if changed_files:
                    body_lines.append("git_changes:")
                    body_lines.extend(f"  {line}" for line in changed_files[:30])
                artifacts = [str(active.log_path)]
                if active.worktree_path:
                    artifacts.append(active.worktree_path)
                label = task_title or active.task_id or active.adapter
                self.hub.send_mail(
                    from_agent=active.worker_agent_id,
                    to_agent=active.created_by,
                    subject=f"[dispatch:{status}] {label} (exit={exit_code})",
                    body="\n".join(body_lines),
                    artifacts=artifacts,
                )
            except Exception:
                pass

            active.done_event.set()
            with self._lock:
                self._active_runs.pop(active.run_id, None)

    def read_logs(self, *, run_id: str, offset: int = 0, max_bytes: int = 16384) -> dict[str, Any]:
        run = self.hub.get_dispatch_run(run_id)
        if run is None:
            return {
                "ok": False,
                "error_code": "RUN_NOT_FOUND",
                "run_id": run_id,
                "reason": f"Dispatch run {run_id!r} does not exist.",
            }
        start = max(0, int(offset))
        cap = max(1, min(int(max_bytes), 131072))
        path = Path(run["log_path"])
        if not path.is_file():
            return {
                "ok": True,
                "run_id": run_id,
                "status": run["status"],
                "offset": start,
                "next_offset": start,
                "bytes_read": 0,
                "eof": run["status"] != "running",
                "content": "",
            }
        with open(path, "rb") as source:
            source.seek(start)
            raw = source.read(cap + 1)
        has_more = len(raw) > cap
        chunk = raw[:cap] if has_more else raw
        if has_more and chunk:
            length = len(chunk)
            for back in range(1, min(4, length) + 1):
                byte_val = chunk[length - back]
                if byte_val < 0x80:
                    break
                if byte_val >= 0xC0:
                    expected = 2 if byte_val < 0xE0 else 3 if byte_val < 0xF0 else 4
                    if back < expected and length > back:
                        chunk = chunk[: length - back]
                    break
        return {
            "ok": True,
            "run_id": run_id,
            "status": run["status"],
            "offset": start,
            "next_offset": start + len(chunk),
            "bytes_read": len(chunk),
            "eof": (not has_more) and run["status"] != "running",
            "content": chunk.decode("utf-8", errors="replace"),
        }

    def run_status(self, *, run_id: str) -> dict[str, Any]:
        run = self.hub.get_dispatch_run(run_id)
        if run is None:
            return {
                "ok": False,
                "error_code": "RUN_NOT_FOUND",
                "run_id": run_id,
                "reason": f"Dispatch run {run_id!r} does not exist.",
            }
        end_ts = run["finished_at"] or time.time()
        run["duration_s"] = round(max(0.0, end_ts - run["started_at"]), 3)
        tail = ""
        path = Path(run["log_path"])
        if path.is_file():
            try:
                size = path.stat().st_size
                with open(path, "rb") as src:
                    if size > 1024:
                        src.seek(size - 1024)
                    tail = src.read(1024).decode("utf-8", errors="replace")
            except OSError:
                tail = ""
        run["log_tail"] = tail
        return {"ok": True, "run": run}

    def list_runs(self, *, status: str | None = None, task_id: str | None = None, limit: int = 50) -> dict[str, Any]:
        runs = self.hub.list_dispatch_runs(status=status, task_id=task_id, limit=limit)
        return {"ok": True, "runs": runs, "count": len(runs)}

    def cancel_run(self, *, run_id: str, reason: str = "canceled") -> dict[str, Any]:
        with self._lock:
            active = self._active_runs.get(run_id)
        if active is not None:
            active.cancel_reason = reason
            self._terminate_run(active)
            active.done_event.wait(timeout=3.0)
            released_locks = self.hub.release_agent_locks(active.worker_agent_id)
            run = self.hub.get_dispatch_run(run_id)
            return {"ok": True, "canceled": True, "run_id": run_id, "released_locks": released_locks, "run": run}

        run = self.hub.get_dispatch_run(run_id)
        if run is None:
            return {
                "ok": False,
                "error_code": "RUN_NOT_FOUND",
                "run_id": run_id,
                "reason": f"Dispatch run {run_id!r} does not exist.",
            }
        if run["status"] == "running":
            _taskkill_tree(run.get("pid"))
            self.hub.update_dispatch_run(run_id=run_id, status="canceled", summary=f"reason={reason}", finished_at=time.time())
        released_locks = self.hub.release_agent_locks(run["agent_id"]) if run.get("agent_id") else 0
        return {
            "ok": True,
            "canceled": run["status"] == "running",
            "run_id": run_id,
            "released_locks": released_locks,
            "run": self.hub.get_dispatch_run(run_id),
        }

    def stop_all(self, *, reason: str = "emergency_stop") -> int:
        with self._lock:
            actives = list(self._active_runs.values())
        for active in actives:
            active.cancel_reason = reason
            self._terminate_run(active)
        for active in actives:
            active.done_event.wait(timeout=3.0)
            self.hub.release_agent_locks(active.worker_agent_id)
        # Reap any DB-tracked running dispatches if orphan PIDs survived
        for row in self.hub.list_dispatch_runs(status="running", limit=50):
            _taskkill_tree(row.get("pid"))
            self.hub.update_dispatch_run(
                run_id=row["run_id"], status="canceled", summary=f"reason={reason}", finished_at=time.time(),
            )
            if row.get("agent_id"):
                self.hub.release_agent_locks(row["agent_id"])
        return len(actives)
