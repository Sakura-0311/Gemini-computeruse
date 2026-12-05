# V2 共用公网入口配置指南

本文说明如何为 Gemini-computeruse 配置**唯一的 HTTPS MCP 入口**。示例只使用 `example.com`、`<VPS_HOST>`、`<SSH_USER>` 等占位符；请在自己的机器上替换，切勿把真实域名、服务器地址、账号、密钥或 `.state` 内容提交到仓库。

## 入口结构

```text
Gemini
  └─ https://example.com/mcp
       └─ Caddy (HTTPS, VPS)
            └─ 127.0.0.1:18001 (VPS 回环地址)
                 └─ SSH 反向转发
                      └─ 127.0.0.1:8001/mcp (本机唯一 MCP 监听)
```

安全日常和完全访问共用 `127.0.0.1:8001/mcp`、VPS `127.0.0.1:18001` 和同一 HTTPS URL。完全访问不是第二个端口或独立公网地址：它在本机确认后生成新的 Bearer 凭据，并按需启动共用 SSH 隧道。关闭完全访问会结束该实例和它启动的隧道监管器；切回安全日常后，同一个公网 URL 仍指向安全日常服务。

如果安全日常已经可以通过现有 HTTPS 地址连接，DNS、Caddy 路由、VPS SSH 账户和服务器防火墙已配置好。**启用完全访问只需在桌面控制台切换模式并启动；无需新增 DNS 记录、SSH 端口或公网地址。** OAuth 客户端还需要 Caddy 把元数据、授权、令牌和注册路径也送到同一上游；如果现有规则只匹配 `/mcp`，按下文一次性扩展路径匹配。

## 首次部署时的 VPS 设置

以下服务器步骤只适用于从零部署。修改 VPS 前应由服务器管理员先备份配置；如果现有安全日常入口正常，请跳过本节，不要重复添加路由或改动现网 SSH 限制。

### 1. DNS 与 HTTPS

为 `<PUBLIC_DOMAIN>` 添加指向 `<VPS_PUBLIC_IP>` 的 DNS `A` 记录。只有 VPS 确实配置了 IPv6 时才添加 `AAAA` 记录。公网防火墙需允许 Caddy 所需的 HTTPS 端口；首次自动签发证书时还需按所选 ACME 验证方式开放相应端口。

MCP OAuth 除 `/mcp` 外，还需要访问资源/授权服务器元数据、`/authorize`、`/token` 和 `/register`。若使用专用域名，下面将该域名所有路径都交给 MCP 服务；若域名已有其它网站，请用后面的路径匹配示例，只代理 MCP 与 OAuth 路径。已有站点块应合并规则，不要重复创建或覆盖其它路由。

**专用域名或专用站点：**

```caddyfile
example.com {
    reverse_proxy 127.0.0.1:18001 {
        flush_interval -1
    }
}
```

**与其他网站共用域名、且公网 MCP URL 带路径前缀：**

```caddyfile
example.com {
    @gemini_mcp_oauth path /your-prefix/* /.well-known/oauth-protected-resource* /.well-known/oauth-authorization-server*
    handle @gemini_mcp_oauth {
        reverse_proxy 127.0.0.1:18001 {
            flush_interval -1
        }
    }
    # 其它网站路由继续保留在此站点块中。
}
```

把 `/your-prefix` 换成本机公网 MCP URL 中 `/mcp` 前面的路径；例如公网 URL `https://example.com/team/mcp` 对应前缀 `/team`。不要剥除或重写路径。没有路径前缀时，共用域名可将 matcher 改为 `path /mcp /authorize /token /register /.well-known/oauth-protected-resource* /.well-known/oauth-authorization-server*`。以上代理最终都只指向 VPS 回环地址 `127.0.0.1:18001`。`flush_interval -1` 让 Caddy 使用低延迟转发并立即刷新响应数据，适用于长连接/流式响应。Caddy 的 `flush_interval` 说明见[官方 reverse_proxy 文档](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)。

首次部署时，先备份实际 Caddyfile，再校验并重载。下面按常见 Linux 路径举例；如果安装路径或服务管理方式不同，替换路径/重载命令。校验失败时不要 reload；reload 失败时恢复备份并重新校验：

```sh
backup="/etc/caddy/Caddyfile.bak.$(date -u +%Y%m%dT%H%M%SZ)"
sudo cp /etc/caddy/Caddyfile "$backup"
sudo caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
sudo caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile
```

### 2. 限制专用 SSH 账户

使用专用的 `<SSH_USER>`，不要使用 root 账户。SSH 公钥认证应仅允许远程转发，并将可监听地址/端口限制在 VPS 回环 `127.0.0.1:18001`。服务器管理员可在该专用账户的 `Match User` 规则中核对以下限制；将占位账户名换成实际值，并合并到正确位置：

```text
Match User <SSH_USER>
    AllowTcpForwarding remote
    PermitListen 127.0.0.1:18001
    GatewayPorts no
    AllowAgentForwarding no
    X11Forwarding no
    PermitTTY no
```

不要覆盖现有其它用户或 `Match` 块的规则。修改前备份 SSH 服务配置；执行 `sshd -t` 确认语法通过后再 reload。按常见 Linux 路径举例：

```sh
backup="/etc/ssh/sshd_config.bak.$(date -u +%Y%m%dT%H%M%SZ)"
sudo cp /etc/ssh/sshd_config "$backup"
sudo sshd -t
sudo systemctl reload sshd
```

有些发行版的服务单位名是 `ssh`；按 VPS 实际服务名执行 reload。若 `sshd -t` 失败，不要 reload；若 reload 失败，恢复备份、重新执行 `sshd -t` 后再按系统服务管理方式恢复。`AllowTcpForwarding remote` 仅允许远程转发，`PermitListen` 限制远程监听地址和端口，`GatewayPorts no` 避免将转发监听暴露到公网接口。详见 [OpenSSH sshd_config 文档](https://man.openbsd.org/sshd_config)。

把下面 Windows 步骤生成的**公钥**追加到该专用账户的 `authorized_keys`。私钥只保存在本机 `.state/ssh-v2/id_ed25519`，不要上传到 VPS、GitHub、发布 ZIP、聊天或日志。VPS 防火墙无需对公网开放 `18001`；Caddy 与 SSH 隧道都在 VPS 本机通过回环地址通信。

## Windows 本机首次配置

从项目根目录打开普通 PowerShell。以下命令会在被 `.gitignore` 忽略的 `.state/ssh-v2/` 下生成本机密钥与配置，不会更改仓库源码或 `.state/config.toml`。

### 1. 生成专用密钥

```powershell
$ErrorActionPreference = 'Stop'
$state = Join-Path (Get-Location).Path '.state\ssh-v2'
New-Item -ItemType Directory -Force -Path $state | Out-Null
$keyPath = Join-Path $state 'id_ed25519'
if (Test-Path $keyPath) { throw '密钥已存在；请勿覆盖，先确认当前隧道是否正在使用它。' }
$sshKeygen = Join-Path $env:SystemRoot 'System32\OpenSSH\ssh-keygen.exe'
& $sshKeygen -t ed25519 -N '' -C 'gemini-computeruse-v2' -f $keyPath
if ($LASTEXITCODE -ne 0) { throw 'ssh-keygen 失败。' }
$principal = (& whoami).Trim()
& icacls.exe $keyPath /inheritance:r /grant:r "${principal}:(R)" 'SYSTEM:(R)'
if ($LASTEXITCODE -ne 0) { throw '无法限制私钥文件权限。' }
Get-Content -Raw "$keyPath.pub"
```

将最后显示的 `.pub` 公钥通过可信管理通道添加到 VPS 专用账户。此启动器使用 Windows OpenSSH 的非交互 `BatchMode` 并禁用 SSH agent；此配置下专用私钥需要可由本机进程非交互读取。请保持文件 ACL 仅允许当前 Windows 用户和 `SYSTEM` 读取，并使用设备磁盘加密及账户保护。绝不要分享无 `.pub` 后缀的私钥。

### 2. 固定并验证 VPS 主机密钥，写入网关配置

通过可信的 VPS 管理通道读取服务器的 ED25519 主机**公钥**（通常位于 `/etc/ssh/ssh_host_ed25519_key.pub`）。不要只凭未经验证的 `ssh-keyscan` 结果信任主机密钥。请在上一步使用的同一个 PowerShell 窗口中执行下面命令；它会提示输入 SSH 主机、端口、HTTPS origin、专用账户和这条公钥，生成单条 `known_hosts` pin 与 `gateway.json`：

```powershell
$hostName = Read-Host 'VPS SSH 主机名，例如 <VPS_HOST>'
$portText = Read-Host 'SSH 端口（留空使用 22）'
if ([string]::IsNullOrWhiteSpace($portText)) { $port = 22 } else { $port = [int]$portText }
$originInput = Read-Host 'HTTPS origin，例如 https://example.com（不要带路径）'
$sshAccount = Read-Host '专用 SSH 账户，例如 <SSH_USER>'
$hostPublicKey = Read-Host '粘贴已通过可信通道核对的 ssh-ed25519 公钥行'
if ($hostPublicKey -notmatch '^ssh-ed25519\s+\S+') { throw '需要一条 ssh-ed25519 公钥行。' }
$originUri = [Uri]$originInput
if (-not $originUri.IsAbsoluteUri -or $originUri.Scheme -ne 'https' -or $originUri.UserInfo -or $originUri.AbsolutePath -notin @('', '/') -or $originUri.Query -or $originUri.Fragment) {
    throw 'origin 必须是无路径、查询串或片段的 HTTPS origin，例如 https://example.com。'
}
$origin = $originUri.GetLeftPart([UriPartial]::Authority).TrimEnd('/')
$hostField = if ($port -eq 22) { $hostName } else { "[$hostName]:$port" }
$knownHosts = Join-Path $state 'known_hosts'
[IO.File]::WriteAllText($knownHosts, "$hostField $hostPublicKey`n", [Text.Encoding]::ASCII)
$fingerprintOutput = & $sshKeygen -lf $knownHosts -E sha256
if ($LASTEXITCODE -ne 0) { throw '无法解析 ED25519 主机密钥。' }
$fingerprint = [regex]::Match(($fingerprintOutput -join ' '), 'SHA256:[A-Za-z0-9+/]{43}').Value
if (-not $fingerprint) { throw '无法计算主机密钥 SHA-256 fingerprint。' }
$gateway = [ordered]@{
    host = $hostName
    port = $port
    origin = $origin
    account = $sshAccount
    fingerprint = $fingerprint
}
$gateway | ConvertTo-Json | Set-Content -Encoding UTF8 (Join-Path $state 'gateway.json')
Write-Host "已写入 .state\ssh-v2\gateway.json；ED25519 pin: $fingerprint"
```

`gateway.json` 的结构如下；真实值只存在本机 `.state`，不要把真实配置复制到文档或发布包：

```json
{
  "host": "<VPS_HOST>",
  "port": 22,
  "origin": "https://example.com",
  "account": "<SSH_USER>",
  "fingerprint": "SHA256:<ED25519_FINGERPRINT>"
}
```

`known_hosts` 必须恰有一条 ED25519 主机 pin。默认 SSH 端口使用 `<VPS_HOST> ssh-ed25519 <BASE64_PUBLIC_KEY>`；非 22 端口使用 `[<VPS_HOST>]:<SSH_PORT> ssh-ed25519 <BASE64_PUBLIC_KEY>`。`fingerprint` 必须与该 pin 的 SHA-256 值一致。启动器会拒绝缺少 pin、主机/端口不匹配或 fingerprint 不匹配的配置。

### 3. 保存完整 HTTPS MCP 地址

地址格式是 `https://example.com/mcp`。其中 `gateway.json` 的 `origin` 只写 `https://example.com`，而下面输入的 URL 要带实际 MCP 路径 `/mcp`。URL 文件由 Windows DPAPI 绑定当前 Windows 用户；同一台设备的其他 Windows 用户不能直接解密。请在项目根目录的交互式 PowerShell 中运行：

```powershell
$env:PYTHONPATH = Join-Path (Get-Location).Path 'src'
$url = Read-Host '完整 HTTPS MCP 地址，例如 https://example.com/mcp'
$env:GEMINI_MCP_URL_ONCE = $url
try {
    & .\.venv\Scripts\python.exe -c "import os; from pathlib import Path; from gemini_computer_use.state import dpapi; p=Path('.state/ssh-v2/public-url.dpapi'); p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(dpapi(os.environ['GEMINI_MCP_URL_ONCE'].encode('ascii'), protect=True))"
    if ($LASTEXITCODE -ne 0) { throw '无法用当前 Windows 用户的 DPAPI 保护 URL。' }
} finally {
    Remove-Item Env:GEMINI_MCP_URL_ONCE -ErrorAction SilentlyContinue
    Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
}
```

不要把 Bearer 凭据放进 URL。完全访问的 Bearer 每次启动都重新生成，只从本机完全访问授权弹窗复制，并只粘贴到云端 Gemini 连接器的鉴权设置中。

支持 MCP OAuth 2.1 的客户端可直接使用同一个 HTTPS MCP URL 自动发现并注册客户端。首次授权时，服务会要求用户在授权页明确批准，并输入 6 位一次性验证码；核对授权页中的客户端名称和目标 MCP 资源后再批准。完全访问模式的验证码显示在可见服务控制台。安全日常模式通过桌面 UI 启动时，服务标准输出被隐藏；待授权码同时保存在本机 `.state/oauth-pending.json` 的 `local_code` 字段，有效期为 300 秒，只能在本机读取。不要把验证码发给远程请求方或写入聊天/日志。`safe` 模式下刷新令牌由 DPAPI 加密保存；`full` 模式下 OAuth 令牌只保存在内存中，停止实例后失效。仍可按旧方式配置静态或一次性 Bearer 的客户端继续接入。

## 启动与验收

1. 在项目根目录运行 `.\.venv\Scripts\python.exe .\start-public.py --show-url`，仅在本机交互终端检查当前用户可解密的 HTTPS URL。命令会检查网关字段、固定主机密钥和 URL origin；不要把输出贴到聊天、Issue 或公开日志。
2. 桌面控制台选择安全日常或完全访问并启动。完全访问仍需要可见的非提权控制台、本机确认和当次新生成的 Bearer 凭据。控制台会为所选模式自动启动同一个 V2 隧道监管器。
3. 确认本机只有一个 MCP 监听 `127.0.0.1:8001`，且已移除的旧 `19451` 没有监听：

   ```powershell
   $mcp = @(Get-NetTCPConnection -State Listen -LocalAddress 127.0.0.1 -ErrorAction SilentlyContinue | Where-Object LocalPort -eq 8001)
   $old = @(Get-NetTCPConnection -State Listen -LocalAddress 127.0.0.1 -ErrorAction SilentlyContinue | Where-Object LocalPort -eq 19451)
   $mcp | Format-Table LocalAddress, LocalPort, OwningProcess
   if ($mcp.Count -ne 1 -or $old.Count -ne 0) { throw 'Expected one 127.0.0.1:8001 MCP listener and no 19451 listener.' }
   ```

4. 服务和隧道启动后，将下例中的 `example.com` 换成本机配置的域名，用不带凭据的请求探测实际 `/mcp` URL：预期 `401`，并有 `WWW-Authenticate: Bearer`。这表示 Caddy、VPS 回环转发、SSH 隧道、本机服务和鉴权已接通；不要在探测命令中放入 Bearer：

   ```powershell
   curl.exe --silent --show-error --output NUL --dump-header - --write-out "`nHTTP=%{http_code}`n" 'https://example.com/mcp'
   ```

5. 若出现 `502`，依次检查桌面状态中的 `127.0.0.1:8001` 服务与 V2 隧道状态，再核对 VPS 上 `127.0.0.1:18001` 监听和 Caddy 上游。若返回 `401`，不要尝试关闭鉴权；按本机弹窗生成的 Bearer 配置 Gemini 连接器。
6. 用完在桌面控制台停止当前模式。该模式的服务及它所管理的 SSH 子进程应退出；再启动安全日常时，公网 URL 会继续服务安全日常模式。完全访问不能设为开机自启或脱离控制台常驻。

`start-public.py --plan-only` 和 `tunnel.ps1 -PlanOnly` 只展示计划，不建立连接。不要用它们代替真实的桌面启动和公网鉴权探测。

## English summary

Safe Daily and Full Access share one local listener (`127.0.0.1:8001/mcp`), one VPS loopback reverse-forward (`127.0.0.1:18001`), and one HTTPS URL (`https://example.com/mcp`). If Safe Daily already works through Caddy, Full Access needs no new DNS record, SSH port, or public URL. Full Access starts only after local confirmation, creates a fresh Bearer credential, and reuses the shared tunnel on demand. For MCP OAuth 2.1, the proxy must also forward the protected-resource/authorization-server metadata, `/authorize`, `/token`, and `/register` paths through the same reverse tunnel. The authorization page requires a user to approve and enter a six-digit one-time code shown in the local service console.

For a new deployment, point `<PUBLIC_DOMAIN>` to `<VPS_PUBLIC_IP>`, proxy `/mcp` through Caddy to `127.0.0.1:18001` with `flush_interval -1`, and restrict a dedicated SSH account to remote forwarding on `127.0.0.1:18001`. On Windows, keep the dedicated private key, pinned ED25519 `known_hosts`, `gateway.json`, and DPAPI-protected `public-url.dpapi` under the ignored `.state/ssh-v2/` directory. Never include those local files or the one-time Bearer credential in a source archive.
