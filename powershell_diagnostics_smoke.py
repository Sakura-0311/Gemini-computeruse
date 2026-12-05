"""Exercise the two fixed diagnostics and parser rejection using real Windows PowerShell."""

from datetime import datetime, timedelta
import os
from pathlib import Path
import re
import subprocess
from unittest.mock import Mock

from gemini_computer_use.desktop import ActionRejected
from gemini_computer_use.local_tools import PS_COMMANDS, powershell


if __name__ == "__main__":
    desktop = Mock()
    desktop.authorize_mcp_action.return_value = "fixture-task"
    desktop._approval_interrupted.return_value = False
    for operation in ("unexpected", "version"):
        try:
            powershell(desktop, operation, enabled=operation != "version")
        except ActionRejected:
            pass
        else:
            raise AssertionError("An unsupported or disabled diagnostic was accepted.")
    desktop.authorize_mcp_action.assert_not_called()

    version = powershell(desktop, "version", True)
    now = powershell(desktop, "utc_time", True)
    assert re.fullmatch(r"\d+(?:\.\d+){1,3}", version["value"])
    assert datetime.fromisoformat(now["value"]).utcoffset() == timedelta(0)
    assert version["desktop_session"] == now["desktop_session"] == "fixture-task"
    assert desktop.authorize_mcp_action.call_count == 2

    desktop.authorizations.valid_session.return_value.bundled_actions = {"powershell_diagnostics"}
    process = powershell(desktop, "process_status", True, "fixture-task", pid=os.getpid())
    service = powershell(desktop, "service_status", True, "fixture-task", service="EventLog")
    assert process["value"].casefold().startswith("python") and service["value"] in {"Running", "Stopped"}
    assert desktop.authorize_mcp_action.call_count == 2
    for kwargs in ({"pid": 0}, {"pid": os.getpid(), "service": "EventLog"}, {"pid": True}):
        try:
            powershell(desktop, "process_status", True, "fixture-task", **kwargs)
        except ActionRejected:
            pass
        else:
            raise AssertionError("Invalid typed process arguments were accepted.")
    desktop.authorizations.valid_session.return_value.bundled_actions.clear()
    try:
        powershell(desktop, "service_status", True, "fixture-task", service="EventLog")
    except ActionRejected:
        pass
    else:
        raise AssertionError("An unapproved task reached the service diagnostic.")

    root = Path(__file__).resolve().parent
    runner = root / "src" / "gemini_computer_use" / "powershell_diagnostics.ps1"
    executable = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    for statement in (
        "Write-Output 'fixture'",
        PS_COMMANDS["version"] + " | Out-String",
        PS_COMMANDS["version"] + "\nWrite-Output 'fixture'",
        PS_COMMANDS["utc_time"],
        PS_COMMANDS["version"] + "\x00",
        " " * 81,
        "(",
    ):
        result = subprocess.run(
            [str(executable), "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(runner), "-Operation", "version"],
            input=statement.encode("ascii"), capture_output=True, timeout=10,
        )
        assert result.returncode == 3 and not result.stdout
    print("Fixed diagnostics and unknown-AST rejection passed.")
