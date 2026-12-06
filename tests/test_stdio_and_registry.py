"""Verification tests for --stdio MCP handshake and MCP Registry/CI manifests."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import tomllib
import unittest

from gemini_computer_use import VERSION


REPO_ROOT = Path(__file__).resolve().parents[1]


class StdioAndRegistryTests(unittest.TestCase):
    def test_stdio_initialize_tools_list_and_get_status_handshake(self):
        with TemporaryDirectory() as tmp:
            env = {
                **os.environ,
                "PYTHONPATH": str(REPO_ROOT / "src"),
                "GEMINI_MCP_DISABLE_UPDATE_CHECK": "1",
                "GEMINI_MCP_NO_HUB_BRIDGE": "1",
                "PYTHONUTF8": "1",
            }
            proc = subprocess.Popen(
                [sys.executable, "-m", "gemini_computer_use", "--stdio"],
                cwd=tmp,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
            try:
                assert proc.stdin is not None and proc.stdout is not None

                def send_msg(obj: dict) -> None:
                    line = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
                    proc.stdin.write(line)
                    proc.stdin.flush()

                def read_msg() -> dict:
                    raw = proc.stdout.readline()
                    if not raw:
                        err_text = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
                        self.fail(f"Empty stdout from --stdio server; stderr={err_text}")
                    return json.loads(raw.decode("utf-8"))

                # 1. initialize
                send_msg({
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "stdio-test-client", "version": "1.0"},
                    },
                })
                init_resp = read_msg()
                self.assertEqual(init_resp["id"], 1)
                self.assertIn("result", init_resp)
                self.assertEqual(init_resp["result"]["serverInfo"]["name"], "Gemini-computeruse")
                self.assertEqual(init_resp["result"]["serverInfo"]["version"], VERSION)

                # 2. initialized notification
                send_msg({"jsonrpc": "2.0", "method": "notifications/initialized"})

                # 3. tools/list
                send_msg({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
                tools_resp = read_msg()
                self.assertEqual(tools_resp["id"], 2)
                tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
                self.assertTrue({"get_status", "observe_window", "click", "end_desktop_session"} <= tool_names)

                # 4. get_status over stdio (verifies no transport-header crash & update fields present)
                send_msg({
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "get_status", "arguments": {}},
                })
                status_resp = read_msg()
                self.assertEqual(status_resp["id"], 3)
                self.assertFalse(status_resp["result"].get("isError", False))
                payload = json.loads(status_resp["result"]["content"][0]["text"])
                self.assertEqual(payload["version"], VERSION)
                self.assertIn("latest_version", payload)
                self.assertIn("update_available", payload)
                self.assertIn("release_url", payload)
            finally:
                if proc.stdin:
                    proc.stdin.close()
                proc.wait(timeout=8)
                if proc.stderr:
                    proc.stderr.close()

    def test_registry_manifests_and_github_workflow_validity(self):
        pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        version = pyproject["project"]["version"]
        self.assertEqual(pyproject["project"]["name"], "gemini-computer-use-mcp")
        self.assertEqual(
            pyproject["project"]["scripts"]["gemini-computer-use-mcp"],
            "gemini_computer_use.__main__:main",
        )

        # server.json
        server_json = json.loads((REPO_ROOT / "server.json").read_text(encoding="utf-8"))
        self.assertIn("modelcontextprotocol.io/schemas/", server_json["$schema"])
        self.assertEqual(server_json["name"], "io.github.Sakura-0311/gemini-computer-use-mcp")
        self.assertEqual(server_json["version"], version)
        pkg = server_json["packages"][0]
        self.assertEqual(pkg["registryType"], "pypi")
        self.assertEqual(pkg["identifier"], "gemini-computer-use-mcp")
        self.assertEqual(pkg["version"], version)
        self.assertEqual(pkg["runtimeHint"], "uvx")
        self.assertEqual(pkg["transport"]["type"], "stdio")
        self.assertEqual(server_json["remotes"][0]["type"], "streamable-http")

        # README ownership marker for Official MCP Registry PyPI verification
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn(f"<!-- mcp-name: {server_json['name']} -->", readme)

        # glama.json
        glama = json.loads((REPO_ROOT / "glama.json").read_text(encoding="utf-8"))
        self.assertEqual(glama["maintainers"], ["Sakura-0311"])

        # llms.txt
        llms = (REPO_ROOT / "llms.txt").read_text(encoding="utf-8")
        self.assertIn("uvx gemini-computer-use-mcp --stdio", llms)
        self.assertIn("GeminiComputerUseMCP", llms)

        # smithery.yaml & .github/workflows/release.yml YAML validation
        import yaml

        smithery = yaml.safe_load((REPO_ROOT / "smithery.yaml").read_text(encoding="utf-8"))
        self.assertEqual(smithery["startCommand"]["type"], "stdio")
        self.assertIn("uvx", smithery["startCommand"]["commandFunction"])

        workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8"))
        # Note: PyYAML parses unquoted `on:` as boolean True
        on_cfg = workflow.get("on") or workflow.get(True)
        self.assertEqual(on_cfg["push"]["tags"], ["v*"])
        jobs = workflow["jobs"]
        self.assertTrue({
            "build-windows-and-wheel",
            "publish-github-release",
            "publish-pypi",
            "publish-mcp-registry",
        } <= set(jobs.keys()))
        pypi_job = jobs["publish-pypi"]
        self.assertEqual(pypi_job["environment"], "pypi")
        self.assertEqual(pypi_job["permissions"]["id-token"], "write")
        publish_step = next(s for s in pypi_job["steps"] if "pypa/gh-action-pypi-publish" in s.get("uses", ""))
        self.assertNotIn("password", publish_step.get("with", {}))
        registry_job = jobs["publish-mcp-registry"]
        self.assertEqual(registry_job["needs"], ["publish-github-release", "publish-pypi"])
        self.assertEqual(registry_job["permissions"]["id-token"], "write")

        update_cs = (REPO_ROOT / "desktop" / "UpdateManager.cs").read_text(encoding="utf-8")
        self.assertIn("Get-InstallExeProcs", update_cs)
        self.assertIn("Copy-WithRetry", update_cs)


if __name__ == "__main__":
    unittest.main()
