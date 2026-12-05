"""Windows lifetime guard for processes that execute a computer-control request."""

from contextvars import ContextVar
from contextlib import suppress
import ctypes as ct
from ctypes import wintypes as wt
import os
from pathlib import Path
import subprocess
import sys
import sysconfig
from threading import Lock
import time


class _BasicLimits(ct.Structure):
    _fields_ = [
        ("process_time", ct.c_int64), ("job_time", ct.c_int64), ("flags", wt.DWORD),
        ("minimum_working_set", ct.c_size_t), ("maximum_working_set", ct.c_size_t),
        ("active_limit", wt.DWORD), ("affinity", ct.c_size_t), ("priority", wt.DWORD),
        ("scheduling_class", wt.DWORD),
    ]


class JobLimits(ct.Structure):
    _fields_ = [
        ("limits", _BasicLimits), ("io", ct.c_uint64 * 6), ("process_memory", ct.c_size_t),
        ("job_memory", ct.c_size_t), ("peak_process_memory", ct.c_size_t), ("peak_job_memory", ct.c_size_t),
    ]


class _Accounting(ct.Structure):
    _fields_ = [("times", ct.c_int64 * 4), ("page_faults", wt.DWORD), ("total", wt.DWORD),
                ("active", wt.DWORD), ("terminated", wt.DWORD)]


class _ProcessList(ct.Structure):
    _fields_ = [("assigned", wt.DWORD), ("count", wt.DWORD), ("pids", ct.c_size_t * 64)]


class WorkerJob:
    """Keep native workers and their descendants in one kill-on-close Job."""

    def __init__(self, *, memory_mib: int | None = None, process_limit: int | None = None) -> None:
        self._lock = Lock()
        self._handle = None
        self._terminating_processes = {}
        if os.name != "nt":
            return
        kernel = ct.WinDLL("kernel32", use_last_error=True)

        def bind(name, result, *arguments):
            api = getattr(kernel, name)
            api.argtypes = arguments
            api.restype = result
            return api

        create = bind("CreateJobObjectW", wt.HANDLE, ct.c_void_p, wt.LPCWSTR)
        set_information = bind("SetInformationJobObject", wt.BOOL, wt.HANDLE, ct.c_int, ct.c_void_p, wt.DWORD)
        self._assign = bind("AssignProcessToJobObject", wt.BOOL, wt.HANDLE, wt.HANDLE)
        self._is_member = bind("IsProcessInJob", wt.BOOL, wt.HANDLE, wt.HANDLE, ct.POINTER(wt.BOOL))
        self._open = bind("OpenProcess", wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
        self._terminate = bind("TerminateJobObject", wt.BOOL, wt.HANDLE, wt.UINT)
        self._query = bind("QueryInformationJobObject", wt.BOOL, wt.HANDLE, ct.c_int, ct.c_void_p, wt.DWORD,
                           ct.POINTER(wt.DWORD))
        self._wait = bind("WaitForSingleObject", wt.DWORD, wt.HANDLE, wt.DWORD)
        self._close = bind("CloseHandle", wt.BOOL, wt.HANDLE)
        handle = create(None, None)
        if not handle:
            raise ct.WinError(ct.get_last_error())
        limits = JobLimits()
        limits.limits.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if memory_mib is not None:
            limits.limits.flags |= 0x0200  # JOB_OBJECT_LIMIT_JOB_MEMORY
            limits.job_memory = memory_mib * 1024 * 1024
        if process_limit is not None:
            limits.limits.flags |= 0x0008  # JOB_OBJECT_LIMIT_ACTIVE_PROCESS
            limits.limits.active_limit = process_limit
        if not set_information(handle, 9, ct.byref(limits), ct.sizeof(limits)):
            error = ct.WinError(ct.get_last_error())
            self._close(handle)
            raise error
        self._handle = handle

    def add_handle(self, process_handle: int) -> None:
        if os.name != "nt":
            return
        with self._lock:
            if self._handle is None:
                raise OSError("The local computer-control worker job is closed.")
            if not self._assign(self._handle, process_handle):
                raise ct.WinError(ct.get_last_error())

    def add_process(self, pid: int) -> None:
        if os.name != "nt":
            return
        handle = self._open(0x0101, False, pid)  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
        if not handle:
            raise ct.WinError(ct.get_last_error())
        try:
            self.add_handle(handle)
        finally:
            self._close(handle)

    def contains(self, pid: int) -> bool:
        """Check the OS job membership of a desktop window's owning process."""
        with self._lock:
            if self._handle is None:
                return False
            process = self._open(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not process:
                error = ct.get_last_error()
                if error == 87:  # A process that has already exited cannot own a window.
                    return False
                raise ct.WinError(error)
            try:
                member = wt.BOOL()
                if not self._is_member(process, self._handle, ct.byref(member)):
                    raise ct.WinError(ct.get_last_error())
                return bool(member.value)
            finally:
                self._close(process)

    def member_exited(self, pid: int, *, timeout_ms: int = 0) -> bool:
        """Wait on the exact process only while its handle identifies a Job member."""
        with self._lock:
            if self._handle is None:
                return False
            process = self._open(0x00101000, False, pid)  # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
            if not process:
                return ct.get_last_error() == 87  # The supplied PID has already exited.
            member = wt.BOOL()
            if not self._is_member(process, self._handle, ct.byref(member)) or not member.value:
                self._close(process)
                return True
        try:
            return self._wait(process, timeout_ms) == 0
        finally:
            self._close(process)

    def stop(self) -> None:
        with self._lock:
            if self._handle is not None:
                handle, self._handle = self._handle, None
                try:
                    self._terminate(handle, 1)
                finally:
                    closed = self._close(handle)
                    for process in self._terminating_processes.values():
                        self._close(process)
                    self._terminating_processes.clear()
                    if not closed:
                        raise ct.WinError(ct.get_last_error())

    def terminate(self) -> None:
        """Signal tree termination while retaining the handle for accounting."""
        with self._lock:
            if self._handle is None:
                return
            try:
                self._remember_process_handles()
            finally:
                if not self._terminate(self._handle, 1):
                    raise ct.WinError(ct.get_last_error())

    def _remember_process_handles(self) -> None:
        processes = _ProcessList()
        if not self._query(self._handle, 3, ct.byref(processes), ct.sizeof(processes), None):
            raise ct.WinError(ct.get_last_error())
        for pid in processes.pids[:processes.count]:
            if pid in self._terminating_processes:
                continue
            process = self._open(0x00101000, False, pid)  # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
            if not process:
                if ct.get_last_error() != 87:
                    raise ct.WinError(ct.get_last_error())
                continue
            member = wt.BOOL()
            if self._is_member(process, self._handle, ct.byref(member)) and member.value:
                self._terminating_processes[pid] = process
            else:
                self._close(process)

    def wait_for_exit(self, timeout: float) -> bool:
        """Job accounting can reach zero before the last process handle signals."""
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                if self._handle is None:
                    return False
                accounting = _Accounting()
                if not self._query(self._handle, 1, ct.byref(accounting), ct.sizeof(accounting), None):
                    return False
                if not accounting.active and all(self._wait(process, 0) == 0
                                                 for process in self._terminating_processes.values()):
                    return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.005)

current_job: ContextVar[WorkerJob | None] = ContextVar("worker_job", default=None)


def guard_worker(process) -> None:
    if job := current_job.get():
        try:
            job.add_process(process.pid)
        except OSError:
            with suppress(OSError):
                process.kill()
            raise


def start_python_worker(module: str, *arguments: str, stderr=subprocess.DEVNULL,
                        text: bool = False) -> subprocess.Popen:
    """Start the interpreter directly so a venv launcher cannot spawn outside the Job."""
    source = str(Path(__file__).resolve().parents[1])
    bootstrap = (
        "import runpy, sys; "
        "sys.path[:0] = list(dict.fromkeys(sys.argv[1:4])); del sys.argv[1:4]; "
        "runpy.run_module(sys.argv.pop(1), run_name='__main__')"
    )
    purelib, platlib = sysconfig.get_path("purelib"), sysconfig.get_path("platlib")
    process = subprocess.Popen(
        [sys._base_executable, "-I", "-B", "-c", bootstrap, source, purelib, platlib, module, *arguments],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
        text=text, encoding="utf-8" if text else None, bufsize=1 if text else -1,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    try:
        guard_worker(process)
    except OSError:
        process.wait(timeout=2)
        process.stdin.close()
        process.stdout.close()
        raise
    return process
