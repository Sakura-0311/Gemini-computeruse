# HANDOFF.md — OpenCode → Codex 交接单

- 分支：`feat/p0a-hardened`
- 最新 Commit：`a3fc353 feat(p0a): add standalone policy_loader and path boundary tests`（本文件随后以 `docs(p0a): add HANDOFF.md` 提交）
- 真实 `tools/list` 核验结果：共 `47` 项（是否与 47 项完全一致：是，差异项：`无`）
- 隔离浏览器（`browser_configured`）状态：`已定位根因待 Codex 修复（详见 docs/p0a_baseline_snapshot.md）`
- 新增文件与测试结果：`policy_loader.py`（项目根目录，配套 `policy.json` v1.1.1 与 `tests/test_policy_loader.py`），单测命令 `& "<PROJECT_ROOT>\.venv\Scripts\python.exe" -m unittest discover -s tests -p "test_*.py" -v`，结果 `12/12 通过`
- 留给 Codex 的下一步入口：
  1. 落地基础 `session_id` 隔离与统一策略层切流（接入本轮已写好的 `policy_loader`）
  2. 实现 PowerShell OS 级隔离（Windows Job Object + 受限令牌）与 AST 预检
  3. 完成 P0-a 剪贴板工具与 A03/A04/A05 真机证据验收。
  4. 文件统一放“opencode交接”文件夹（桌面上）

## 补充说明（不改变上方格式）

- `browser_configured` 通过补 `.state/config.toml` 的 `browser_allowed_hosts`（非仅改标志位）已变为 `true`，服务与 18001 隧道同端口/同转发重启，`tools/list` 仍为 47 项；但四步冒烟未全通过：`chromium_sandbox=True`（`src/gemini_computer_use/browser.py:359-362`）在本机导致 `Browser.new_page: Target crashed`，异常在 `browser.py:381-383` 被吞掉。按红线未修改该主链路，留待 Codex 完成（具体修复思路见 `docs/p0a_baseline_snapshot.md` 第 6 节）。
- 既有 8001 服务只读核验通过：`doctor` 正常、`get_status` 正常、`stopped=false`；未运行含 `emergency_stop` 与审批门的既有冒烟脚本，以免误停现网服务。
- 本文件副本曾同步至 `<USER_DESKTOP>\opencode交接\HANDOFF.md`。
