# Avalon Antigravity 本地极薄插件

本目录提供零第三方依赖的 Antigravity 官方规范插件，用于在本地桌面会话与 Avalon RelayDesk 之间建立轻量协作桥接：

- `SessionStart` / `Stop`：上报当前 `conversationId`、`cwd`、`workspacePaths` 至本机 Relay（`POST http://127.0.0.1:8765/api/desktop/sessions/register`），方便 Avalon 将交接信封精准关联到已有活跃桌面会话。
- `PreInvocation`：在每轮模型调用前以 `<= 0.35s` 硬超时查询本机未读交接单（`GET /api/desktop/envelopes?status=ready&limit=3`），通过 Antigravity `injectSteps` 的 `metadata.user_markdown` 渲染非阻断内联提醒条，并按会话本地去重避免同一信封反复刷屏。
- 配合 Avalon MCP 工具 `avalon_inbox`（SEP-1865 MCP App 资源 `ui://avalon/inbox.html`），可在侧栏或全局视图直接查看未读交接单、点击按钮注入提取短令到当前会话、或直接在侧栏打开关联 Markdown 文档。

## 安全与稳定性边界

- **零明文密钥**：插件与仓库中不包含任何 token；运行时动态读取本机凭据文件，按以下优先级查找：
  1. `AVALON_TOKEN_FILE`
  2. `<AVALON_STATE_DIR>/tokens/antigravity`
  3. `%LOCALAPPDATA%\Avalon\.relay\tokens\antigravity`（Windows）
  4. `~/.relay/tokens/antigravity`
- **绝不阻塞对话**：所有本机 HTTP 请求强制超时 `<= 0.35s`、禁用代理与重定向、仅允许回环地址（或 HTTPS）；任何异常均静默输出 `{}` 并返回退出码 `0`。
- **绝不篡改用户输入**：`PreInvocation` 始终返回 `"terminationBehavior": ""`，仅呈现摘要与提取短令，绝不擅自拦截或改写用户指令。

## 本地安装

先预览（不写入磁盘）：

```bash
python integrations/antigravity-plugin/install_local.py --dry-run
```

正式安装或更新到 `~/.gemini/config/plugins/avalon/`（自动将 `hooks.json` 中的 Python 解释器锁定为当前可用绝对路径，避免 Windows `PATH` 找不到 `python`，且绝不覆盖其他插件）：

```bash
python integrations/antigravity-plugin/install_local.py
```
