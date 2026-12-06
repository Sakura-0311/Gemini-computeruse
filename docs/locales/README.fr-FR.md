# Gemini Computer Use MCP (v1.7.5) — Guide de démarrage rapide

> Langue par défaut de cette archive : **Français (`fr-FR`)** via `package-locale.json`. Vous pouvez changer de langue à tout moment depuis le menu déroulant en haut à droite de `Gemini MCP.exe` ; la préférence est conservée dans `%LOCALAPPDATA%\GeminiComputerUseMCP\`.

## 1. Démarrage rapide (Console Windows & HTTPS distant)

1. Extrayez l'archive dans un dossier permanent.
2. Exécutez `install.ps1` dans PowerShell pour initialiser `.venv` (ou lancez `uv sync`).
3. Lancez **`Gemini MCP.exe`**, choisissez **Quotidien sûr** (défaut) ou **Accès complet**, puis cliquez sur **Démarrer MCP**.
4. Cliquez sur **Copier** pour récupérer l'URL HTTPS MCP et l'ajouter à votre connecteur Gemini.

### Mode local `--stdio` (Claude Desktop / Cursor / Codex)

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

## 2. Tunnel public & OAuth 2.1

- La configuration du tunnel reste dans `.state/`, tandis que **les clients OAuth 2.1 (`oauth-clients.json`), la langue d'interface et l'état de mise à jour sont persistés dans `%LOCALAPPDATA%\GeminiComputerUseMCP\`**.
- La mise à jour à chaud vérifie `SHA256SUMS.txt` et préserve intégralement vos paramètres et identifiants OAuth sans aucune reconfiguration.

## 3. Garde-fous de sécurité

- Appuyez sur `Esc` à tout moment pour déclencher l'arrêt d'urgence matériel.
- La liaison de fenêtre, le blocage des champs mot de passe, la confirmation de suppression et les limites `data_roots` restent actifs.

## 4. Dépannage

- **Port occupé** : Vérifiez qu'aucune autre instance de `Gemini MCP.exe` ne tourne déjà en arrière-plan.
- **Journaux de mise à jour** : Consultez `%LOCALAPPDATA%\GeminiComputerUseMCP\update.log`.
