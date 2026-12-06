# Gemini Computer Use MCP (v1.7.5) — English Quick Start

> Default UI language for this archive: **English (`en-US`)** via `package-locale.json`. You can switch between all 9 languages anytime using the top-right dropdown in `Gemini MCP.exe`; preferences persist under `%LOCALAPPDATA%\GeminiComputerUseMCP\`.

## 1. Quick Start (Desktop Console & Remote HTTPS)

1. Extract this archive into a permanent folder.
2. Run `install.ps1` in PowerShell to prepare `.venv` dependencies (or run `uv sync`).
3. Launch **`Gemini MCP.exe`**, choose **Safe Daily** (default) or **Full Access**, and click **Start MCP**.
4. Click **Copy URL** to copy your HTTPS MCP endpoint into your Gemini custom MCP connector.

### Local `--stdio` Mode (Claude Desktop / Cursor / Codex)

```json
{
  "mcpServers": {
    "gemini-computer-use": {
      "command": "gemini-computer-use-mcp",
      "args": ["--stdio"]
    }
  }
}
```

## 2. Tunnel & OAuth 2.1 Configuration

- Tunnel config stays in `.state/`, while **OAuth 2.1 dynamically registered clients (`oauth-clients.json`), UI locale preferences, and updater state are persisted under `%LOCALAPPDATA%\GeminiComputerUseMCP\`**.
- In-place hot updates verify `SHA256SUMS.txt` and never overwrite user settings or OAuth credentials, so existing MCP clients keep working without re-pairing.

## 3. Security Guardrails

- Press `Esc` at any time for an immediate hardware-level emergency stop.
- Window binding, password-field blocking, delete confirmation prompts, and `data_roots` boundaries remain active across updates.
- **Full Access** requires a non-elevated session with Windows Console Host as the default terminal.

## 4. Troubleshooting

- **Port busy / failed start**: Ensure no older `Gemini MCP.exe` or background Python server is holding the loopback port.
- **OAuth errors**: Confirm `%LOCALAPPDATA%\GeminiComputerUseMCP\oauth-clients.json` is readable and the public tunnel domain matches your MCP URL.
- **Updater logs**: Check `%LOCALAPPDATA%\GeminiComputerUseMCP\update.log`.
