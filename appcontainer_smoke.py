"""Verify the actual diagnostic sandbox, including under the public launcher's Job Object."""

import ctypes
from pathlib import Path
import runpy
import socket
import sys
from tempfile import TemporaryDirectory
from time import monotonic

from gemini_computer_use.powershell_sandbox import SandboxError, run_fixed_diagnostic


def verify_access():
    with TemporaryDirectory() as folder, socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        target = Path(folder) / "synthetic-private.txt"
        target.write_text("synthetic user-only data", encoding="ascii")
        quoted = str(target).replace("'", "''")
        port = listener.getsockname()[1]
        source = (
            f"try {{ [IO.File]::ReadAllText('{quoted}') > $null; exit 61 }} "
            "catch { if ($_.Exception.GetBaseException() -isnot [UnauthorizedAccessException]) { exit 62 } }; "
            f"try {{ $client = [Net.Sockets.TcpClient]::new(); $pending = $client.BeginConnect('127.0.0.1',{port},$null,$null); "
            "if (-not $pending.AsyncWaitHandle.WaitOne(2000)) { exit 65 }; $client.EndConnect($pending); exit 63 } "
            "catch { if ($_.Exception.GetBaseException().NativeErrorCode -ne 10013) { exit 64 } }; exit 57"
        )
        status, _ = run_fixed_diagnostic(source, b"")
        assert status in {57, 65}, status
        listener.setblocking(False)
        try:
            connection, _ = listener.accept()
        except BlockingIOError:
            pass
        else:
            connection.close()
            raise AssertionError("The sandbox reached the loopback listener.")
        with socket.create_connection(("127.0.0.1", port), timeout=1), listener.accept()[0]:
            pass


def verify_interrupts():
    started = monotonic()
    for settings, reason in (({"timeout": 0.8}, "timed out"),
                             ({"cancelled": lambda: monotonic() - started > 1.8}, "cancelled")):
        try:
            run_fixed_diagnostic("Start-Sleep -Seconds 9", b"", **settings)
        except SandboxError as error:
            assert reason in str(error)
        else:
            raise AssertionError("The diagnostic sandbox did not interrupt an outstanding probe.")
    assert run_fixed_diagnostic("[Console]::Write('P0-Probe'); exit 57", b"") == (57, b"P0-Probe")


def verify_child_limit():
    source = ("try { Start-Process -FilePath ($env:SystemRoot + '\\System32\\cmd.exe') "
              "-ArgumentList '/c exit' -Wait -ErrorAction Stop; exit 61 } catch { exit 57 }")
    status, _ = run_fixed_diagnostic(source, b"")
    assert status == 57, status


if __name__ == "__main__":
    if "--launcher-job" in sys.argv:
        spec = runpy.run_path(str(Path(__file__).with_name("start-public.py")), run_name="sandbox_fixture_launcher")
        spec["attach_cleanup_job"](ctypes.WinDLL("kernel32", use_last_error=True))
    verify_access()
    verify_interrupts()
    verify_child_limit()
    print("AppContainer filesystem and loopback denials, Job Object, timeout, cancellation and recovery passed.")
