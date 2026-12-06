# Gemini Computer Use MCP (v1.7.5) — 简体中文使用指南

> 本压缩包默认界面语言为 **简体中文 (`zh-CN`)**（由同目录 `package-locale.json` 指定）。你也可随时在 `Gemini MCP.exe` 顶部语言下拉框中切换其他 8 种语言，设置会持久保存在 `%LOCALAPPDATA%\GeminiComputerUseMCP\`。

## 1. 快速启动（桌面控制台 + 远程 HTTPS 模式）

1. 解压本压缩包到任意固定目录（勿放在桌面临时文件夹，避免误删）。
2. 右键使用 PowerShell 运行 `install.ps1` 完成 `.venv` 依赖初始化（或运行 `uv sync`）。
3. 双击启动 **`Gemini MCP.exe`**，在左侧选择运行模式（默认 **安全日常**），点击 **启动 MCP**。
4. 点击 **复制地址** 获取 HTTPS MCP 地址，粘贴到 Gemini 自定义 MCP 连接器配置。

### 本地 `--stdio` 标准入口（适用于 Claude Desktop / Cursor / Codex 等）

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

## 2. 公网隧道与 OAuth 2.1 配置

- 隧道与加密 URL 配置保存在本目录 `.state/`；**OAuth 2.1 动态客户端注册记录（`oauth-clients.json`）、界面语言偏好与更新状态统一持久化在 `%LOCALAPPDATA%\GeminiComputerUseMCP\`**。
- 执行热更新时，安全更新器会自动跳过并保留所有用户配置与 OAuth 凭证，升级后无需删除或重连 MCP 客户端。

## 3. 安全护栏提示

- 按 `Esc` 可触发系统级急停；删除操作、敏感密码框与窗口 Lease 绑定始终受控。
- **完全访问模式**（`--access-mode full`）开放完整 `PowerShell` 与窗口控制，文件操作仍严格受 `data_roots` 白名单限制，排查完成后建议切回 **安全日常**。

## 4. 常见问题排查

- **端口占用 / 无法启动**：确认本机没有另一个 `Gemini MCP.exe` 或 Python 后端实例占用了配置端口。
- **OAuth 授权失败或连接断开**：查看 `%LOCALAPPDATA%\GeminiComputerUseMCP\oauth-clients.json` 是否存在；确保隧道服务端 `/authorize` 与 `/mcp` 指向同一公网域名。
- **自动更新日志**：排查更新问题可查看 `%LOCALAPPDATA%\GeminiComputerUseMCP\update.log`（支持 `SHA256SUMS.txt` 校验及失败自动回滚）。
