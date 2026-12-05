"""Exercise V2 over real loopback HTTP without sending desktop input."""

from http.client import HTTPConnection
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryFile
import time

from gemini_computer_use.state import LocalState


def call(method, path="/mcp", headers=None, body=None):
    connection = HTTPConnection("127.0.0.1", 8001, timeout=5)
    try:
        payload = json.dumps(body).encode() if body is not None else None
        connection.request(method, path, payload, headers or {})
        reply = connection.getresponse()
        return reply.status, {key.lower(): value for key, value in reply.getheaders()}, reply.read()
    finally:
        connection.close()


def message(method, params=None, request_id=1):
    data = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if request_id is not None:
        data["id"] = request_id
    return data


def rpc(method, headers, params=None):
    status, response_headers, data = call("POST", headers=headers, body=message(method, params))
    assert status == 200, (method, status)
    events = [line[6:] for line in data.splitlines() if line.startswith(b"data: ")]
    result = json.loads(events[0] if events else data)
    assert "result" in result, (method, result.get("error", {}).get("code"))
    return response_headers, result["result"]


def tool(name, headers, arguments=None):
    return rpc("tools/call", headers, {"name": name, "arguments": arguments or {}})[1]


def verify(state):
    assert call("GET", "/")[0] == 404
    for method in ("GET", "POST", "DELETE"):
        assert call(method)[0] == 401
    assert call("GET", headers={"Authorization": "Bearer invalid"})[0] == 401
    headers = {
        "Authorization": "Bearer " + state.token(),
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    params = {"protocolVersion": "2025-11-25", "clientInfo": {"name": "v2-smoke", "version": "1"}, "capabilities": {}}
    initialize = message("initialize", params)
    assert call("POST", headers={**headers, "Origin": "https://untrusted.example"}, body=initialize)[0] == 403
    assert call("POST", headers={**headers, "Host": "wrong.example"}, body=initialize)[0] == 421
    modern = {**headers, "Mcp-Protocol-Version": "2026-07-28", "Mcp-Method": "server/discover"}
    envelope = {"_meta": {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientCapabilities": {},
    }}
    _, discovery = rpc("server/discover", modern, envelope)
    assert "2026-07-28" in discovery["supportedVersions"]
    modern_info = discovery["_meta"]["io.modelcontextprotocol/serverInfo"]
    assert modern_info["name"] == modern_info["title"] == "Gemini-computeruse"
    modern_call = {**modern, "Mcp-Method": "tools/call", "Mcp-Name": "get_status"}
    _, current = rpc("tools/call", modern_call, {**envelope, "name": "get_status", "arguments": {}})
    assert current["structuredContent"]["mode"] == "local"
    response_headers, initialized = rpc("initialize", headers, params)
    legacy_info = initialized["serverInfo"]
    assert legacy_info["name"] == legacy_info["title"] == "Gemini-computeruse"
    headers["Mcp-Session-Id"] = response_headers["mcp-session-id"]
    headers["MCP-Protocol-Version"] = initialized["protocolVersion"]
    initialized_notice = message("notifications/initialized", request_id=None)
    assert call("POST", headers=headers, body=initialized_notice)[0] == 202
    names = {item["name"] for item in rpc("tools/list", headers)[1]["tools"]}
    assert {
        "get_status", "observe_screen", "browser_isolated_start", "emergency_stop",
        "inspect_background_window", "background_invoke", "background_toggle", "background_expand_collapse",
        "background_set_value", "background_scroll",
    } <= names
    status = tool("get_status", headers)["structuredContent"]
    assert status["mode"] == "local" and status["stopped"] is False
    assert status["background_window_control"] is True
    print(f"Discover 2026-07-28, initialize {initialized['protocolVersion']}, {len(names)} tools, native status verified")
    assert tool("observe_screen", headers, {"lease": "invalid-window-lease"})["isError"]
    assert tool("inspect_background_window", headers, {"lease": "invalid-window-lease"})["isError"]
    assert tool("run_powershell", headers, {"operation": "version"})["isError"]
    assert tool("emergency_stop", headers)["structuredContent"]["stopped"] is True
    assert tool("launch_app", headers)["isError"]
    assert tool("get_status", headers)["structuredContent"]["stopped"] is True
    events = tool("get_audit_log", headers)["structuredContent"]["events"]
    assert any(item["tool"] == "emergency_stop" for item in events)
    assert "invalid-window-lease" not in json.dumps(events)
    assert call("DELETE", headers=headers)[0] in {200, 204}
    assert call("POST", headers=headers, body=message("tools/list"))[0] == 404
    print("Host, Origin, Bearer, scope, PowerShell gate, stop, audit and session deletion verified")


def main():
    state = LocalState(Path(__file__).resolve().parent / ".state")
    try:
        call("GET", "/")
    except OSError:
        pass
    else:
        sys.exit("8001 already has a listener.")
    if state.config.get("enable_powershell_diagnostics") is True:
        sys.exit("Smoke test requires default PowerShell settings to avoid a local prompt.")
    with TemporaryFile() as service_log:
        process = subprocess.Popen(
            [sys.executable, "-m", "gemini_computer_use", "serve"],
            stdout=service_log, stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        )
        try:
            for _ in range(100):
                if process.poll() is not None:
                    raise RuntimeError("V2 exited before it became ready")
                try:
                    if call("GET", "/")[0] == 404:
                        break
                except OSError:
                    time.sleep(0.15)
            else:
                raise RuntimeError("V2 loopback readiness timed out")
            verify(state)
        except Exception:
            service_log.seek(0)
            print(service_log.read().decode("utf-8", errors="replace"))
            raise
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=8)


if __name__ == "__main__":
    main()
