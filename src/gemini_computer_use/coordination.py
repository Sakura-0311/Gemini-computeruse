"""Multi-agent SQLite WAL coordination store, lock arbitration, and async mailbox."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import ntpath
import os
from pathlib import Path
import secrets
import sqlite3
import threading
import time
from typing import Any

from .oauth import default_user_data_dir
from .worktree_manager import WorktreeManager, default_worktrees_root, validate_base_ref, validate_repo_path

SUPPORTED_CLIENT_TYPES = frozenset({"codex", "claude", "antigravity", "gemini", "gemini_web", "cursor", "other"})
DEFAULT_AGENT_TTL_SECONDS = 120
DEFAULT_LOCK_TTL_SECONDS = 60
MAX_LOCK_TTL_SECONDS = 300
MAX_LOCK_WAIT_SECONDS = 15.0
DEFAULT_MAIL_WAIT_SECONDS = 20.0
MAX_MAIL_WAIT_SECONDS = 30.0
DEFAULT_TASK_WAIT_SECONDS = 20.0
MAX_TASK_WAIT_SECONDS = 30.0
IMPLICIT_FOREGROUND_TTL_SECONDS = 15
MESSAGE_RETENTION_SECONDS = 7 * 24 * 3600
MAX_STORED_MESSAGES = 2000

TASK_STATUSES = frozenset({"pending", "claimed", "in_progress", "in_review", "done", "failed", "canceled"})
ACTIVE_TASK_STATUSES = frozenset({"pending", "claimed", "in_progress", "in_review"})
TERMINAL_TASK_STATUSES = frozenset({"done", "failed", "canceled"})


def default_coordination_db_path() -> Path:
    return (default_user_data_dir() / "coordination.db").resolve()


def normalize_windows_path(raw_path: str) -> tuple[str, str]:
    """Resolve and normalize an absolute Windows path for collision checks.

    Returns ``(display_path, normalized_comparison_key)``.
    Raises ``ValueError`` if ``raw_path`` is relative or empty.
    """
    cleaned = (raw_path or "").strip().strip('"').replace("/", "\\")
    if not cleaned:
        raise ValueError("Lock path must not be empty.")
    drive, tail = ntpath.splitdrive(cleaned)
    if not drive or not tail.startswith("\\"):
        raise ValueError(f"Lock path must be an absolute path (got {raw_path!r}).")

    # Resolve symlinks/junctions along the deepest existing ancestor without requiring the leaf to exist.
    probe = cleaned
    suffix_parts: list[str] = []
    while True:
        if os.path.exists(probe):
            try:
                resolved_base = os.path.realpath(probe)
            except OSError:
                resolved_base = ntpath.normpath(probe)
            break
        parent, leaf = ntpath.split(probe)
        if parent == probe:
            resolved_base = ntpath.normpath(probe)
            break
        if leaf:
            suffix_parts.append(leaf)
        probe = parent

    display = ntpath.join(resolved_base, *reversed(suffix_parts)) if suffix_parts else resolved_base
    display = ntpath.normpath(display)
    drive_disp, tail_disp = ntpath.splitdrive(display)
    if tail_disp and tail_disp != "\\":
        display = f"{drive_disp}{tail_disp.rstrip('\\')}"
    norm_key = display.lower()
    return display, norm_key


def paths_conflict(norm_a: str, norm_b: str) -> bool:
    """Return True if two normalized Windows paths are equal or ancestor/descendant of each other."""
    if norm_a == norm_b:
        return True
    prefix_a = norm_a if norm_a.endswith("\\") else f"{norm_a}\\"
    prefix_b = norm_b if norm_b.endswith("\\") else f"{norm_b}\\"
    return prefix_a.startswith(prefix_b) or prefix_b.startswith(prefix_a)


def parse_lock_resource(resource: str) -> tuple[str, str, str]:
    """Validate & canonicalize a resource identifier.

    Returns ``(canonical_resource, lock_kind, normalized_key)``.
    """
    raw = (resource or "").strip()
    if raw == "foreground_input":
        return "foreground_input", "foreground_input", "foreground_input"
    if raw == "clipboard":
        return "clipboard", "clipboard", "clipboard"
    if raw.startswith("path:"):
        display, norm_key = normalize_windows_path(raw[5:])
        return f"path:{display}", "path", norm_key
    if raw.startswith("window:"):
        hwnd_str = raw[7:].strip()
        if not hwnd_str.isdigit() or int(hwnd_str) <= 0:
            raise ValueError(f"Lock window resource requires a positive integer HWND (got {raw!r}).")
        canonical = f"window:{int(hwnd_str)}"
        return canonical, "window", canonical
    if raw.startswith("browser:"):
        scope = raw[8:].strip().lower()
        if not scope or any(ch.isspace() for ch in scope):
            raise ValueError(f"Lock browser resource requires a compact non-empty scope (got {raw!r}).")
        canonical = f"browser:{scope}"
        return canonical, "browser", canonical
    raise ValueError(
        "Unsupported lock resource. Use 'foreground_input', 'clipboard', 'window:<hwnd>', 'browser:<scope>', or 'path:<absolute_path>'."
    )


@dataclass
class _LockWaiter:
    loop: asyncio.AbstractEventLoop
    event: asyncio.Event


@dataclass
class _MailWaiter:
    agent_id: str
    loop: asyncio.AbstractEventLoop
    event: asyncio.Event


@dataclass
class _TaskWaiter:
    task_ids: frozenset[str]
    mode: str
    loop: asyncio.AbstractEventLoop
    event: asyncio.Event


class CoordinationHub:
    """Thread-safe and asyncio-friendly SQLite WAL coordinator shared by all MCP transports."""

    def __init__(self, db_path: Path | None = None, *, worktrees_root: Path | None = None) -> None:
        self.db_path = (db_path or default_coordination_db_path()).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.worktree_manager = WorktreeManager(
            worktrees_root or default_worktrees_root(base_dir=self.db_path.parent),
        )
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        self._session_agents: dict[str, str] = {}
        self._lock_waiters: list[_LockWaiter] = []
        self._mail_waiters: list[_MailWaiter] = []
        self._task_waiters: list[_TaskWaiter] = []
        self._emergency_stopped = False

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS agents (
                    agent_id TEXT PRIMARY KEY,
                    client_type TEXT NOT NULL,
                    workspace TEXT,
                    capabilities_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    registered_at REAL NOT NULL,
                    last_heartbeat REAL NOT NULL,
                    ttl_s INTEGER NOT NULL,
                    expires_at REAL NOT NULL,
                    session_key TEXT
                );
                CREATE TABLE IF NOT EXISTS locks (
                    resource TEXT PRIMARY KEY,
                    norm_key TEXT NOT NULL,
                    lock_kind TEXT NOT NULL,
                    holder_agent_id TEXT NOT NULL,
                    owner_session TEXT,
                    implicit INTEGER NOT NULL DEFAULT 0,
                    acquired_at REAL NOT NULL,
                    renewed_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS messages (
                    id TEXT PRIMARY KEY,
                    from_agent TEXT NOT NULL,
                    to_agent TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    body TEXT NOT NULL,
                    artifacts_json TEXT NOT NULL,
                    reply_to TEXT,
                    created_at REAL NOT NULL,
                    acked_by_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_locks_kind ON locks(lock_kind, expires_at);
                CREATE INDEX IF NOT EXISTS idx_messages_created ON messages(created_at);
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_by TEXT NOT NULL,
                    assigned_to TEXT,
                    claimed_by TEXT,
                    depends_on_json TEXT NOT NULL,
                    repo_path TEXT,
                    worktree_mode TEXT NOT NULL DEFAULT 'none',
                    base_ref TEXT,
                    worktree_path TEXT,
                    branch_name TEXT,
                    summary TEXT NOT NULL DEFAULT '',
                    artifacts_json TEXT NOT NULL DEFAULT '[]',
                    result_json TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    started_at REAL,
                    completed_at REAL
                );
                CREATE TABLE IF NOT EXISTS task_worktrees (
                    task_id TEXT PRIMARY KEY,
                    repo_path TEXT NOT NULL,
                    worktree_path TEXT NOT NULL,
                    branch_name TEXT NOT NULL,
                    base_ref TEXT,
                    owner_agent_id TEXT,
                    status TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    cleaned_at REAL
                );
                CREATE TABLE IF NOT EXISTS dispatch_runs (
                    run_id TEXT PRIMARY KEY,
                    task_id TEXT,
                    adapter TEXT NOT NULL,
                    agent_id TEXT,
                    created_by TEXT,
                    pid INTEGER,
                    cwd TEXT NOT NULL,
                    status TEXT NOT NULL,
                    exit_code INTEGER,
                    log_path TEXT NOT NULL,
                    summary TEXT NOT NULL DEFAULT '',
                    started_at REAL NOT NULL,
                    finished_at REAL
                );
                CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status, updated_at);
                CREATE INDEX IF NOT EXISTS idx_dispatch_status ON dispatch_runs(status, started_at);
                """
            )
            # Clean any stale locks/offline state? Wait: preserve valid locks if another view exists,
            # just reap truly expired ones right away.
            self._cleanup_expired_locked(time.time())
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._notify_all_lock_waiters_locked()
            self._notify_all_task_waiters_locked()
            self._conn.close()

    def bind_session_agent(self, session_key: str, agent_id: str) -> None:
        with self._lock:
            self._session_agents[session_key] = agent_id

    def unbind_session(self, session_key: str) -> int:
        released = 0
        with self._lock:
            self._session_agents.pop(session_key, None)
            cur = self._conn.execute(
                "DELETE FROM locks WHERE owner_session = ? AND implicit = 1",
                (session_key,),
            )
            released = cur.rowcount or 0
            if released:
                self._conn.commit()
                self._notify_all_lock_waiters_locked()
        return released

    def resolve_agent_id(self, session_key: str, explicit_agent_id: str | None = None) -> str:
        if explicit_agent_id is not None and explicit_agent_id.strip():
            return explicit_agent_id.strip()
        with self._lock:
            bound = self._session_agents.get(session_key)
            if bound:
                return bound
        return f"anon:{session_key}"

    def _cleanup_expired_locked(self, now: float) -> bool:
        """Must be called with self._lock held. Returns True if any lock was removed."""
        self._conn.execute("DELETE FROM agents WHERE expires_at <= ?", (now,))
        cur = self._conn.execute("DELETE FROM locks WHERE expires_at <= ?", (now,))
        lock_removed = (cur.rowcount or 0) > 0
        cutoff = now - MESSAGE_RETENTION_SECONDS
        self._conn.execute("DELETE FROM messages WHERE created_at < ?", (cutoff,))
        self._conn.execute(
            """
            DELETE FROM messages
            WHERE id NOT IN (
                SELECT id FROM messages ORDER BY created_at DESC LIMIT ?
            )
            """,
            (MAX_STORED_MESSAGES,),
        )
        return lock_removed

    def cleanup_expired(self) -> None:
        with self._lock:
            lock_removed = self._cleanup_expired_locked(time.time())
            self._conn.commit()
            if lock_removed:
                self._notify_all_lock_waiters_locked()

    def _notify_all_lock_waiters_locked(self) -> None:
        for waiter in list(self._lock_waiters):
            try:
                waiter.loop.call_soon_threadsafe(waiter.event.set)
            except RuntimeError:
                pass

    def _notify_mail_waiters_locked(self, to_agent: str, from_agent: str) -> None:
        for waiter in list(self._mail_waiters):
            if to_agent == "all" and waiter.agent_id != from_agent:
                matches = True
            elif waiter.agent_id == to_agent:
                matches = True
            else:
                matches = False
            if matches:
                try:
                    waiter.loop.call_soon_threadsafe(waiter.event.set)
                except RuntimeError:
                    pass

    def _notify_task_waiters_locked(self, task_id: str) -> None:
        for waiter in list(self._task_waiters):
            if task_id in waiter.task_ids:
                try:
                    waiter.loop.call_soon_threadsafe(waiter.event.set)
                except RuntimeError:
                    pass

    def _notify_all_task_waiters_locked(self) -> None:
        for waiter in list(self._task_waiters):
            try:
                waiter.loop.call_soon_threadsafe(waiter.event.set)
            except RuntimeError:
                pass

    def set_emergency_stopped(self, stopped: bool) -> int:
        released = 0
        with self._lock:
            self._emergency_stopped = stopped
            if stopped:
                cur = self._conn.execute("DELETE FROM locks")
                released = cur.rowcount or 0
                self._conn.commit()
            self._notify_all_lock_waiters_locked()
        return released

    def register_agent(
        self,
        *,
        action: str,
        session_key: str,
        agent_id: str | None = None,
        client_type: str = "other",
        workspace: str | None = None,
        capabilities: list[str] | None = None,
        ttl_s: int = DEFAULT_AGENT_TTL_SECONDS,
    ) -> dict[str, Any]:
        now = time.time()
        ttl = max(10, min(int(ttl_s), 3600))
        ctype = (client_type or "other").strip().lower()
        if ctype not in SUPPORTED_CLIENT_TYPES:
            raise ValueError(f"Unsupported client_type: {client_type!r}")
        caps = [str(item) for item in (capabilities or []) if str(item).strip()]

        with self._lock:
            lock_removed = self._cleanup_expired_locked(now)
            if action == "list":
                rows = self._conn.execute(
                    "SELECT agent_id, client_type, workspace, capabilities_json, status, registered_at, last_heartbeat, ttl_s, expires_at "
                    "FROM agents ORDER BY last_heartbeat DESC"
                ).fetchall()
                self._conn.commit()
                if lock_removed:
                    self._notify_all_lock_waiters_locked()
                agents = [
                    {
                        "agent_id": row["agent_id"],
                        "client_type": row["client_type"],
                        "workspace": row["workspace"],
                        "capabilities": json.loads(row["capabilities_json"]),
                        "status": row["status"],
                        "registered_at": row["registered_at"],
                        "last_heartbeat": row["last_heartbeat"],
                        "expires_in_s": round(max(0.0, row["expires_at"] - now), 2),
                    }
                    for row in rows
                ]
                return {"ok": True, "agents": agents, "count": len(agents)}

            if action == "register":
                chosen_id = (agent_id or f"{ctype}-{secrets.token_hex(4)}").strip()
                expires_at = now + ttl
                self._conn.execute(
                    """
                    INSERT INTO agents (agent_id, client_type, workspace, capabilities_json, status, registered_at, last_heartbeat, ttl_s, expires_at, session_key)
                    VALUES (?, ?, ?, ?, 'online', ?, ?, ?, ?, ?)
                    ON CONFLICT(agent_id) DO UPDATE SET
                        client_type=excluded.client_type,
                        workspace=COALESCE(excluded.workspace, agents.workspace),
                        capabilities_json=excluded.capabilities_json,
                        status='online',
                        last_heartbeat=excluded.last_heartbeat,
                        ttl_s=excluded.ttl_s,
                        expires_at=excluded.expires_at,
                        session_key=excluded.session_key
                    """,
                    (chosen_id, ctype, workspace, json.dumps(caps, ensure_ascii=False), now, now, ttl, expires_at, session_key),
                )
                self._session_agents[session_key] = chosen_id
                self._conn.commit()
                if lock_removed:
                    self._notify_all_lock_waiters_locked()
                return {
                    "ok": True,
                    "agent_id": chosen_id,
                    "client_type": ctype,
                    "workspace": workspace,
                    "capabilities": caps,
                    "status": "online",
                    "ttl_s": ttl,
                }

            if action == "heartbeat":
                chosen_id = self.resolve_agent_id(session_key, agent_id)
                expires_at = now + ttl
                cur = self._conn.execute(
                    "UPDATE agents SET last_heartbeat = ?, ttl_s = ?, expires_at = ?, status = 'online', session_key = ? WHERE agent_id = ?",
                    (now, ttl, expires_at, session_key, chosen_id),
                )
                if cur.rowcount == 0:
                    self._conn.execute(
                        """
                        INSERT INTO agents (agent_id, client_type, workspace, capabilities_json, status, registered_at, last_heartbeat, ttl_s, expires_at, session_key)
                        VALUES (?, ?, ?, ?, 'online', ?, ?, ?, ?, ?)
                        """,
                        (chosen_id, ctype, workspace, json.dumps(caps, ensure_ascii=False), now, now, ttl, expires_at, session_key),
                    )
                self._session_agents[session_key] = chosen_id
                self._conn.commit()
                if lock_removed:
                    self._notify_all_lock_waiters_locked()
                return {"ok": True, "agent_id": chosen_id, "status": "online", "ttl_s": ttl, "expires_in_s": float(ttl)}

            if action == "unregister":
                chosen_id = self.resolve_agent_id(session_key, agent_id)
                self._conn.execute("DELETE FROM agents WHERE agent_id = ?", (chosen_id,))
                del_locks = self._conn.execute("DELETE FROM locks WHERE holder_agent_id = ?", (chosen_id,))
                if self._session_agents.get(session_key) == chosen_id:
                    self._session_agents.pop(session_key, None)
                released = del_locks.rowcount or 0
                self._conn.commit()
                if lock_removed or released > 0:
                    self._notify_all_lock_waiters_locked()
                return {"ok": True, "agent_id": chosen_id, "unregistered": True, "released_locks": released}

            raise ValueError(f"Unsupported agent_register action: {action!r}")

    def _find_conflicting_locks_locked(
        self,
        *,
        resource: str,
        lock_kind: str,
        norm_key: str,
        agent_id: str,
    ) -> list[sqlite3.Row]:
        if lock_kind == "path":
            rows = self._conn.execute(
                "SELECT * FROM locks WHERE lock_kind = 'path' AND holder_agent_id != ?",
                (agent_id,),
            ).fetchall()
            return [row for row in rows if paths_conflict(norm_key, row["norm_key"])]
        rows = self._conn.execute(
            "SELECT * FROM locks WHERE resource = ? AND holder_agent_id != ?",
            (resource, agent_id),
        ).fetchall()
        return list(rows)

    def try_acquire_lock(
        self,
        *,
        resource: str,
        agent_id: str,
        session_key: str,
        ttl_s: int = DEFAULT_LOCK_TTL_SECONDS,
        implicit: bool = False,
    ) -> dict[str, Any]:
        canonical, lock_kind, norm_key = parse_lock_resource(resource)
        ttl = max(1, min(int(ttl_s), MAX_LOCK_TTL_SECONDS))
        now = time.time()

        with self._lock:
            lock_removed = self._cleanup_expired_locked(now)
            if self._emergency_stopped:
                self._conn.commit()
                if lock_removed:
                    self._notify_all_lock_waiters_locked()
                return {
                    "ok": False,
                    "acquired": False,
                    "error_code": "EMERGENCY_STOP",
                    "resource": canonical,
                    "holder_agent_id": None,
                    "expires_in_s": 0.0,
                    "reason": "Emergency stop is active; coordination locks are frozen until restart.",
                }

            conflicts = self._find_conflicting_locks_locked(
                resource=canonical, lock_kind=lock_kind, norm_key=norm_key, agent_id=agent_id,
            )
            if conflicts:
                blocker = min(conflicts, key=lambda r: r["expires_at"])
                expires_in = round(max(0.0, blocker["expires_at"] - now), 2)
                self._conn.commit()
                if lock_removed:
                    self._notify_all_lock_waiters_locked()
                return {
                    "ok": False,
                    "acquired": False,
                    "error_code": "LOCK_HELD",
                    "resource": canonical,
                    "conflicting_resource": blocker["resource"],
                    "holder_agent_id": blocker["holder_agent_id"],
                    "expires_in_s": expires_in,
                    "reason": (
                        f"Resource {canonical} conflicts with active lock {blocker['resource']} "
                        f"held by {blocker['holder_agent_id']} (expires in {expires_in}s)."
                    ),
                }

            existing = self._conn.execute("SELECT * FROM locks WHERE resource = ?", (canonical,)).fetchone()
            effective_implicit = int(implicit and (existing is None or bool(existing["implicit"])))
            expires_at = now + ttl
            if implicit and existing is not None and not existing["implicit"]:
                expires_at = max(float(existing["expires_at"]), expires_at)
            if existing is not None:
                self._conn.execute(
                    "UPDATE locks SET renewed_at = ?, expires_at = ?, owner_session = ?, implicit = ? WHERE resource = ?",
                    (now, expires_at, session_key, effective_implicit, canonical),
                )
            else:
                self._conn.execute(
                    """
                    INSERT INTO locks (resource, norm_key, lock_kind, holder_agent_id, owner_session, implicit, acquired_at, renewed_at, expires_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (canonical, norm_key, lock_kind, agent_id, session_key, effective_implicit, now, now, expires_at),
                )
            self._conn.commit()
            if lock_removed:
                self._notify_all_lock_waiters_locked()
            return {
                "ok": True,
                "acquired": True,
                "resource": canonical,
                "holder_agent_id": agent_id,
                "ttl_s": ttl,
                "expires_in_s": float(ttl),
            }

    async def acquire_lock_async(
        self,
        *,
        resource: str,
        agent_id: str,
        session_key: str,
        ttl_s: int = DEFAULT_LOCK_TTL_SECONDS,
        wait_timeout_s: float = 0.0,
    ) -> dict[str, Any]:
        wait_budget = max(0.0, min(float(wait_timeout_s or 0.0), MAX_LOCK_WAIT_SECONDS))
        result = self.try_acquire_lock(resource=resource, agent_id=agent_id, session_key=session_key, ttl_s=ttl_s)
        if result["ok"] or wait_budget <= 0.0 or result.get("error_code") == "EMERGENCY_STOP":
            return result

        loop = asyncio.get_running_loop()
        deadline = time.monotonic() + wait_budget
        while True:
            event = asyncio.Event()
            waiter = _LockWaiter(loop=loop, event=event)
            with self._lock:
                self._lock_waiters.append(waiter)
            try:
                # Re-check immediately after registering waiter to prevent missed notifications.
                result = self.try_acquire_lock(resource=resource, agent_id=agent_id, session_key=session_key, ttl_s=ttl_s)
                if result["ok"] or result.get("error_code") == "EMERGENCY_STOP":
                    return result
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    return result
                conflict_expiry = max(0.05, float(result.get("expires_in_s") or remaining))
                sleep_slice = min(remaining, conflict_expiry)
                try:
                    await asyncio.wait_for(event.wait(), timeout=sleep_slice)
                except asyncio.TimeoutError:
                    pass
            finally:
                with self._lock:
                    if waiter in self._lock_waiters:
                        self._lock_waiters.remove(waiter)
            result = self.try_acquire_lock(resource=resource, agent_id=agent_id, session_key=session_key, ttl_s=ttl_s)
            if result["ok"] or result.get("error_code") == "EMERGENCY_STOP" or time.monotonic() >= deadline:
                return result

    def renew_lock(self, *, resource: str, agent_id: str, ttl_s: int = DEFAULT_LOCK_TTL_SECONDS) -> dict[str, Any]:
        canonical, _, _ = parse_lock_resource(resource)
        ttl = max(1, min(int(ttl_s), MAX_LOCK_TTL_SECONDS))
        now = time.time()
        with self._lock:
            lock_removed = self._cleanup_expired_locked(now)
            if self._emergency_stopped:
                self._conn.commit()
                if lock_removed:
                    self._notify_all_lock_waiters_locked()
                return {
                    "ok": False,
                    "renewed": False,
                    "error_code": "EMERGENCY_STOP",
                    "resource": canonical,
                    "holder_agent_id": None,
                    "expires_in_s": 0.0,
                    "reason": "Emergency stop is active.",
                }
            row = self._conn.execute("SELECT * FROM locks WHERE resource = ?", (canonical,)).fetchone()
            if row is None:
                self._conn.commit()
                if lock_removed:
                    self._notify_all_lock_waiters_locked()
                return {
                    "ok": False,
                    "renewed": False,
                    "error_code": "LOCK_NOT_FOUND",
                    "resource": canonical,
                    "holder_agent_id": None,
                    "expires_in_s": 0.0,
                    "reason": f"No active lock exists for {canonical}.",
                }
            if row["holder_agent_id"] != agent_id:
                expires_in = round(max(0.0, row["expires_at"] - now), 2)
                self._conn.commit()
                return {
                    "ok": False,
                    "renewed": False,
                    "error_code": "LOCK_HELD",
                    "resource": canonical,
                    "holder_agent_id": row["holder_agent_id"],
                    "expires_in_s": expires_in,
                    "reason": f"Resource {canonical} is held by {row['holder_agent_id']}.",
                }
            self._conn.execute(
                "UPDATE locks SET renewed_at = ?, expires_at = ? WHERE resource = ?",
                (now, now + ttl, canonical),
            )
            self._conn.commit()
            return {
                "ok": True,
                "renewed": True,
                "resource": canonical,
                "holder_agent_id": agent_id,
                "ttl_s": ttl,
                "expires_in_s": float(ttl),
            }

    def release_lock(self, *, resource: str, agent_id: str) -> dict[str, Any]:
        canonical, _, _ = parse_lock_resource(resource)
        now = time.time()
        with self._lock:
            lock_removed = self._cleanup_expired_locked(now)
            row = self._conn.execute("SELECT * FROM locks WHERE resource = ?", (canonical,)).fetchone()
            if row is None:
                self._conn.commit()
                if lock_removed:
                    self._notify_all_lock_waiters_locked()
                return {"ok": True, "released": False, "resource": canonical}
            if row["holder_agent_id"] != agent_id:
                expires_in = round(max(0.0, row["expires_at"] - now), 2)
                self._conn.commit()
                return {
                    "ok": False,
                    "released": False,
                    "error_code": "LOCK_HELD",
                    "resource": canonical,
                    "holder_agent_id": row["holder_agent_id"],
                    "expires_in_s": expires_in,
                    "reason": f"Only holder {row['holder_agent_id']} may release {canonical}.",
                }
            self._conn.execute("DELETE FROM locks WHERE resource = ?", (canonical,))
            self._conn.commit()
            self._notify_all_lock_waiters_locked()
            return {"ok": True, "released": True, "resource": canonical, "holder_agent_id": agent_id}

    def release_implicit_locks(self, agent_id: str | None = None, *, resource: str = "foreground_input") -> int:
        now = time.time()
        with self._lock:
            self._cleanup_expired_locked(now)
            if agent_id is None:
                cur = self._conn.execute("DELETE FROM locks WHERE resource = ? AND implicit = 1", (resource,))
            else:
                cur = self._conn.execute(
                    "DELETE FROM locks WHERE resource = ? AND holder_agent_id = ? AND implicit = 1",
                    (resource, agent_id),
                )
            removed = cur.rowcount or 0
            self._conn.commit()
            if removed:
                self._notify_all_lock_waiters_locked()
            return removed

    def release_all_locks(self) -> int:
        with self._lock:
            cur = self._conn.execute("DELETE FROM locks")
            removed = cur.rowcount or 0
            self._conn.commit()
            self._notify_all_lock_waiters_locked()
            return removed

    def lock_status(self, *, resource: str | None = None) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            lock_removed = self._cleanup_expired_locked(now)
            if resource:
                canonical, lock_kind, norm_key = parse_lock_resource(resource)
                rows = self._conn.execute("SELECT * FROM locks ORDER BY acquired_at ASC").fetchall()
                matches = []
                for row in rows:
                    if row["resource"] == canonical or (lock_kind == "path" and row["lock_kind"] == "path" and paths_conflict(norm_key, row["norm_key"])):
                        matches.append(self._serialize_lock(row, now))
                self._conn.commit()
                if lock_removed:
                    self._notify_all_lock_waiters_locked()
                return {"ok": True, "resource": canonical, "locks": matches, "count": len(matches)}
            rows = self._conn.execute("SELECT * FROM locks ORDER BY acquired_at ASC").fetchall()
            self._conn.commit()
            if lock_removed:
                self._notify_all_lock_waiters_locked()
            locks = [self._serialize_lock(row, now) for row in rows]
            return {"ok": True, "locks": locks, "count": len(locks)}

    @staticmethod
    def _serialize_lock(row: sqlite3.Row, now: float) -> dict[str, Any]:
        return {
            "resource": row["resource"],
            "lock_kind": row["lock_kind"],
            "holder_agent_id": row["holder_agent_id"],
            "implicit": bool(row["implicit"]),
            "acquired_at": row["acquired_at"],
            "expires_in_s": round(max(0.0, row["expires_at"] - now), 2),
        }

    def send_mail(
        self,
        *,
        from_agent: str,
        to_agent: str,
        subject: str,
        body: str,
        artifacts: list[str] | None = None,
        reply_to: str | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        target = (to_agent or "").strip()
        if not target:
            raise ValueError("to_agent must not be empty.")
        msg_id = f"msg-{secrets.token_hex(8)}"
        clean_artifacts = [str(item) for item in (artifacts or []) if str(item).strip()]
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO messages (id, from_agent, to_agent, subject, body, artifacts_json, reply_to, created_at, acked_by_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, '[]')
                """,
                (
                    msg_id,
                    from_agent,
                    target,
                    subject,
                    body,
                    json.dumps(clean_artifacts, ensure_ascii=False),
                    reply_to,
                    now,
                ),
            )
            self._cleanup_expired_locked(now)
            self._conn.commit()
            self._notify_mail_waiters_locked(target, from_agent)
        return {
            "ok": True,
            "message_id": msg_id,
            "from_agent": from_agent,
            "to_agent": target,
            "subject": subject,
            "created_at": now,
        }

    def list_inbox(
        self,
        *,
        agent_id: str,
        include_acked: bool = False,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        now = time.time()
        cap = max(1, min(int(limit), 200))
        with self._lock:
            self._cleanup_expired_locked(now)
            rows = self._conn.execute(
                """
                SELECT * FROM messages
                WHERE to_agent = ? OR (to_agent = 'all' AND from_agent != ?)
                ORDER BY created_at ASC
                """,
                (agent_id, agent_id),
            ).fetchall()
            self._conn.commit()

        results: list[dict[str, Any]] = []
        for row in rows:
            acked_by = json.loads(row["acked_by_json"])
            acked = agent_id in acked_by
            if acked and not include_acked:
                continue
            results.append(
                {
                    "id": row["id"],
                    "from_agent": row["from_agent"],
                    "to_agent": row["to_agent"],
                    "subject": row["subject"],
                    "body": row["body"],
                    "artifacts": json.loads(row["artifacts_json"]),
                    "reply_to": row["reply_to"],
                    "created_at": row["created_at"],
                    "acked": acked,
                }
            )
        if len(results) > cap:
            return results[-cap:]
        return results

    def ack_mail(self, *, agent_id: str, message_ids: list[str]) -> dict[str, Any]:
        ids = [str(item).strip() for item in message_ids if str(item).strip()]
        if not ids:
            return {"ok": True, "acked_count": 0}
        acked_count = 0
        with self._lock:
            for msg_id in ids:
                row = self._conn.execute("SELECT acked_by_json FROM messages WHERE id = ?", (msg_id,)).fetchone()
                if row is None:
                    continue
                acked_by = json.loads(row["acked_by_json"])
                if agent_id not in acked_by:
                    acked_by.append(agent_id)
                    self._conn.execute(
                        "UPDATE messages SET acked_by_json = ? WHERE id = ?",
                        (json.dumps(acked_by, ensure_ascii=False), msg_id),
                    )
                    acked_count += 1
            self._conn.commit()
        return {"ok": True, "acked_count": acked_count, "agent_id": agent_id}

    async def wait_mail_async(
        self,
        *,
        agent_id: str,
        timeout_s: float = DEFAULT_MAIL_WAIT_SECONDS,
        limit: int = 50,
    ) -> dict[str, Any]:
        budget = max(0.1, min(float(timeout_s), MAX_MAIL_WAIT_SECONDS))
        messages = self.list_inbox(agent_id=agent_id, include_acked=False, limit=limit)
        if messages:
            return {"ok": True, "messages": messages, "count": len(messages), "timed_out": False}

        loop = asyncio.get_running_loop()
        event = asyncio.Event()
        waiter = _MailWaiter(agent_id=agent_id, loop=loop, event=event)
        with self._lock:
            self._mail_waiters.append(waiter)
        try:
            # Re-check under waiter registration to guarantee zero missed notifications.
            messages = self.list_inbox(agent_id=agent_id, include_acked=False, limit=limit)
            if messages:
                return {"ok": True, "messages": messages, "count": len(messages), "timed_out": False}
            try:
                await asyncio.wait_for(event.wait(), timeout=budget)
                timed_out = False
            except asyncio.TimeoutError:
                timed_out = True
        finally:
            with self._lock:
                if waiter in self._mail_waiters:
                    self._mail_waiters.remove(waiter)
        messages = self.list_inbox(agent_id=agent_id, include_acked=False, limit=limit)
        return {
            "ok": True,
            "messages": messages,
            "count": len(messages),
            "timed_out": timed_out and not messages,
        }

    def release_agent_locks(self, agent_id: str) -> int:
        now = time.time()
        with self._lock:
            self._cleanup_expired_locked(now)
            cur = self._conn.execute("DELETE FROM locks WHERE holder_agent_id = ?", (agent_id,))
            removed = cur.rowcount or 0
            self._conn.commit()
            if removed:
                self._notify_all_lock_waiters_locked()
            return removed

    @staticmethod
    def _serialize_task(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "task_id": row["id"],
            "title": row["title"],
            "description": row["description"],
            "status": row["status"],
            "created_by": row["created_by"],
            "assigned_to": row["assigned_to"],
            "claimed_by": row["claimed_by"],
            "depends_on": json.loads(row["depends_on_json"]),
            "repo_path": row["repo_path"],
            "worktree_mode": row["worktree_mode"],
            "base_ref": row["base_ref"],
            "worktree_path": row["worktree_path"],
            "branch_name": row["branch_name"],
            "summary": row["summary"],
            "artifacts": json.loads(row["artifacts_json"]),
            "result": json.loads(row["result_json"]) if row["result_json"] else None,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "started_at": row["started_at"],
            "completed_at": row["completed_at"],
        }

    def _blocking_deps_locked(self, depends_on: list[str]) -> list[str]:
        if not depends_on:
            return []
        placeholders = ",".join("?" for _ in depends_on)
        rows = self._conn.execute(
            f"SELECT id, status FROM tasks WHERE id IN ({placeholders})",
            tuple(depends_on),
        ).fetchall()
        statuses = {row["id"]: row["status"] for row in rows}
        return [dep for dep in depends_on if statuses.get(dep) != "done"]

    def check_task_ready(self, task_id: str) -> tuple[bool, list[str], dict[str, Any] | None]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                return False, [], None
            deps = json.loads(row["depends_on_json"])
            blocking = self._blocking_deps_locked(deps)
            return len(blocking) == 0, blocking, self._serialize_task(row)

    def create_task(
        self,
        *,
        title: str,
        created_by: str,
        description: str = "",
        assigned_to: str | None = None,
        depends_on: list[str] | None = None,
        repo_path: str | None = None,
        worktree_mode: str = "none",
        base_ref: str | None = None,
    ) -> dict[str, Any]:
        clean_title = (title or "").strip()
        if not clean_title:
            raise ValueError("Task title must not be empty.")
        wt_mode = (worktree_mode or "none").strip().lower()
        if wt_mode not in {"none", "auto"}:
            raise ValueError("worktree_mode must be 'none' or 'auto'.")
        clean_base_ref = validate_base_ref(base_ref)
        clean_repo: str | None = None
        if wt_mode == "auto":
            if not repo_path:
                raise ValueError("repo_path is required when worktree_mode='auto'.")
            clean_repo = str(validate_repo_path(repo_path, worktrees_root=self.worktree_manager.worktrees_root))
        elif repo_path and repo_path.strip():
            clean_repo = str(Path(repo_path.strip()).expanduser().resolve())

        deps: list[str] = []
        for item in depends_on or []:
            text = str(item).strip()
            if text and text not in deps:
                deps.append(text)

        now = time.time()
        task_id = f"task-{secrets.token_hex(6)}"
        with self._lock:
            if deps:
                placeholders = ",".join("?" for _ in deps)
                found = {
                    row["id"]
                    for row in self._conn.execute(
                        f"SELECT id FROM tasks WHERE id IN ({placeholders})", tuple(deps),
                    ).fetchall()
                }
                missing = [d for d in deps if d not in found]
                if missing:
                    raise ValueError(f"Unknown dependency task_id(s): {', '.join(missing)}")
            self._conn.execute(
                """
                INSERT INTO tasks (
                    id, title, description, status, created_by, assigned_to, claimed_by,
                    depends_on_json, repo_path, worktree_mode, base_ref, worktree_path, branch_name,
                    summary, artifacts_json, result_json, created_at, updated_at, started_at, completed_at
                )
                VALUES (?, ?, ?, 'pending', ?, ?, NULL, ?, ?, ?, ?, NULL, NULL, '', '[]', NULL, ?, ?, NULL, NULL)
                """,
                (
                    task_id,
                    clean_title,
                    description or "",
                    created_by,
                    assigned_to.strip() if assigned_to and assigned_to.strip() else None,
                    json.dumps(deps, ensure_ascii=False),
                    clean_repo,
                    wt_mode,
                    clean_base_ref,
                    now,
                    now,
                ),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        assert row is not None
        return {"ok": True, "task": self._serialize_task(row)}

    def get_task(self, *, task_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                return {
                    "ok": False,
                    "error_code": "TASK_NOT_FOUND",
                    "task_id": task_id,
                    "reason": f"Task {task_id!r} does not exist.",
                }
            return {"ok": True, "task": self._serialize_task(row)}

    def list_tasks(
        self,
        *,
        status: str | None = None,
        assigned_to: str | None = None,
        claimed_by: str | None = None,
        prefix: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            if status not in TASK_STATUSES:
                raise ValueError(f"Unsupported task status filter: {status!r}")
            clauses.append("status = ?")
            params.append(status)
        if assigned_to:
            clauses.append("assigned_to = ?")
            params.append(assigned_to)
        if claimed_by:
            clauses.append("claimed_by = ?")
            params.append(claimed_by)
        if prefix:
            clauses.append("(id LIKE ? OR title LIKE ?)")
            like = f"{prefix}%"
            params.extend([like, f"%{prefix}%"])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        cap = max(1, min(int(limit), 200))
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM tasks {where} ORDER BY updated_at DESC LIMIT ?",
                (*params, cap),
            ).fetchall()
        tasks = [self._serialize_task(r) for r in rows]
        return {"ok": True, "tasks": tasks, "count": len(tasks)}

    async def claim_task_async(self, *, task_id: str, agent_id: str, session_key: str) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            if self._emergency_stopped:
                return {
                    "ok": False,
                    "claimed": False,
                    "error_code": "EMERGENCY_STOP",
                    "task_id": task_id,
                    "reason": "Emergency stop is active; tasks cannot be claimed until restart.",
                }
            row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                return {
                    "ok": False,
                    "claimed": False,
                    "error_code": "TASK_NOT_FOUND",
                    "task_id": task_id,
                    "reason": f"Task {task_id!r} does not exist.",
                }
            if row["status"] != "pending":
                return {
                    "ok": False,
                    "claimed": False,
                    "error_code": "TASK_ALREADY_CLAIMED",
                    "task_id": task_id,
                    "current_status": row["status"],
                    "claimed_by": row["claimed_by"],
                    "reason": f"Task {task_id} is already {row['status']} (claimed_by={row['claimed_by']}).",
                }
            deps = json.loads(row["depends_on_json"])
            blocking = self._blocking_deps_locked(deps)
            if blocking:
                return {
                    "ok": False,
                    "claimed": False,
                    "error_code": "DEPENDENCIES_UNMET",
                    "task_id": task_id,
                    "blocking_task_ids": blocking,
                    "reason": f"Task {task_id} is blocked by unfinished dependency task(s): {', '.join(blocking)}.",
                }
            cur = self._conn.execute(
                """
                UPDATE tasks
                SET status = 'claimed', claimed_by = ?, assigned_to = COALESCE(assigned_to, ?), updated_at = ?
                WHERE id = ? AND status = 'pending'
                """,
                (agent_id, agent_id, now, task_id),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                latest = self._conn.execute("SELECT status, claimed_by FROM tasks WHERE id = ?", (task_id,)).fetchone()
                return {
                    "ok": False,
                    "claimed": False,
                    "error_code": "TASK_ALREADY_CLAIMED",
                    "task_id": task_id,
                    "current_status": latest["status"] if latest else None,
                    "claimed_by": latest["claimed_by"] if latest else None,
                    "reason": f"Task {task_id} was claimed concurrently.",
                }
            wt_mode = row["worktree_mode"]
            repo_path = row["repo_path"]
            base_ref = row["base_ref"]
            existing_wt = row["worktree_path"]

        worktree_info: dict[str, Any] | None = None
        lock_info: dict[str, Any] | None = None
        if wt_mode == "auto":
            if not repo_path:
                self._rollback_claim(task_id, agent_id)
                raise ValueError("Task has worktree_mode='auto' without repo_path.")
            try:
                if existing_wt and Path(existing_wt).is_dir():
                    worktree_info = {
                        "repo_path": repo_path,
                        "worktree_path": existing_wt,
                        "branch_name": row["branch_name"] or f"agent/{task_id}",
                    }
                else:
                    worktree_info = await self.worktree_manager.create_worktree_async(
                        repo_path=repo_path, task_id=task_id, base_ref=base_ref,
                    )
                lock_info = self.try_acquire_lock(
                    resource=f"path:{worktree_info['worktree_path']}",
                    agent_id=agent_id,
                    session_key=session_key,
                    ttl_s=MAX_LOCK_TTL_SECONDS,
                )
                if not lock_info.get("ok"):
                    self._rollback_claim(task_id, agent_id)
                    return {
                        "ok": False,
                        "claimed": False,
                        "error_code": lock_info.get("error_code", "LOCK_HELD"),
                        "task_id": task_id,
                        "reason": lock_info.get("reason", "Could not acquire worktree path lock."),
                    }
            except Exception as exc:
                self._rollback_claim(task_id, agent_id)
                raise ValueError(f"Failed to provision isolated worktree for {task_id}: {exc}") from None

        ts = time.time()
        with self._lock:
            if worktree_info is not None:
                self._conn.execute(
                    """
                    UPDATE tasks
                    SET repo_path = ?, worktree_path = ?, branch_name = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (worktree_info["repo_path"], worktree_info["worktree_path"], worktree_info["branch_name"], ts, task_id),
                )
                self._conn.execute(
                    """
                    INSERT INTO task_worktrees (
                        task_id, repo_path, worktree_path, branch_name, base_ref, owner_agent_id, status, created_at, cleaned_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, 'active', ?, NULL)
                    ON CONFLICT(task_id) DO UPDATE SET
                        repo_path=excluded.repo_path,
                        worktree_path=excluded.worktree_path,
                        branch_name=excluded.branch_name,
                        owner_agent_id=excluded.owner_agent_id,
                        status='active',
                        cleaned_at=NULL
                    """,
                    (
                        task_id,
                        worktree_info["repo_path"],
                        worktree_info["worktree_path"],
                        worktree_info["branch_name"],
                        base_ref,
                        agent_id,
                        ts,
                    ),
                )
            self._conn.commit()
            updated = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            self._notify_task_waiters_locked(task_id)
        assert updated is not None
        return {
            "ok": True,
            "claimed": True,
            "task": self._serialize_task(updated),
            "worktree": worktree_info,
            "lock": lock_info,
        }

    def _rollback_claim(self, task_id: str, agent_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE tasks SET status = 'pending', claimed_by = NULL, updated_at = ? WHERE id = ? AND status = 'claimed' AND claimed_by = ?",
                (time.time(), task_id, agent_id),
            )
            self._conn.commit()
            self._notify_task_waiters_locked(task_id)

    def update_task(
        self,
        *,
        task_id: str,
        agent_id: str,
        status: str | None = None,
        summary: str | None = None,
        artifacts: list[str] | None = None,
        assigned_to: str | None = None,
        result: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                return {
                    "ok": False,
                    "error_code": "TASK_NOT_FOUND",
                    "task_id": task_id,
                    "reason": f"Task {task_id!r} does not exist.",
                }
            next_status = status or row["status"]
            if next_status not in TASK_STATUSES:
                raise ValueError(f"Unsupported task status: {next_status!r}")
            claimed_by = row["claimed_by"] or (agent_id if next_status in {"claimed", "in_progress", "in_review"} else None)
            new_assigned = assigned_to.strip() if assigned_to is not None and assigned_to.strip() else row["assigned_to"]
            new_summary = summary if summary is not None else row["summary"]
            new_artifacts = json.dumps([str(a) for a in artifacts if str(a).strip()], ensure_ascii=False) if artifacts is not None else row["artifacts_json"]
            new_result = json.dumps(result, ensure_ascii=False) if result is not None else row["result_json"]
            started_at = row["started_at"] or (now if next_status == "in_progress" else None)
            completed_at = row["completed_at"] or (now if next_status in TERMINAL_TASK_STATUSES else None)
            self._conn.execute(
                """
                UPDATE tasks
                SET status = ?, claimed_by = ?, assigned_to = ?, summary = ?, artifacts_json = ?, result_json = ?,
                    updated_at = ?, started_at = ?, completed_at = ?
                WHERE id = ?
                """,
                (next_status, claimed_by, new_assigned, new_summary, new_artifacts, new_result, now, started_at, completed_at, task_id),
            )
            self._conn.commit()
            updated = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            self._notify_task_waiters_locked(task_id)
        assert updated is not None
        return {"ok": True, "task": self._serialize_task(updated)}

    def complete_task(
        self,
        *,
        task_id: str,
        agent_id: str,
        status: str = "done",
        summary: str | None = None,
        artifacts: list[str] | None = None,
        result: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        final_status = (status or "done").strip().lower()
        if final_status not in {"done", "failed"}:
            raise ValueError("complete_task status must be 'done' or 'failed'.")
        return self.update_task(
            task_id=task_id,
            agent_id=agent_id,
            status=final_status,
            summary=summary,
            artifacts=artifacts,
            result=result,
        )

    def cancel_task(self, *, task_id: str, agent_id: str, summary: str | None = None) -> dict[str, Any]:
        return self.update_task(
            task_id=task_id,
            agent_id=agent_id,
            status="canceled",
            summary=summary,
        )

    def _evaluate_wait_locked(self, ids: list[str], mode: str) -> tuple[bool, list[dict[str, Any]], list[str], list[str]]:
        placeholders = ",".join("?" for _ in ids)
        rows = self._conn.execute(
            f"SELECT * FROM tasks WHERE id IN ({placeholders})",
            tuple(ids),
        ).fetchall()
        by_id = {row["id"]: self._serialize_task(row) for row in rows}
        ordered = [by_id[tid] for tid in ids if tid in by_id]
        completed = [t["task_id"] for t in ordered if t["status"] in TERMINAL_TASK_STATUSES]
        pending = [tid for tid in ids if tid not in by_id or by_id[tid]["status"] not in TERMINAL_TASK_STATUSES]
        ready = (len(completed) > 0) if mode == "any" else (len(completed) == len(ids))
        return ready, ordered, completed, pending

    async def wait_tasks_async(
        self,
        *,
        task_ids: list[str],
        mode: str = "all",
        timeout_s: float = DEFAULT_TASK_WAIT_SECONDS,
    ) -> dict[str, Any]:
        ids: list[str] = []
        for item in task_ids:
            tid = str(item).strip()
            if tid and tid not in ids:
                ids.append(tid)
        if not ids:
            raise ValueError("task_ids must contain at least one task ID.")
        wait_mode = (mode or "all").strip().lower()
        if wait_mode not in {"any", "all"}:
            raise ValueError("wait mode must be 'any' or 'all'.")
        budget = max(0.1, min(float(timeout_s), MAX_TASK_WAIT_SECONDS))

        with self._lock:
            ready, ordered, completed, pending = self._evaluate_wait_locked(ids, wait_mode)
            if ready:
                return {
                    "ok": True,
                    "mode": wait_mode,
                    "timed_out": False,
                    "tasks": ordered,
                    "completed_task_ids": completed,
                    "pending_task_ids": pending,
                }

        loop = asyncio.get_running_loop()
        deadline = time.monotonic() + budget
        timed_out = False
        while True:
            event = asyncio.Event()
            waiter = _TaskWaiter(task_ids=frozenset(ids), mode=wait_mode, loop=loop, event=event)
            with self._lock:
                self._task_waiters.append(waiter)
                ready, ordered, completed, pending = self._evaluate_wait_locked(ids, wait_mode)
            if ready:
                with self._lock:
                    if waiter in self._task_waiters:
                        self._task_waiters.remove(waiter)
                return {
                    "ok": True,
                    "mode": wait_mode,
                    "timed_out": False,
                    "tasks": ordered,
                    "completed_task_ids": completed,
                    "pending_task_ids": pending,
                }
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                with self._lock:
                    if waiter in self._task_waiters:
                        self._task_waiters.remove(waiter)
                timed_out = True
                break
            try:
                try:
                    await asyncio.wait_for(event.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    timed_out = True
            finally:
                with self._lock:
                    if waiter in self._task_waiters:
                        self._task_waiters.remove(waiter)
            with self._lock:
                ready, ordered, completed, pending = self._evaluate_wait_locked(ids, wait_mode)
            if ready or timed_out or time.monotonic() >= deadline:
                break

        return {
            "ok": True,
            "mode": wait_mode,
            "timed_out": not ready,
            "tasks": ordered,
            "completed_task_ids": completed,
            "pending_task_ids": pending,
        }

    async def cleanup_task_worktree_async(self, *, task_id: str, force: bool = False) -> dict[str, Any]:
        with self._lock:
            wt_row = self._conn.execute("SELECT * FROM task_worktrees WHERE task_id = ?", (task_id,)).fetchone()
            task_row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if task_row is None and wt_row is None:
                return {
                    "ok": False,
                    "cleaned": False,
                    "error_code": "TASK_NOT_FOUND",
                    "task_id": task_id,
                    "reason": f"Task {task_id!r} does not exist.",
                }
            repo_path = (wt_row["repo_path"] if wt_row else None) or (task_row["repo_path"] if task_row else None)
            wt_path = (wt_row["worktree_path"] if wt_row else None) or (task_row["worktree_path"] if task_row else None)
            branch_name = (wt_row["branch_name"] if wt_row else None) or (task_row["branch_name"] if task_row else None) or ""

        if not wt_path or not repo_path:
            return {"ok": True, "cleaned": False, "task_id": task_id, "reason": "No worktree attached to this task."}

        result = await self.worktree_manager.cleanup_worktree_async(
            repo_path=repo_path, worktree_path=wt_path, branch_name=branch_name, force=force,
        )
        result["task_id"] = task_id
        if result.get("ok"):
            _, norm_key = normalize_windows_path(wt_path)
            now = time.time()
            with self._lock:
                self._conn.execute(
                    "UPDATE task_worktrees SET status = 'cleaned', cleaned_at = ? WHERE task_id = ?",
                    (now, task_id),
                )
                self._conn.execute(
                    "UPDATE tasks SET worktree_path = NULL, updated_at = ? WHERE id = ?",
                    (now, task_id),
                )
                cur = self._conn.execute(
                    "DELETE FROM locks WHERE lock_kind = 'path' AND norm_key = ?",
                    (norm_key,),
                )
                self._conn.commit()
                if (cur.rowcount or 0) > 0:
                    self._notify_all_lock_waiters_locked()
        return result

    def record_dispatch_run(
        self,
        *,
        run_id: str,
        task_id: str | None,
        adapter: str,
        agent_id: str,
        created_by: str,
        pid: int | None,
        cwd: str,
        log_path: str,
        started_at: float,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO dispatch_runs (
                    run_id, task_id, adapter, agent_id, created_by, pid, cwd, status, exit_code, log_path, summary, started_at, finished_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'running', NULL, ?, '', ?, NULL)
                """,
                (run_id, task_id, adapter, agent_id, created_by, pid, cwd, log_path, started_at),
            )
            self._conn.commit()

    def update_dispatch_run(
        self,
        *,
        run_id: str,
        status: str,
        exit_code: int | None = None,
        summary: str | None = None,
        finished_at: float | None = None,
        pid: int | None = None,
    ) -> None:
        with self._lock:
            fields: list[str] = ["status = ?"]
            params: list[Any] = [status]
            if exit_code is not None:
                fields.append("exit_code = ?")
                params.append(exit_code)
            if summary is not None:
                fields.append("summary = ?")
                params.append(summary)
            if finished_at is not None:
                fields.append("finished_at = ?")
                params.append(finished_at)
            if pid is not None:
                fields.append("pid = ?")
                params.append(pid)
            params.append(run_id)
            self._conn.execute(f"UPDATE dispatch_runs SET {', '.join(fields)} WHERE run_id = ?", tuple(params))
            self._conn.commit()

    @staticmethod
    def _serialize_dispatch(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "run_id": row["run_id"],
            "task_id": row["task_id"],
            "adapter": row["adapter"],
            "agent_id": row["agent_id"],
            "created_by": row["created_by"],
            "pid": row["pid"],
            "cwd": row["cwd"],
            "status": row["status"],
            "exit_code": row["exit_code"],
            "log_path": row["log_path"],
            "summary": row["summary"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
        }

    def get_dispatch_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM dispatch_runs WHERE run_id = ?", (run_id,)).fetchone()
            return self._serialize_dispatch(row) if row is not None else None

    def list_dispatch_runs(
        self, *, status: str | None = None, task_id: str | None = None, limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if task_id:
            clauses.append("task_id = ?")
            params.append(task_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        cap = max(1, min(int(limit), 200))
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM dispatch_runs {where} ORDER BY started_at DESC LIMIT ?",
                (*params, cap),
            ).fetchall()
        return [self._serialize_dispatch(r) for r in rows]

    def count_running_dispatches(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS cnt FROM dispatch_runs WHERE status = 'running'").fetchone()
            return int(row["cnt"]) if row else 0

    def summary(self) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            lock_removed = self._cleanup_expired_locked(now)
            agent_rows = self._conn.execute(
                "SELECT agent_id, client_type, workspace, last_heartbeat, expires_at FROM agents ORDER BY last_heartbeat DESC"
            ).fetchall()
            lock_rows = self._conn.execute(
                "SELECT resource, lock_kind, holder_agent_id, implicit, acquired_at, expires_at FROM locks ORDER BY acquired_at ASC"
            ).fetchall()
            active_tasks_row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM tasks WHERE status IN ('pending', 'claimed', 'in_progress', 'in_review')"
            ).fetchone()
            running_dispatches_row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM dispatch_runs WHERE status = 'running'"
            ).fetchone()
            self._conn.commit()
            if lock_removed:
                self._notify_all_lock_waiters_locked()

        agents = [
            {
                "agent_id": r["agent_id"],
                "client_type": r["client_type"],
                "workspace": r["workspace"],
                "expires_in_s": round(max(0.0, r["expires_at"] - now), 2),
            }
            for r in agent_rows
        ]
        locks = [self._serialize_lock(r, now) for r in lock_rows]
        return {
            "online_count": len(agents),
            "online_agents": agents,
            "lock_count": len(locks),
            "active_locks": locks,
            "active_tasks": int(active_tasks_row["cnt"]) if active_tasks_row else 0,
            "running_dispatches": int(running_dispatches_row["cnt"]) if running_dispatches_row else 0,
            "emergency_stopped": self._emergency_stopped,
        }
