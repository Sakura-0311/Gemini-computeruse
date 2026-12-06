<div align="center">

# Gemini-computeruse

**Let Gemini operate your Windows desktop — file navigation, app control, UI interaction and QA testing, through one MCP endpoint.**
**让 Gemini 通过一个 MCP 入口操控你的 Windows 桌面：文件、应用、界面交互与自动化测试。**

**Also available for macOS (Beta) — see Downloads below. / 另有 macOS Beta 版，见下方下载区。**

[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Release](https://img.shields.io/github/v/release/Sakura-0311/Gemini-computeruse)](https://github.com/Sakura-0311/Gemini-computeruse/releases/latest)
![Platform](https://img.shields.io/badge/platform-Windows%2010--11-blue)
[![macOS Beta](https://img.shields.io/badge/macOS-Beta-lightgrey)](https://github.com/Sakura-0311/Gemini-computeruse/releases/latest)
![Python](https://img.shields.io/badge/python-3.13-blue)

[简体中文](docs/locales/README.zh-CN.md) | [繁體中文](docs/locales/README.zh-TW.md) | [English](docs/locales/README.en-US.md) | [日本語](docs/locales/README.ja-JP.md) | [한국어](docs/locales/README.ko-KR.md) | [Français](docs/locales/README.fr-FR.md) | [Deutsch](docs/locales/README.de-DE.md) | [Italiano](docs/locales/README.it-IT.md) | [Русский](docs/locales/README.ru-RU.md)

</div>

<!-- mcp-name: io.github.Sakura-0311/gemini-computer-use-mcp -->

## 📦 下载 / Downloads

每个 Release 提供 9 个独立的 Windows x64 语言包，包内含本地化 `README.md` / `QuickStart.txt` 与 `package-locale.json`。`Gemini MCP.exe` 运行时可在 9 种语言间随时切换（保存在 `%LOCALAPPDATA%\GeminiComputerUseMCP\ui-preferences.json`），热更新按当前语言自动匹配对应包（回退 `en-US`），并以 `SHA256SUMS.txt` 校验完整性。

| Language | Locale | Windows x64 | Guide |
| --- | --- | --- | --- |
| 简体中文 | `zh-CN` | [⬇ 下载 ZIP](https://github.com/Sakura-0311/Gemini-computeruse/releases/download/v2.1.0/Gemini-Computer-Use-MCP-v2.1.0-win64-zh-CN.zip) | [指南](docs/locales/README.zh-CN.md) |
| 繁體中文 | `zh-TW` | [⬇ 下载 ZIP](https://github.com/Sakura-0311/Gemini-computeruse/releases/download/v2.1.0/Gemini-Computer-Use-MCP-v2.1.0-win64-zh-TW.zip) | [指南](docs/locales/README.zh-TW.md) |
| English | `en-US` | [⬇ 下载 ZIP](https://github.com/Sakura-0311/Gemini-computeruse/releases/download/v2.1.0/Gemini-Computer-Use-MCP-v2.1.0-win64-en-US.zip) | [指南](docs/locales/README.en-US.md) |
| 日本語 | `ja-JP` | [⬇ 下载 ZIP](https://github.com/Sakura-0311/Gemini-computeruse/releases/download/v2.1.0/Gemini-Computer-Use-MCP-v2.1.0-win64-ja-JP.zip) | [指南](docs/locales/README.ja-JP.md) |
| 한국어 | `ko-KR` | [⬇ 下载 ZIP](https://github.com/Sakura-0311/Gemini-computeruse/releases/download/v2.1.0/Gemini-Computer-Use-MCP-v2.1.0-win64-ko-KR.zip) | [指南](docs/locales/README.ko-KR.md) |
| Français | `fr-FR` | [⬇ 下载 ZIP](https://github.com/Sakura-0311/Gemini-computeruse/releases/download/v2.1.0/Gemini-Computer-Use-MCP-v2.1.0-win64-fr-FR.zip) | [指南](docs/locales/README.fr-FR.md) |
| Deutsch | `de-DE` | [⬇ 下载 ZIP](https://github.com/Sakura-0311/Gemini-computeruse/releases/download/v2.1.0/Gemini-Computer-Use-MCP-v2.1.0-win64-de-DE.zip) | [指南](docs/locales/README.de-DE.md) |
| Italiano | `it-IT` | [⬇ 下载 ZIP](https://github.com/Sakura-0311/Gemini-computeruse/releases/download/v2.1.0/Gemini-Computer-Use-MCP-v2.1.0-win64-it-IT.zip) | [指南](docs/locales/README.it-IT.md) |
| Русский | `ru-RU` | [⬇ 下载 ZIP](https://github.com/Sakura-0311/Gemini-computeruse/releases/download/v2.1.0/Gemini-Computer-Use-MCP-v2.1.0-win64-ru-RU.zip) | [指南](docs/locales/README.ru-RU.md) |
| 默认版（简体中文内容，供旧版更新器使用） | — | [⬇ 下载 ZIP](https://github.com/Sakura-0311/Gemini-computeruse/releases/download/v2.1.0/Gemini-Computer-Use-MCP-v2.1.0-win64.zip) | — |
| macOS Beta | — | [⬇ 下载 ZIP](https://github.com/Sakura-0311/Gemini-computeruse/releases/download/v2.0.0/Gemini-Computer-Use-v2.0.0-macOS-Beta.zip) | — |

- **最新版本 / Latest Release**：<https://github.com/Sakura-0311/Gemini-computeruse/releases/latest>
- **PyPI / `--stdio` CLI**：`pip install gemini-computer-use-mcp` → `gemini-computer-use-mcp --stdio`

## 📑 目录

- [完全访问 Phase 2（本地开发）](#完全访问-phase-2本地开发)
- [Windows 桌面应用](#windows-桌面应用)
- [启动与连接](#启动与连接)
- [工具配置](#工具配置)
- [桌面控制会话](#桌面控制会话)
- [后台窗口操作](#后台窗口操作)
- [独立浏览器](#独立浏览器)
- [操作范围](#操作范围)
- [核验和回滚](#核验和回滚)
- [V2 公网连接](#v2-公网连接)
- [公网反向代理配置（以 Caddy 为例）](#公网反向代理配置以-caddy-为例)
- [鸣谢](#鸣谢)

## 完全访问 Phase 2（本地开发）

完全访问与安全日常共用本机 MCP 入口 `127.0.0.1:8001/mcp` 和现有 V2 SSH 转发 `127.0.0.1:18001 → 127.0.0.1:8001`。在桌面控制台切换模式并启动；直接在可见 Windows Console Host 中启动时可传 `--access-mode full`，或设置 `GEMINI_MCP_ACCESS_MODE=full`。默认模式为 `safe`。完全访问仍要求本机确认、非提权会话、每次启动生成的一次性 Bearer 凭据，并保留全局单键 `Esc` 急停。两个模式互斥，不再有 `19451` 服务或独立隧道。

可选 `--full-access-settings` 指向独立 TOML 文件，支持隔离浏览器的 `browser_allowed_hosts`、`browser_headless`、`browser_channel`、`browser_upstream_proxy`、`allow_browser_visibility_override`，以及精确 HTTPS `allowed_origins` 和默认关闭的 `trace_mcp_transport`。本机启动确认后，模式、策略、启动设置和凭据在内存中锁定。磁盘配置变动在下次本机启动时生效。

先调用 `begin_desktop_session`，再把任务令牌传给 `select_window`、`shell_run` 或 `filesystem`。窗口租约依附 15 分钟任务，显示布局或 DPI 变化后重新选择。可选择当前用户的常规非提权主窗口，服务控制台和确认弹窗、锁屏、安全桌面、凭据面和提权窗口受保护。隔离浏览器支持配置 HTTPS 允许域和上游代理。通过 `get_status` 的 `effective_capabilities` 查看实际范围，结束任务调用 `end_desktop_session`。

- `shell_run` 接受 `engine`（`powershell` 或 `cmd`）、`command`、可选 `cwd` 和 `timeout_s`。默认工作目录为第一个数据根，未配置时使用当前用户主目录。整台独立实例同时执行一条 Shell 命令，Job 默认提交内存限额 1024 MiB、最多 16 个进程、30 秒超时，单次硬上限 180 秒。stdout 和 stderr 并发排空，各保留 128 KiB，并返回退出码、毫秒耗时和截断标志。急停、任务结束、取消、超时和服务退出会终止整棵进程树，根进程提前退出也会清理后代。动作已派发且结果无法确认时，先核对结果再重试。
- Shell 继承当前非提权 Windows 令牌。普通用户和使用 UAC 筛选令牌的管理员账户均可启动。提权、UIAccess 和高完整性令牌会被拒绝。规则拦截显式格式化、原始磁盘、关机重启、提权和控制面路径。间接脚本仍具有同用户读写能力，因此磁盘控制面存在已接受的残留风险。实例凭据仅在内存持有。审计和传输追踪仅记录操作元数据，命令、输出和文件内容由经过认证的 MCP 响应交付。
- `filesystem` 接受 `operation`、绝对 `path`，写入时提供 `text`，移动时提供绝对 `destination`。只有本机配置的 `data_roots` 内可以访问。支持列表、读取、创建或覆盖文本、创建目录、同卷移动和删除。删除文件或空目录须逐次本机确认。文本最多 256 KiB，二进制读取只返回元数据和 SHA-256 摘要。大二进制摘要覆盖前 256 KiB，并标记摘要范围。写入使用同目录暂存文件，落盘并关闭后复核目标身份，再通过同卷原子替换提交。支持 NTFS、exFAT 和 FAT32。可移动本地卷仅在 `data_roots` 显式授权盘符根目录或子目录后开放。UNC、设备路径、备用数据流、重解析点、硬链接及系统和控制面路径受保护。

源码版本 1.7.5 提供 Windows 窗口控制和独立 Chromium，并可显式启用 Chrome 单标签页。MCP Streamable HTTP 唯一监听 **http://127.0.0.1:8001/mcp**。`mcp-endpoint.json` 是本机监听、路径与 SSH 转发映射的单一配置源。

Google 连接器收到的结构化数据以 JSON 文本返回。控制台分别显示公网隧道状态和最后一次通过鉴权的 Google 请求状态。HTTP 响应成功表示服务已发出响应，Gemini 最终能否使用其中的图片需在客户端核对。

MCP 传输追踪默认关闭。需要排查会话 404 或瞬断时，在 `.state/config.toml` 临时设置 `trace_mcp_transport = true` 并重启。每个 HTTP 请求在 `.state/transport-trace.jsonl` 留下一条 `schema_version: 2` 记录，包括 UTC 毫秒时间、请求关联号、HTTP 方法、脱敏路径、状态、耗时、会话池和断流状态。已鉴权请求可用 `sid_in` 和 `sid_issued` 的短哈希关联同一进程中的会话。SDK 已读取且可安全解析的 JSON-RPC 请求会附带已知的方法和工具名。主动关闭记录 `terminated`，SDK 空闲回收单独记录 `idle_timeout`。响应头尚未发出的断开以空状态码记录。

追踪行上限为 1 KiB，每 1 MiB 轮转并保留一个历史文件。记录只包含诊断字段，省略凭据、完整会话 ID、Cookie、工具参数、网页和响应正文。升级时，现有追踪文件可能同时包含旧记录和版本 2 记录。

普通 MCP 和 Gemini 连接器各自使用独立的 HTTP 会话池。两者的有状态传输会话默认在空闲 300 秒（5 分钟）后释放。Gemini 连接器的会话模式授权有效期独立计算，最长 15 分钟。窗口访问通过同一任务的 `desktop_session` 和 `lease` 延续，结束任务时可用 `end_desktop_session` 立即释放授权。

## Windows 桌面应用

双击 Windows 桌面的 `Gemini MCP.exe`，点击「启动 MCP」启动本机服务与独立公网隧道。公网 MCP 探测通过后显示「已连接」。「停止 MCP」或关闭窗口会关闭本应用启动的服务和隧道。

「暂停控制」保持 MCP 连接，拒绝新的控制操作。已经派发给 Windows 或浏览器的操作可能完成，界面在当前调用退出后显示「已暂停」。只能在本机点击「继续控制」，恢复后需要重新观察窗口。`Ctrl+Alt+F11` 急停会终止控制子进程的 Windows Job Object，并阻止新的控制调用。状态查询仍可用，恢复控制需要本机重启 V2。

在地址卡选择「复制地址」即可粘贴到 Gemini，连接名称填写 `Gemini-computeruse`。地址默认遮蔽，显示后按 `Esc` 或切换窗口会重新遮蔽。「复制地址」也可在服务停用时使用。地址受当前 Windows 用户的 DPAPI 保护。

打开标题栏的「授权设置」，选择本次会话或 1–480 分钟，再选择「完全权限」或「按范围自定义」。完全权限在任务首次本地批准后放行本机支持范围内的所有桌面和 MCP 操作。识别到删除用户数据时逐次确认。切换模式会保留自定义勾选。更改权限范围或有效期会撤销已有窗口与 MCP 任务授权，也可以随时点击「撤销现有授权」。

此 EXE 使用本机已经部署的 V2 环境与凭据，可从项目目录或 Windows 桌面启动。源码位于 `desktop`，运行 `.\desktop\build.ps1` 生成 Windows x64 EXE。安装、迁移或排障可用下方命令行方式。

## 启动与连接

1. 首次安装运行 `install.ps1`。依赖使用 uv 托管的 Python 3.13 和独立环境，版本由 `uv.lock` 固定。
2. 双击 `start.cmd`。正常退出按 `Ctrl+C`。端口已被占用时，启动会失败。
3. 要在客户端填写鉴权，在本机交互终端设置 `PYTHONPATH` 为项目的 `src` 后，运行 `.\.venv\Scripts\python.exe -m gemini_computer_use token`。令牌由当前 Windows 用户的 DPAPI 保护。通过客户端的凭据配置入口填写 `Authorization: Bearer <V2 值>`。
4. 先调用 `get_status`。使用 `list_windows` 获取候选，使用 `select_window`（或 `select_foreground`）绑定窗口并在需要时申请本机批准。后续操作使用该窗口的 `lease` 和任务的 `desktop_session`。完全权限模式首次批准后，可在同一任务中切换到其他受支持窗口。窗口标题变化后重新观察即可。按 `Ctrl+Alt+F11` 或调用 `emergency_stop` 停止控制，在本机重启 V2 恢复。

## 工具配置

`gemini_v1_compact` 默认暴露 9 项工具。在本机 `.state/config.toml` 设置 `tool_profile = "gemini_v1_full"` 并重启可使用原有 53 项工具。旧的 `desktop_minimal`、`background_automation` 和 `web_isolated` 配置仍可选择。`get_status` 返回当前工具配置、审批模式和急停键。精简客户端可用任务结束工具主动释放租约，本机可用 Ctrl+Alt+F11 急停。

默认说明由 `src/gemini_computer_use/tool_descriptions.json` 提供。可在 `.state/tool-descriptions` 放置命名的 JSON 对象，按工具名为每项填写一条说明，再用 `tool_description_template` 指定文件名，不含扩展名。模板只更改工具说明。

## 桌面控制会话

会话模式是默认值，普通 MCP 任务最长 120 分钟，Google 连接器最长 15 分钟。首次授权会返回 `desktop_session`；跨工具继续任务时传入该令牌，可共用首次授权的操作范围。无状态客户端尤其需要传递此令牌。结束仍有效且属于当前客户端的任务时，一次 `end_desktop_session` 即可释放任务、窗口租约和该任务所属的隔离浏览器。若只想关闭浏览器并继续使用任务，调用 `browser_isolated_close`。保存新的权限范围或有效期会立即撤销旧令牌。

支持的桌面目标包括记事本、浏览器、Word、Excel、PowerPoint、画图、计算器和普通文件资源管理器窗口。候选窗口获批前只返回程序名、是否前台以及匿名引用。前台工具需要已获批的窗口位于前台。

可在「授权设置」中打开本机应用名单，加入固定磁盘上的受支持图形程序。已登记应用必须由用户先打开，MCP 核对程序路径和文件指纹后才能发现窗口。更换程序版本后需重新登记。移除或添加应用会撤销当前任务和窗口授权，任务内权限仍由原有模式决定。

`observe_window` 默认返回截图、观察引用、UIA 树和焦点状态。可分别请求截图或结构化状态。前台截图优先使用 Windows Graphics Capture，核对物理边界后裁到客户区。采集进程复用已加载的依赖，每次仍新建针对目标窗口的原生采集会话并复查保护状态。`observe_screen` 和 `observe_window` 默认比较 WebP 和 PNG 的编码大小，长边最多 1280 像素，WebP 质量 80。可显式指定 WebP、JPEG 及 `quality` 或 `max_edge`，也可用 `image_format="png"` 获取原尺寸的无损截图。返回的 `width`、`height` 与 `pixel_to_screen_scale` 对应传出的图片。

`include_ocr` 默认为 `false`。传入 `include_ocr=true` 或调用 `read_window_ocr` 可读取文字。OCR 和点击复核使用原无损帧。OCR 选区使用四边坐标，右边界和下边界不包含。压缩截图响应里的 `capture_size` 是 OCR 选区和后台 OCR 坐标使用的原图尺寸。前台 OCR 返回物理屏幕坐标。RapidOCR 按阅读顺序识别至多 24 个文字区域，达到识别或输出上限时返回 `truncated=true`。模型在本机复用，空闲、取消或超时后回收进程。

`observe_window(annotate=true)` 可在截图上显示编号控件框。UIA 没有可标记控件时，标注请求会通过 OCR 寻找可见文字，识别不到文字时显示视觉网格。编号只在本次观察中有效，`marks.items[].rect` 使用 `capture_size` 对应的像素，前台的 `screen_point` 可配合本次观察令牌用于现有坐标工具。后台图片的标注用于观察。

UIA 观察默认省略 `IsOffscreen=true` 的控件，仍在遍历限额内寻找可见后代。可传 `max_depth` 限制树深，深度 0 仅检查根节点。确需查看离屏控件时可用 `include_offscreen=true`。如果遍历未覆盖完整范围，响应会标记 `truncated`，并省略需经过完整敏感字段检查的文档正文和选中文本。`focus_element` 可按新快照中的 UIA 引用设置焦点。

- `fill_field` 按精确 UIA 名称或 Automation ID 聚焦并替换单个可编辑字段，`submit=true` 额外校验焦点后按 Enter。默认用 Unicode 键盘输入。指定 `method="paste"` 时，需要开启剪贴板工具并在本机一次性批准替换剪贴板。工具在发送前核对粘贴内容。
- `interact_and_wait` 使用 `wait_name`、`wait_automation_id` 或两者的精确匹配判断控件是否出现。目标状态已成立时跳过动作。查询仅限原租约绑定的前台窗口内同进程控件。独立顶层弹窗即使由同一进程拥有，也需单独选择并授权。动作发出后前台切换时，返回已执行但未核实，请重新观察。
- `observe_compact` 默认返回 48 节点、深度 6 的可见 UIA 树和长边不超过 960 像素的压缩图。传 `include_screenshot=false` 仅返回 UIA 文本，不签发坐标凭证。
- 带截图的前台 `observe_compact` 或 `observe_window` 可为控件返回短 `element_ref`。调用 `click_element` 时，将它与同次 `observation` 一起传入。也可以在 `click`、`drag` 和带坐标的 `scroll` 中传 `coord_space="normalized_1000"`，按观察的客户区使用 0 到 1000 的坐标。
- `find_element` 支持 `selector={"control_type":"Button","name":"保存"}`，`interact_and_wait` 用相同格式的 `wait_selector`。各条件按精确值组合，也可指定 `automation_id`。
- 本机可维护 `.state/adapter_registry.json`，形如 `{"version":1,"profiles":[{"executable":"C:/Apps/App.exe","sha256":"<64 位十六进制摘要>","window_class":"AppWindow","selectors":{"save":{"name":"保存","control_type":"Button"}}}]}`。已授权窗口与程序摘要、窗口类匹配时，`find_element(adapter_key="save")` 可复用该选择器。文件随常规升级保留。
- Explorer 路径查询默认关闭。启用 `enable_explorer_context` 并配置只读命名挂载后，可用 `inspect_window_state(include_app_context=true, app_context_mount="scratch")` 请求挂载内相对目录和选中文件名。活动标签不可唯一确认时，普通 UIA 状态仍可用。
- `batch_actions` 在同一个前台窗口中串行执行 1–8 步。选择或调用原生控件可使用 `click_element` 和精确 `selector`，也可用当前租约的 `element_ref` 或 UIA `runtime_id`。如动作应改变同一窗口标题，下一步使用 `wait_for` 和 `title_contains`。批次可用 `read_window_ocr` 作为末步。失败、切窗或人工接管时停止，回执给出已完成步骤和从 0 开始的失败索引。需要 L3 的动作请单独执行。结果为 `unknown` 时请先核对当前界面。
- `click` 继续使用一次性的截图令牌。`click_element` 的原生动作由独立 UIA 进程送达，超时或交付不确定时返回未知状态。可以用 `post_observation` 获取摘要、UIA 变化或指定区域 OCR；传 `{"mode":"none"}` 跳过回读。
- `read_window_ocr` 在支持简体中文或英语语言包的 Windows 上优先使用 WinRT。局部选区按源截图 `capture_size` 裁剪，小于 1200×400 的选区采用 2× 放大。默认观测用 UIA 文本。启用 `enable_adapter_ocr` 后，精确匹配的本机画像可用 `ui_kind: "self_drawn_ocr"` 触发按需 OCR。显式传 `include_ocr: false` 跳过该规则。
- 本机审批策略位于 `%LOCALAPPDATA%\GeminiComputerUse\policy.json`，也可用 `GEMINI_CU_HOME` 指定其目录。已有 `.state/policy.json` 可继续使用，优先于默认的本机数据目录。进程名白名单须同时命中曾在本机允许的精确程序身份。低风险记事本标签切换可跳过逐次确认；原高危、后台和整任务权限继续单独检查。
- 临时剪贴板仍需本机启用 `enable_clipboard_tools`，精简配置通过批次的 `paste_text` 使用。在完整配置中另启用 `enable_private_paste_tool` 可直接调用。对于无法安全备份的剪贴板格式，粘贴会在写入前停止。
- 配置命名工作区并启用 `enable_compact_workspace` 可加入 `workspace_read` 和 `workspace_write`。写入要求有效任务、冻结策略可写挂载以及本机 `allowed_write_dirs` 命中。支持目录根内的 UTF-8 `.txt`、`.md` 和 `.csv` 的新建、覆盖与追加。
- 已配置浏览器域名时，可用 `enable_compact_browser` 加入 `browser_run`。它复用现有隔离浏览器的域名、导航和任务授权，在临时会话中打开一个网址并返回快照后关闭浏览器。精简配置最多 12 项工具。
- 派发前台输入时，目标窗口显示可点击穿透的边框。移动实体鼠标超过 25 个物理像素或按 Esc 会中止后续输入。如果已有部分输入送达，先重新观察结果。安全日常全局急停使用 Ctrl+Alt+F11；完全访问实例使用全局 Esc。
- 已绑定窗口或隔离浏览器上的输入动作可传 `return_delta=true` 来核对操作前后的标题、焦点和画面是否变化。数据不可用的项目返回空值，回执中只给出画面是否变化。

按范围自定义可选择首次任务一并授权的能力；未勾选能力仍会逐次确认。完全权限在任务首次本地批准后放行所有受支持的桌面、后台、浏览器、文件区和诊断操作；识别到删除用户数据时单独确认。多行输入只可用于已验证的记事本多行编辑区。

打开 Chrome 中的 HTTPS 页面时优先调用 `navigate_browser`。自定义模式按首页/其他网址的权限项控制确认；完全权限在任务首次批准后可导航。该工具会先验证 Chrome 工具栏地址栏存在，再输入并核对网址后回车。首次资料选择页会提示用户先在本机选择个人资料或访客模式，不会自动选择。Gemini 自己的连接器提示由 Gemini 管理。

## 后台窗口操作

在 Gemini 中提出「在后台操作指定窗口」，使用 `list_windows` 查找窗口，再通过 `select_window` 设置 `background=true`。自定义模式需把后台能力纳入授权；完全权限在任务首次批准后可直接切换到后台窗口。后台授权默认保留当前前台窗口。自定义模式下，已获前台授权的窗口仍需单独批准后台范围。

`inspect_background_window` 读取已授权的后台窗口控件。按新读到的 `runtime_id`，可以触发按钮、切换复选框、替换输入框内容、滚动，或用 `background_expand_collapse` 明确设置支持展开的控件状态。展开和折叠沿用「后台触发或切换控件」授权。完全权限下，识别到删除用户数据时仍会确认。后台动作关闭了 Windows UI Automation 的自动聚焦，目标应用仍可自行弹出新窗口或切换焦点。若工具报告前台发生变化或结果未确认，先重新观察。

窗口被遮挡时可操作仍暴露可访问性接口的控件。后台范围限处于打开状态且未最小化的窗口。可在后台租约下用 `observe_screen(allow_background=true)` 请求 Windows Graphics Capture 截图，或在 `observe_window` 中同时请求截图和结构化信息。后台截图仅用于观察，OCR 使用图片内坐标。系统拒绝捕获受保护窗口，无法获得后台帧时改用已授权的前台截图。快捷键、坐标点击和拖拽需要前台和新的观察引用。

后台 UIA 最多并发四个不同窗口。同一 HWND 在操作结束前保持独占，即使调用来自不同 MCP 会话。窗口忙时返回 `operation_busy`，等待空闲后可刷新状态。

## 独立浏览器

`browser_isolated_snapshot(selector={"role":"heading","name":"标题"})` 只读当前主文档中唯一且可见的匹配文本，最多 256 个 UTF‑8 字节。省略选择器仍返回常规快照。页面触发的对话框会被取消，页面自动下载会被阻止。涉及对话框或下载的写入结果可能未知，可先读快照确认。需要保存的文件通过 `browser_isolated_download` 单独授权。

独立浏览器在本机 `.state/config.toml` 配置 `browser_allowed_hosts` 后启用，示例见 `config.example.toml`。设 `browser_headless = true` 并重启即可在后台运行。`browser_channel` 默认使用随项目安装的 `bundled`，也可明确选用本机安装的 `chrome` 或 `msedge`。各渠道均使用 Chromium 沙箱，只允许配置的 HTTPS 域名。隔离浏览器默认跑在一个用完即弃的子进程里：每次会话开始时拉起、结束时销毁，这样同一进程反复启停驱动导致驱动静默退出的问题就不会出现；把 `browser_host_mode` 设为 `inline` 可退回进程内运行。子进程握手有 15 秒上限，超时直接强杀并返回明确错误码，不会阻塞主服务；子进程崩溃会被计数，短时间内反复崩溃则返回提示需要重启服务的错误。

若本机只能经代理出网（例如 TUN 模式客户端会把域名解析成 198.18 段的 Fake IP），把 `browser_upstream_proxy` 设为 `http://host:port`：域名白名单仍在本机强制校验，DNS 解析与实际连接交给上游代理，浏览器审计记录会带一条上游代理标记；该配置默认关闭，留空即走直连并保留本地 Fake IP 拦截。启用下载还需配置专用绝对路径。设置完成后可通过 `browser_enabled` 查看是否可调用，`browser_configured` 在本次运行中实际完成启动、导航、快照、点击、下载及关闭后才为真。默认 OCR 使用随 RapidOCR 安装的离线模型，也可以配置本机 Tesseract。

`browser_isolated_start` 默认使用临时资料。启用独立客户端凭据和 `enable_persistent_browser_profiles` 后，可按任务指定 `profile="persistent_isolated"`。资料保存在 `.state/browser-profiles` 下，由客户端凭据代际和域名配置隔离。同一凭据可继续使用自己的站点资料，凭据撤销再发放后使用新目录。该功能使用 V2 的专用资料目录。

### 可选的 Chrome 单标签页轨道

默认 `gemini_v1_full` 保持 55 项工具，`browser_isolated_*` 仍只操作隔离浏览器。要显式启用真实标签页，在本地启动配置选择 `tool_profile = "gemini_v1_real_tab"`，并设置 `real_tab_allowed_origins` 为精确 HTTPS origin 列表。该 profile 增加 `browser_real_tab_bind`、`browser_real_tab_snapshot`、`browser_real_tab_click` 和 `browser_real_tab_release`。

使用支持状态会话的 MCP 客户端，先授权 Chrome 窗口，再用窗口租约、任务令牌和 origin 请求配对。用户在目标标签页点扩展图标并输入一次性码。快照只提供脱敏按钮引用。点击要求新的快照、经验证的前台视口和本地敏感操作权限。表单及身份验证由用户处理。同源重载保留租约并使旧快照失效，跨 origin、关闭标签页、空闲超时和急停均撤销整个租约。Chrome 仍保持打开。

安装扩展与 Native Host 的步骤见 [Native Host 说明](native_host/README.md)。桥接走 Native Messaging 和 Named Pipe，无额外 TCP 监听。

可以在本地设置 `browser_domain_routes`，用已有 `browser_allowed_hosts` 中的精确域名预选命名隔离资料或提出 `real_tab` 交接建议。选中命名资料时仍须满足持久资料与独立凭据条件。显式 `profile_name` 优先于命名资料路由。导航拒绝会报告脱敏的 HTTP 状态或人工操作原因。普通 403 与人机校验不会触发自动切轨。对交互式登录或客户端证书，用户可以选择启动新的本地配对，原请求不会自动重放。

检测到同窗口所有的原生文件或证书对话框时，真实标签页进入 `waiting_for_user`。用户自行处理并返回配对的标签页，再调用 `browser_real_tab_snapshot(resume=true)`。V2 复核任务、文档与视口后才返回新引用。隔离轨保留 `browser_isolated_request_handoff` 的显式人工接管。

向 `browser_isolated_start` 传入 `url` 可在启动时完成首次 HTTPS 导航，并在 `navigation` 中返回结果。与 URL 一起传入 `include_snapshot=true` 可同时取得精简的 `snapshot.snapshot_id` 和 `snapshot.elements`。组合启动失败时，服务关闭本次启动的浏览器并释放本次新建的任务。借用的任务与窗口授权仍可用。遇到 `outcome=unknown` 时先核对结果。

已启动的浏览器可用 `browser_isolated_navigate(include_snapshot=true)` 同时导航并读取含无障碍树和引用的快照，也可一起请求 `return_delta`。若返回 `snapshot_error`，导航已经完成，可以单独调用 `browser_isolated_snapshot` 补读。对 `outcome=unknown` 的导航请先核对结果。

`browser_isolated_batch_actions` 最多执行八步。使用 `element_ref` 时必须提供对应的 `snapshot_id`，其余批次可省略。批次内的 `navigate` 步骤必须提供 `url`。导航后可以继续等待文字、滚动或读取快照。新页面的引用应与返回的新 `snapshot_id` 一起在下一次调用提交。批次遇到首个失败或未知结果即停止。

`browser_isolated_snapshot` 可传 `include_console_errors=true` 获取有界的脱敏错误记录。传 `network_idle_timeout_ms` 会等待 500 毫秒无请求，再读取快照。超时仍返回快照并标记 `network_idle=false`。

收到 `browser_disconnected` 后，可用 `browser_isolated_start` 重新启动并获取新租约。恢复后先观察并核对原操作的结果，已发出的点击和表单输入不会自动重放。

### 前台 Chrome 与隔离浏览器的边界

前台 Chrome（navigate_browser）只操作当前获得授权的可见窗口。仅检查 HTTPS 与域名语法格式，拒绝 IP 字面量与本地域名，不做本地 DNS 反查。弹窗确认的是用户愿意打开该 URL，不证明实际连接或重定向的目的地属于公网，最终出站限制仍由浏览器所在网络或代理负责。

隔离浏览器（browser_isolated_*）不继承当前 Chrome 窗口或登录会话。可见和无头模式使用同一套网络策略：限定 HTTPS 允许列表，在建立连接时验证 DNS 并连接合格的公网地址，不因切换可见性而放宽。

### TUN / Fake-IP 代理

如果 HTTPS 导航报“proxy Fake-IP address”，说明 Windows 为目标网站返回了代理合成的地址（例如 198.18.0.0/15），不代表代理实际连接的是公网。隔离浏览器和受控下载不会改用系统代理来绕过公网校验；桌面导航不再做本地 DNS 反查，因此不会据此判断代理的实际出站地址。

如需保留代理，请在实际出站代理上禁止连接回环、私网、链路本地及其他非公网地址。桌面导航不再执行 DNS 前置检查，也不是浏览器出站防火墙；最终连接及重定向的网络边界仍需由部署侧保护。隔离浏览器仍按允许的公网地址建立连接。

## 操作范围

- 先用 UIA 名称或 Automation ID 定位，再用 OCR 或截图。坐标使用物理屏幕像素，截图原点和缩放随图片返回。坐标点击要求最近一次截图，执行后重新观察。
- 遇到多个同名控件时，可用前台 `observe_window` 同时读取截图和控件，再调用 `click_element(lease, runtime_id, observation)` 选择刚观察到的具体控件。操作前再次校验画面和目标。常用按键别名采用同一权限规则，部分数字键盘和标点键仅用于经验证的范围。
- 截图覆盖已授权的单个窗口。相关独立窗口在 `list_windows` 中可返回所属窗口引用，须分别绑定后观察。锁屏、断开的桌面和受保护窗口会拒绝截图。独立浏览器截图会遮挡可识别的表单输入。
- V2 文件区 `.state/workspace` 支持读取、新建和移动 UTF-8 文本。新建和移动均拒绝覆盖。PowerShell 默认禁用。启用后的版本与 UTC 时间诊断在无网络能力的临时 Windows AppContainer 和限额 Job Object 内进行 AST 校验后执行。
- 设置 `enable_scoped_approvals = true` 后，文件区新建、隔离浏览器下载和固定 PowerShell 诊断在同一任务中只对相同参数复用最多五分钟的批准，撤销任务或修改授权设置立即失效。
- 本机可在 `[workspace_mounts]` 配置命名目录。该路径还必须精确出现在冻结策略的相应只读或可写清单里。文件工具使用可选 `mount` 参数，受任务与参数授权约束。`run_powershell` 的 `process_status` 与 `service_status` 是含诊断范围任务下的原生只读操作；启用 `enable_workspace_deletion` 后，`remove_workspace_file` 只在逐次 L3 本机确认后删除经核验的一个文件。
- 文本剪贴板工具属于 `system_power`。使用前须在本机设置 `enable_clipboard_tools = true`，每次仍须持有前台窗口租约并通过本机一次性批准。读取脱敏后返回，写入会替换当前剪贴板。
- `.state/audit.jsonl` 记录风险等级、结果和耗时。删除识别使用 UIA 名称或 Automation ID、网页无障碍名称和回收站目标，也覆盖重点场景中的 Delete 键、用 Enter 或 Space 激活具名删除控件，以及后台工具清空非空输入。无法可靠判定文件是否有备份，所以识别到的删除均要求本机确认。纯像素界面和应用自定义的操作可能没有足够信息判定删除意图。应用白名单、独立浏览器域名白名单、文件区边界、密码字段限制和只读 PowerShell 命令限制继续适用。

## 核验和回滚

服务停止时，在项目 PowerShell 运行以下命令。测试临时启动 8001，验证鉴权、MCP 握手、工具发现、安全门槛、审计和会话关闭。

    $env:PYTHONPATH = Join-Path (Get-Location).ProviderPath 'src'
    & .\.venv\Scripts\python.exe smoke.py

`uninstall.ps1` 删除 V2 运行环境和浏览器缓存，保留配置、鉴权和审计。`-RemoveState` 同时删除 V2 本地状态。启动前基线见 `baseline.md`。

## V2 公网连接

V2 SSH 隧道的主机、端口、账户和 HTTPS 域名从本机未入库的 `.state/ssh-v2/gateway.json` 读取；私钥和固定主机公钥也保存在该目录。服务器端应限制专用账户只允许回环反向转发。默认映射为 VPS `127.0.0.1:18001` 到本机 `127.0.0.1:8001`。示例域名使用 `example.com`；源码包不含本机连接状态或凭据。

P0-b 的独立客户端凭据模式默认为关闭。可在本机交互终端用 `python -m gemini_computer_use client-token --client spark-web` 或 `--client gemini-windows` 创建或读取对应的 DPAPI 凭据。两端均能通过现有网关送达各自凭据后，再启用 `require_distinct_client_credentials`。启用后，服务只接收两端的独立凭据。撤销命令为 `python -m gemini_computer_use revoke-client --client <客户端>`，此后该客户端的旧凭据无法通过鉴权。重新发放会要求新建 HTTP 会话和重新授权桌面任务。另一端已有授权仍可使用。

1. 双击 `start-public.cmd`，等待隧道确认回环落点。这个窗口管理本机 V2 服务及 SSH 重连，按 `Ctrl+C` 停止两者。
2. 在本机交互终端从项目目录运行 `.\start-public.cmd --show-url`，读取 V2 的完整 HTTPS 地址。该地址含入口凭据，仅填写到所需的 Gemini MCP 配置，避免转发或记录。
3. 在 Gemini 连接后先调用 `get_status`。真实窗口截图和输入按本指南的本机弹窗流程确认。Gemini 网页已通过同帧 OCR、输入和释放窗口授权实测。各客户端的核验范围见 `acceptance.md`。

已经启动本机版时可用 `tunnel.ps1` 单独管理 V2 SSH 隧道。`tunnel.ps1 -PlanOnly` 仅显示本机配置来源、回环映射和主机密钥验证方式。移机需要重新配置独立密钥和入口凭据。

### 完全访问共用公网入口

详细模式切换、启停步骤、故障排查与两条手动验证命令见[完全访问与共用公网入口操作指南](docs/FULL_ACCESS_TUNNEL_GUIDE.md)。

从零配置 DNS、Caddy、受限 VPS SSH 账户、本机 SSH 主机密钥 pin、`gateway.json` 和 DPAPI 保护的 MCP URL，请按[共用公网入口配置指南](docs/SHARED_PUBLIC_TUNNEL_SETUP.md)操作。若安全日常公网入口已可用，完全访问直接复用它，不需要添加第二条路由或公网地址。

完全访问启动后复用既有 `18001 → 8001` V2 SSH 隧道。控制台每 5 秒发送一次不带凭据的 HTTPS 探测；仅收到 `401` 和 `WWW-Authenticate: Bearer` 时才显示公网入口已连接，并开放地址显示/复制。停止完全访问会关闭本次隧道监管器。云端连接地址从本机加密配置读取；请从授权弹窗复制本次的一次性 Bearer 凭据。

公网启动器开启 TCP 保活，每 10 秒发送 SSH 保活，连续三次无响应时由 SSH 断开并重连。公网连续探测失败且本机服务仍健康时，启动器可单独重启 SSH 子进程。重连退避为 2–20 秒，探测触发的重启至少间隔 90 秒。

### 标准 MCP OAuth 2.1 一键授权

自 v1.7.5+ 起，单一入口 `127.0.0.1:8001/mcp`（及公网反代地址 `https://<domain>/<prefix>/mcp`）内置标准 MCP OAuth 2.1 授权服务，同时保留原有静态/一次性 Bearer Token 兜底兼容：

1. 未认证请求返回 `HTTP 401` 与 `WWW-Authenticate: Bearer resource_metadata="...", scope="mcp:tools"`。
2. 支持 RFC 9728（`/.well-known/oauth-protected-resource`）、RFC 8414（`/.well-known/oauth-authorization-server`）、RFC 7591 动态客户端注册（`/register`）、CIMD、PKCE（仅 `S256`）、Resource Indicators（RFC 8707）与 `iss` 参数（RFC 9207）。
3. 授权确认页（`/authorize`）强制要求用户显式批准并输入 **6 位一次性验证码**，防止公网链接泄露后被远程静默同意。完全访问模式的验证码显示在可见服务控制台；安全日常模式通过桌面 UI 启动时，验证码保存在本机 `.state/oauth-pending.json` 的 `local_code` 字段，有效期 300 秒。
4. `safe` 模式下 `refresh_token` 经 DPAPI 加密持久化并支持轮换；`full` 模式下所有 OAuth Token 仅驻留内存，重启即失效。

## 公网反向代理配置（以 Caddy 为例）

如果你通过子路径前缀对外暴露 MCP 服务，**必须同时转发 OAuth 发现与授权端点**，并确保**不要在 `/mcp` 路由上覆盖 `Authorization` 请求头**，否则客户端虽然能看到 `401` 挑战，但无法完成 OAuth 授权或透传动态 Bearer Token。

> 以下 `/your-prefix` 为占位符，请替换为你在本机配置的真实路径前缀，切勿将真实前缀或凭据公开提交。

```caddyfile
# 1. 转发 MCP 主路径（切勿添加 header_up Authorization 覆盖）
@mcp_main path /your-prefix/*
handle @mcp_main {
    reverse_proxy 127.0.0.1:18001 {
        flush_interval -1
    }
}

# 2. 转发 OAuth 元数据与授权端点（按实际端点路径补齐）
@mcp_oauth path /.well-known/oauth-protected-resource* /.well-known/oauth-authorization-server* /authorize /token /register
handle @mcp_oauth {
    reverse_proxy 127.0.0.1:18001 {
        flush_interval -1
    }
}
```

若你的原配置使用 handle_path 剥离前缀，请保持主路径的 handle_path 不变，仅单独新增上述 @mcp_oauth 的 handle 转发块；flush_interval -1 用于保证流式响应低延迟。

常见问题排查（FAQ）

1. 首次打开客户端提示“未找到本机 V2 环境或公网配置”且“启动 MCP”按钮置灰，底部报 config.toml 读取失败

原因：尚未完成本地初始化部署、解压目录不完整，或当前工作目录下缺少/无权读取 config.toml。

解决：

确认压缩包已完整解压到本地非临时目录（避免直接在压缩包内双击运行）。

按 Quick Start 先执行初始化/部署脚本，生成本机运行环境与 config.toml。

检查 config.toml 是否存在、格式是否完整以及当前用户是否具备读取权限，修复后重启客户端。

2. 控制台显示“公网已验证（绿灯）”，但 Gemini 端调用一直返回 401 Unauthorized

原因：控制台绿灯仅代表公网 /mcp 可达并返回了预期的 401 + Bearer 挑战；若反代漏转 .well-known / OAuth 路径，或在反代层覆盖了 Authorization 请求头，客户端就无法完成 OAuth 发现与鉴权。

排查：

浏览器或 curl 访问公网 /.well-known/oauth-protected-resource 与 /.well-known/oauth-authorization-server，确认均返回 200 application/json 而非 404。

检查 Caddy/Nginx 的 /mcp 路由中是否残留固定 Authorization 请求头覆盖，如有请立即移除并重载配置。

修改后在 Gemini 端重新发起 OAuth 授权，并按本机控制台弹窗确认；若使用手动 Bearer 模式，需确保填入的是本次启动生成的最新凭据（服务重启后旧凭据会失效）。

## 鸣谢

本项目在设计与实现上受益于以下开源项目，特此鸣谢：

- [LXG1218/auto-computer](https://github.com/LXG1218/auto-computer)：电脑自动化操控的思路与实践参考
- [Windows-MCP](https://github.com/CursorTouch/Windows-MCP)：Windows 桌面 MCP 服务的先行实现
