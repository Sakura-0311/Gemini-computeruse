# P0-a 基线快照与隔离浏览器诊断（交接给 Codex）

- 项目：`gemini-computer-use` v0.6.2，模块 `gemini_computer_use`
- 项目根目录：`<PROJECT_ROOT>`
- 分支：`feat/p0a-hardened`（原仓库无 git，本轮 `git init` 后先做基线提交再切分支）
- 采集日期：2026-12-02
- 执行模式：Task A 全程只读；Task B 最小配置修复 + 真实冒烟；未改动任何现有 47 项工具的接口与行为。

---

## 1. 工作区与必备文件核查

| 项目 | 结果 |
| --- | --- |
| 会话工作目录 `Documents\Default Project` | git 仓库，分支 `master`，无已跟踪改动；未跟踪 `.omo/`、`opencode-whale-song/`、`opencode-whale-song-0.1.0.zip`。是 OpenCode 皮肤仓库，**非 47 项工具来源**。 |
| 真实项目 `Documents\ChatGPT\Gemini-Computer-Use-MCP-V2` | 本轮开始时**不是 git 仓库**（`git rev-parse` 在自身及父目录均失败）。本轮已 `git init -b master`、基线提交 `chore: baseline snapshot of gemini-computer-use v0.6.2`，再切 `feat/p0a-hardened`。 |
| 仓库根 `AGENTS.md` | **不存在**（桌面有小写 `agents.md`，但不在仓库根）。 |
| 仓库根 `policy.json` v1.1.1 | **不存在**。Task C 已新建，见下文。 |
| `.state/config.toml`（初始） | 仅一行 `trace_mcp_transport = false`。 |
| 桌面 `opencode交接` | 存在且为空，作为交接产物副本落点。 |

`.gitignore` 已忽略 `.venv/`、` .state/`、`__pycache__/`、`*.pyc`，因此 Token（`token.dpapi`）、SSH 私钥、审计日志均不会进入 git。

---

## 2. 真实 `tools/list` 唯一工具名清单（只读调用 127.0.0.1:8001/mcp）

使用 DPAPI 解出的本地 Bearer Token（**不在日志/文档中打印**），经 `initialize` → `tools/list` 获取：

- `count_raw = 47`，`count_unique = 47`，**与任务单 47 项完全一致，差异项：无**。

```
background_expand_collapse
background_invoke
background_scroll
background_set_value
background_toggle
browser_isolated_click
browser_isolated_close
browser_isolated_download
browser_isolated_navigate
browser_isolated_screenshot
browser_isolated_scroll
browser_isolated_snapshot
browser_isolated_start
browser_isolated_type
click
click_element
create_workspace_file
drag
emergency_stop
end_desktop_session
find_element
focus_element
focus_window
get_audit_log
get_screen_state
get_status
inspect_background_window
inspect_ui
inspect_window_state
launch_app
list_windows
list_workspace_files
move_workspace_file
navigate_browser
observe_screen
observe_window
press_keys
read_window_ocr
read_workspace_file
run_powershell
scroll
select_foreground
select_window
set_window_state
type_text
verify_action
wait_until
```

`get_status` 基线返回（修复前）：`version 0.6.2`、`mode local`、`stopped false`、`paused false`、`interactive_desktop true`、`background_capture_available true`、`browser_configured false`、`browser_headless null`、`browser_channel null`。

---

## 3. 链路状态（全部只读确认，密钥/Token/敏感路径已脱敏）

| 链路 | 状态 | 细节（脱敏） |
| --- | --- | --- |
| `127.0.0.1:8001` | LISTENING（本轮重启前 PID 26104，重启后 PID 32260） | `python -m gemini_computer_use serve`（经 uv 启动）；**端口未改变**。 |
| 18001 公网隧道 | 活跃（重启前后 PID 已省略） | `-R 127.0.0.1:18001:127.0.0.1:8001`，账户 `<SSH_ACCOUNT>@<VPS_HOST>`，私钥 `<PROJECT_ROOT>/.state/ssh-v2/id_ed25519`；本机无 18001 监听属远程转发正常现象。**转发配置未改变**。 |
| 旧 8000 / 18000 | 无监听、无相关进程 | 旧链路当前不活动，仅只读确认，未触碰。 |
| Caddy | 本机无 caddy 进程与本地 Caddyfile | 文档仅记录远端 `/etc/caddy/Caddyfile.bak-*` 回滚点，未读取/修改远端配置。 |

---

## 4. `browser_configured: false` 根因（Task A 结论）

调用链：

1. `get_status` 返回 `"browser_configured": controls.browser is not None`（`src/gemini_computer_use/server.py:640`）。
2. `Controls.__init__` 中 `self.browser = IsolatedBrowser(...) if self.browser_hosts else None`（`server.py:275-286`）。
3. `self.browser_hosts = state.list_setting("browser_allowed_hosts")`（`server.py:275`）。
4. 初始 `.state/config.toml` **缺少 `browser_allowed_hosts`** → 空列表 → `browser = None` → `false`。

依赖与可执行文件**齐备**：`.venv/Lib/site-packages/playwright` 1.65.2 已安装；Chromium 159.0.8154.6 位于 `%LOCALAPPDATA%\ms-playwright\chromium-1255\chrome-win64\chrome.exe` 及项目 `.state\playwright\chromium-1255\chrome-win64\chrome.exe`。

结论：属于**本地配置缺失**，不是依赖缺失、可执行路径未配置或 Profile 初始化失败。走 Task B 的“最小改动修复”分支。

---

## 5. Task B 修复与冒烟结果（止损）

### 5.1 已做的最小改动（未进入 git，`.state/` 被忽略）

`.state/config.toml` 更新为：

```toml
browser_allowed_hosts = ["example.com"]
browser_headless = false
browser_channel = "bundled"
trace_mcp_transport = false
```

以项目自带 launcher 原样重启服务与隧道（`start-public.py`，端口 8001、18001 转发均不变；非 GUI 后台模式，避免 stdin 关闭导致退出）。验证：

- `tools/list` 仍为 **47** 项（无回归）。
- `get_status`：`browser_configured = true`、`browser_headless = false`、`browser_channel = "bundled"`。

### 5.2 真实冒烟四步：未全通过

| 步骤 | 结果 |
| --- | --- |
| `browser_isolated_start` 第 1、2 次 | `[approval_unavailable] Local confirmation was denied, unavailable or timed out.`（约 25s 超时，`audit.jsonl` 记 `result: denied`）。 |
| `browser_isolated_start` 第 3 次 | 本地审批**成功**，但返回 `Could not start the isolated browser. Check the Chromium installation.`（`isError: true`），无 lease。 |
| `browser_isolated_navigate` / `snapshot` / `close` | 因无 lease 未能执行。 |

按任务红线“严禁仅修改标志位；只有真实冒烟全通过才能确认 browser_configured: true”，本轮**不宣告隔离浏览器已配通并冒烟通过**；交接状态记为“已定位根因待 Codex 修复”。

---

## 6. 真正的浏览器阻塞点（精确根因，留给 Codex）

用与 launcher 相同的环境（`PLAYWRIGHT_BROWSERS_PATH=<project>\.state\playwright`）直接复现 Playwright 启动：

| 变体 | 结果 |
| --- | --- |
| `chromium.launch(headless=True)`（无 sandbox 参数） | **OK**，Chromium 159.0.8154.6 |
| `chromium_sandbox=True` + headless | `Browser.new_page: Target crashed` |
| `chromium_sandbox=True` + headed（含项目全部 args） | `Browser.new_page: Target crashed` |
| `chromium_sandbox=False` + headed + 项目全部 args | **OK** |

根因：`src/gemini_computer_use/browser.py:359-362` 的 `chromium.launch(..., chromium_sandbox=True, ...)` 在本机 Windows 会话下导致渲染进程崩溃；异常在 `browser.py:381-383` 被 `except (Error, OSError, RuntimeError)` 吞掉并 `raise BrowserError("Could not start the isolated browser...") from None`，因此 MCP 侧只能看到泛化错误。

**为何本轮不修**：`chromium_sandbox` 目前硬编码在现有工具主链路中，把它改成 `False` 会改变 47 项工具之一的安全行为，触碰“严禁侵入现有工具主链路 / 不得破坏现有工具接口与行为”红线；这属于需要你批准的高风险改动，留给 1 小时后的 Codex。

**建议修复思路（Codex）**：

1. 新增本地设置 `browser_sandbox`（默认 `true`，保持安全默认值），在 `Controls.__init__`（`server.py:278-286`）读取并传入 `IsolatedBrowser` 构造函数。
2. `browser.py` 构造函数增加 `sandbox: bool = True` 参数，`launch(chromium_sandbox=self.sandbox, ...)`；仅在显式配置 `browser_sandbox = false` 时关闭沙箱。
3. 把 `browser.py:381-383` 的异常改为 `raise ... from error`（保留原始异常文本），便于后续诊断。
4. 重跑四步冒烟；**全部通过后才把 `browser_configured` 记为已配通**。

---

## 7. 可复现验证命令（PowerShell，均在真实项目根目录执行）

```powershell
$p = "<PROJECT_ROOT>"

# 工作区 / 分支
git -C $p status --short --branch
git -C $p log --oneline -5

# 端口与隧道（只读）
netstat -ano -p TCP | Select-String ':(8000|8001|18000|18001)\s'
powershell "$p\tunnel.ps1" -PlanOnly
& "$p\.venv\Scripts\python.exe" -m gemini_computer_use doctor

# 真实 tools/list / get_status：用项目 venv 的 python，经 MCP initialize + tools/list
# （Bearer Token 从 .state/token.dpapi 经 DPAPI 解密后在脚本内使用，禁止打印）
# 参考 Task A 记录：count_raw=47, count_unique=47, browser_configured 修复前 false / 修复后 true

# Playwright sandbox 复现（不修改源码）
$env:PLAYWRIGHT_BROWSERS_PATH = "$p\.state\playwright"
& "$p\.venv\Scripts\python.exe" -c "from playwright.sync_api import sync_playwright; pw=sync_playwright().start(); b=pw.chromium.launch(headless=True,chromium_sandbox=True); print(b.new_page()); pw.stop()"

# Task C 单测（见下节）
& "$p\.venv\Scripts\python.exe" -m unittest discover -s tests -p "test_*.py" -v
```

---

## 8. 红线遵守情况

- 未修改端口 8001、18001 转发配置、Caddy 配置、旧 8000/18000 链路；仅按批准范围重启同配置服务与隧道。
- 未编写/修改 Win32 Job Object、受限令牌、PowerShell AST 执行引擎、审批弹窗状态机；审批全程走现有实现。
- 未修改任何现有 47 项工具的源码与签名；浏览器阻塞点仅诊断、不修。
- 未重写/切换桌面浏览器登录态；`navigate_browser` 仅用于基线状态读取（实际未调用）。
- 所有新文件均在 `feat/p0a-hardened` 分支上独立提交。
