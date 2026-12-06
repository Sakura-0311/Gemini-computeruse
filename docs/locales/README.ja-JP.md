# Gemini Computer Use MCP (v1.7.5) — 日本語クイックスタート

> このパッケージの初期表示言語は **日本語 (`ja-JP`)** です（`package-locale.json` で指定）。`Gemini MCP.exe` 右上の言語メニューからいつでも 9 言語を切り替え可能で、設定は `%LOCALAPPDATA%\GeminiComputerUseMCP\` に保存されます。

## 1. クイックスタート（デスクトップコンソール / リモート HTTPS）

1. 本アーカイブを任意の固定フォルダへ展開します。
2. PowerShell で `install.ps1`（または `uv sync`）を実行し、`.venv` 環境を準備します。
3. **`Gemini MCP.exe`** を起動し、**セーフ日常**（既定）または **フルアクセス** を選んで **MCP を開始** をクリックします。
4. **URL をコピー** から HTTPS MCP エンドポイントを取得し、Gemini MCP コネクタに設定します。

### ローカル `--stdio` モード（Claude Desktop / Cursor / Codex 対応）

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

## 2. トンネル & OAuth 2.1 設定

- トンネル設定は `.state/` に、**OAuth 2.1 クライアント登録情報（`oauth-clients.json`）、言語設定、更新状態は `%LOCALAPPDATA%\GeminiComputerUseMCP\` に永続保存**されます。
- 安全アップデートは `SHA256SUMS.txt` を検証し、既存設定と OAuth 資格情報を保持したまま更新するため再接続は不要です。

## 3. セキュリティ保護

- `Esc` キーでいつでも緊急停止できます。パスワード入力保護、削除確認、ウィンドウリース境界および `data_roots` 制限が常時有効です。

## 4. トラブルシューティング

- **ポート使用中エラー**：既存の `Gemini MCP.exe` や Python プロセスを停止してから再起動してください。
- **更新ログの確認**：`%LOCALAPPDATA%\GeminiComputerUseMCP\update.log` を確認してください。
