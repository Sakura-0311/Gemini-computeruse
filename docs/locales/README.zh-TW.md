# Gemini Computer Use MCP (v1.7.5) — 繁體中文使用指南

> 本壓縮檔預設介面語言為 **繁體中文 (`zh-TW`)**（由同目錄 `package-locale.json` 指定）。您亦可隨時在 `Gemini MCP.exe` 頂部語言下拉選單切換至其他語言，偏好會儲存在 `%LOCALAPPDATA%\GeminiComputerUseMCP\`。

## 1. 快速啟動（桌面控制台 + 遠端 HTTPS 模式）

1. 將壓縮檔解壓縮至固定目錄。
2. 以 PowerShell 執行 `install.ps1` 初始化 `.venv` 環境（或執行 `uv sync`）。
3. 啟動 **`Gemini MCP.exe`**，選擇 **安全日常**（預設）或 **完全存取** 模式，點擊 **啟動 MCP**。
4. 點擊 **複製位址** 取得 HTTPS MCP 網址並貼上至 Gemini MCP 設定。

### 本機 `--stdio` 模式（適用於 Claude Desktop / Cursor / Codex）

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

## 2. 公網通道與 OAuth 2.1 設定

- 通道與加密網址設定存放於 `.state/`；**OAuth 2.1 動態用戶端記錄（`oauth-clients.json`）、語言偏好與更新狀態持久化儲存於 `%LOCALAPPDATA%\GeminiComputerUseMCP\`**。
- 熱更新流程會驗證 `SHA256SUMS.txt` 並自動保留既有設定與 OAuth 憑證，升級後無需重建 MCP 連線。

## 3. 安全機制

- 按下 `Esc` 可觸發系統級緊急停止；密碼框保護、刪除確認與視窗 Lease 綁定始終啟用。
- **完全存取模式** 需在非系統管理員權限與 Windows Console Host 下執行，檔案存取仍受 `data_roots` 限制。

## 4. 常見疑難排解

- **連接埠被佔用**：確認是否已有其他 `Gemini MCP.exe` 或背景啟動器在執行，先停止後再啟動。
- **更新與日誌**：請檢查 `%LOCALAPPDATA%\GeminiComputerUseMCP\update.log`。
