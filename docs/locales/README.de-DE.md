# Gemini Computer Use MCP (v1.7.5) — Schnellstartanleitung

> Standardsprache dieses Pakets: **Deutsch (`de-DE`)** über `package-locale.json`. Sie können die Sprache jederzeit oben rechts in `Gemini MCP.exe` wechseln; Ihre Auswahl wird unter `%LOCALAPPDATA%\GeminiComputerUseMCP\` gespeichert.

## 1. Schnellstart (Desktop-Konsole & Remote-HTTPS)

1. Entpacken Sie das Archiv in ein dauerhaftes Verzeichnis.
2. Führen Sie `install.ps1` in PowerShell aus (oder `uv sync`), um `.venv` einzurichten.
3. Starten Sie **`Gemini MCP.exe`**, wählen Sie **Sicherer Alltag** (Standard) oder **Vollzugriff** und klicken Sie auf **MCP starten**.
4. Klicken Sie auf **URL kopieren** und fügen Sie den HTTPS-Endpunkt in Gemini ein.

### Lokaler `--stdio`-Modus (Claude Desktop / Cursor / Codex)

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

## 2. Tunnel & OAuth 2.1

- Tunnel-Daten liegen unter `.state/`, während **OAuth-2.1-Clients (`oauth-clients.json`), Sprachpräferenz und Update-Status dauerhaft in `%LOCALAPPDATA%\GeminiComputerUseMCP\` gesichert werden**.
- Sichere Updates prüfen `SHA256SUMS.txt` und überschreiben niemals Benutzerdaten oder OAuth-Zugänge.

## 3. Sicherheitsgrenzen

- Mit `Esc` lösen Sie jederzeit einen systemweiten Not-Aus aus.
- Fenster-Leasing, Passwortfeldschutz, Löschbestätigungen und `data_roots`-Grenzen bleiben durchgängig aktiv.

## 4. Fehlerbehebung

- **Port belegt**: Beenden Sie vorab laufende `Gemini MCP.exe`- oder Python-Prozesse.
- **Update-Protokoll**: Siehe `%LOCALAPPDATA%\GeminiComputerUseMCP\update.log`.
