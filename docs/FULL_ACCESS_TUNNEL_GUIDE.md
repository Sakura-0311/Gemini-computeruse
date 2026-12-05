# 完全访问模式与共用公网入口

## 简体中文

安全日常与完全访问现在共用唯一 MCP 地址：本机 `127.0.0.1:8001/mcp`，以及既有 V2 SSH 转发 `VPS 127.0.0.1:18001 → 本机 127.0.0.1:8001`。两个模式互斥；完全访问不再启动 `19451` 服务，也不再使用独立公网路径或隧道脚本。仓库根目录的 `mcp-endpoint.json` 是本机监听、MCP 路径和 V2 转发映射的单一配置源。Caddy 配置不在仓库中；沿用已部署的主 HTTPS 路由与该 V2 转发。

### 切换模式

桌面控制台中先停止当前服务，再切换“安全日常”或“完全访问”，然后点击启动。模式选择保存在本机 `.state`，默认是安全日常。完全访问不会修改 `.state/config.toml` 的安全日常权限设置。

直接从本机可见的 Windows Console Host 启动时，也可用参数或环境变量选择模式；不指定时默认为安全模式：

```powershell
# 安全日常
Remove-Item Env:GEMINI_MCP_ACCESS_MODE -ErrorAction SilentlyContinue
$env:PYTHONPATH = Join-Path (Get-Location).Path 'src'
& .\.venv\Scripts\python.exe -m gemini_computer_use serve

# 完全访问
$env:GEMINI_MCP_ACCESS_MODE = 'full'
$env:PYTHONPATH = Join-Path (Get-Location).Path 'src'
& .\.venv\Scripts\python.exe -m gemini_computer_use serve

# 等价的显式参数
& .\.venv\Scripts\python.exe -m gemini_computer_use serve --access-mode full
```

完全访问必须以普通用户身份在可见 Windows Console Host 中启动。启动时仍要求本机确认；每次启动生成新的 Bearer 凭据，并只通过本机授权弹窗显示。完全访问保留全局 `Esc` 急停键。控制台中“结束完全访问”会优雅停止服务与本次隧道监管器；停止后才能切换模式。

### 使用完全访问的公网入口

先在桌面控制台切换到完全访问并启动。确认弹窗后，服务绑定同一个 `127.0.0.1:8001`，控制台会启动 `start-public.py --tunnel-only --access-mode full`，复用同一套 `.state/ssh-v2/` 主机、端口、SSH 密钥、主机密钥固定及 HTTPS URL 配置。它只管理本次启动的 V2 SSH 子进程，不启动第二个 MCP 服务或第二个远程端口。

当公网主入口返回 `401` 且带 `WWW-Authenticate: Bearer`，控制台才显示隧道已连接并允许显示/复制完整 HTTPS MCP 地址。探测不发送 Bearer。连接云端 Gemini 时，地址使用本机配置的主 HTTPS URL；再从本次完全访问授权弹窗复制一次性 Bearer 凭据，填入连接器鉴权项。不要把凭据放进 URL、文档或聊天消息。

服务未启动时，共用公网入口不会得到 MCP 响应；服务和隧道都运行但请求未带 Bearer 时，应收到 `401` 与 Bearer challenge。停止完全访问后，本次 SSH 转发监管器会退出，公网连接恢复为不可达状态。不会影响另一模式或启动任何服务的系统开机项。

### 手动核验命令

服务和隧道启动后，在 PowerShell 中确认唯一 MCP 监听端口，并确认旧端口没有监听：

```powershell
$mcp = @(Get-NetTCPConnection -State Listen -LocalAddress 127.0.0.1 -ErrorAction SilentlyContinue | Where-Object LocalPort -eq 8001)
$old = @(Get-NetTCPConnection -State Listen -LocalAddress 127.0.0.1 -ErrorAction SilentlyContinue | Where-Object LocalPort -eq 19451)
$mcp | Format-Table LocalAddress, LocalPort, OwningProcess
if ($mcp.Count -ne 1 -or $old.Count -ne 0) { throw 'MCP listener check failed: expected one 8001 listener and no 19451 listener.' }
```

在服务与隧道都启动后，不带凭据探测主 HTTPS 地址。预期是 `401` 和 `WWW-Authenticate: Bearer`，而不是 `502`：

```powershell
$url = & .\.venv\Scripts\python.exe .\start-public.py --show-url
$result = & curl.exe --silent --show-error --output NUL --dump-header - --write-out "`nHTTP=%{http_code}`n" $url
$result
if (($result -join "`n") -notmatch 'HTTP=401' -or ($result -join "`n") -notmatch '(?i)WWW-Authenticate:\s*Bearer') { throw 'Shared HTTPS MCP entry did not return the expected Bearer challenge.' }
```

若公共探测结果是 `502`，先检查桌面控制台上的本机 `8001` 状态和 V2 `18001` 隧道状态。不要为完全访问新增端口、路由或长期凭据。

## English

Safe Daily and Full Access now share one MCP endpoint: local `127.0.0.1:8001/mcp` and the existing V2 reverse forward `VPS 127.0.0.1:18001 → local 127.0.0.1:8001`. The modes are mutually exclusive. Full Access no longer starts a service on `19451` and has no separate public path or tunnel script. The repository-root `mcp-endpoint.json` is the single source for the local listener, MCP path, and V2 forward. The Caddy configuration is outside this repository; the existing primary HTTPS route and V2 forward are reused.

### Switch modes

Stop the current service in the desktop console, select Safe Daily or Full Access, and start it again. The selection is stored in local `.state`; Safe Daily is the default. Full Access does not modify the Safe Daily permissions in `.state/config.toml`.

For a direct launch from a visible Windows Console Host, choose a mode with the CLI argument or environment variable. An omitted mode defaults to safe:

```powershell
# Safe Daily
Remove-Item Env:GEMINI_MCP_ACCESS_MODE -ErrorAction SilentlyContinue
$env:PYTHONPATH = Join-Path (Get-Location).Path 'src'
& .\.venv\Scripts\python.exe -m gemini_computer_use serve

# Full Access
$env:GEMINI_MCP_ACCESS_MODE = 'full'
$env:PYTHONPATH = Join-Path (Get-Location).Path 'src'
& .\.venv\Scripts\python.exe -m gemini_computer_use serve

# Equivalent explicit argument
& .\.venv\Scripts\python.exe -m gemini_computer_use serve --access-mode full
```

Full Access requires an unelevated user in a visible Windows Console Host. Local confirmation remains required. Each start creates a fresh Bearer credential and shows it only in the local authorization dialog. The global `Esc` emergency-stop hotkey remains enabled. The desktop console's End Full Access action gracefully stops the service and its tunnel supervisor; stop the service before switching modes.

### Use the shared public entry

Select Full Access in the desktop console and start it. After local confirmation, the service binds the same `127.0.0.1:8001` endpoint. The console launches `start-public.py --tunnel-only --access-mode full`, reusing the existing `.state/ssh-v2/` host, port, SSH identity, host-key pin, and HTTPS URL settings. It manages only the V2 SSH child it starts; no second MCP service or remote port is created.

The console reports the tunnel connected and enables address reveal/copy only when the primary public HTTPS entry returns `401` with `WWW-Authenticate: Bearer`. The probe never sends a Bearer credential. In the cloud Gemini connector, use the primary HTTPS MCP URL configured locally, then enter the one-time Bearer value from this Full Access authorization dialog. Never put the credential in the URL, documentation, or chat.

When the service is stopped, the shared public entry cannot reach an MCP listener. While Full Access and the tunnel are running, an unauthenticated request should return `401` with a Bearer challenge. Stopping Full Access exits its tunnel supervisor and makes the public endpoint unreachable again. The other mode and system startup settings are not started or changed.

### Manual verification

After starting the service and tunnel, check that the only MCP listener is `8001` and that the removed `19451` port is not listening:

```powershell
$mcp = @(Get-NetTCPConnection -State Listen -LocalAddress 127.0.0.1 -ErrorAction SilentlyContinue | Where-Object LocalPort -eq 8001)
$old = @(Get-NetTCPConnection -State Listen -LocalAddress 127.0.0.1 -ErrorAction SilentlyContinue | Where-Object LocalPort -eq 19451)
$mcp | Format-Table LocalAddress, LocalPort, OwningProcess
if ($mcp.Count -ne 1 -or $old.Count -ne 0) { throw 'MCP listener check failed: expected one 8001 listener and no 19451 listener.' }
```

With the service and tunnel running, make an unauthenticated request to the primary HTTPS URL. Expect `401` and `WWW-Authenticate: Bearer`, not `502`:

```powershell
$url = & .\.venv\Scripts\python.exe .\start-public.py --show-url
$result = & curl.exe --silent --show-error --output NUL --dump-header - --write-out "`nHTTP=%{http_code}`n" $url
$result
if (($result -join "`n") -notmatch 'HTTP=401' -or ($result -join "`n") -notmatch '(?i)WWW-Authenticate:\s*Bearer') { throw 'Shared HTTPS MCP entry did not return the expected Bearer challenge.' }
```

If the public probe returns `502`, check the local `8001` status and V2 `18001` tunnel status in the desktop console. Do not add a separate Full Access port, route, or persistent credential.
