# Gemini Computer Use MCP (v1.7.5) — Guida rapida

> Lingua predefinita di questo pacchetto: **Italiano (`it-IT`)** impostata in `package-locale.json`. Puoi cambiare lingua in qualsiasi momento dal menu in alto a destra in `Gemini MCP.exe`; la scelta viene salvata in `%LOCALAPPDATA%\GeminiComputerUseMCP\`.

## 1. Avvio rapido (Console Desktop & HTTPS remoto)

1. Estrai l'archivio in una cartella permanente.
2. Esegui `install.ps1` in PowerShell per preparare `.venv` (oppure `uv sync`).
3. Avvia **`Gemini MCP.exe`**, seleziona **Uso sicuro** (predefinito) o **Accesso completo** e clicca su **Avvia MCP**.
4. Clicca su **Copia URL** e incolla l'endpoint HTTPS nella configurazione MCP di Gemini.

### Modalità locale `--stdio` (Claude Desktop / Cursor / Codex)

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

## 2. Tunnel e OAuth 2.1

- I dati del tunnel restano in `.state/`, mentre **i client OAuth 2.1 (`oauth-clients.json`), la lingua UI e lo stato degli aggiornamenti persistono in `%LOCALAPPDATA%\GeminiComputerUseMCP\`**.
- Gli aggiornamenti verificano `SHA256SUMS.txt` preservando configurazioni e credenziali OAuth esistenti.

## 3. Protezioni di sicurezza

- Premi `Esc` in qualsiasi momento per l'arresto d'emergenza immediato.
- Restano sempre attivi protezione campi password, conferma eliminazioni, lease delle finestre e limiti `data_roots`.

## 4. Risoluzione dei problemi

- **Porta occupata**: assicurati che non vi siano altre istanze di `Gemini MCP.exe` attive in background.
- **Log aggiornamenti**: controlla `%LOCALAPPDATA%\GeminiComputerUseMCP\update.log`.
