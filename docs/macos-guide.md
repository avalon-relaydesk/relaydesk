# 在 macOS 上评审 Avalon 源码

本候选版本交付源码。这里没有发布签名安装包或提供下载地址。请从已确认的项目仓库或维护者提供的源码归档进入包含 `README.md` 的根目录。请勿根据项目名称猜测仓库归属。

## 临时运行

使用 Python 3.12，在终端进入解压后的 `RelayDesk` 目录，运行 `python3 -m desk.handoff_demo`。按提示在第二个终端生成临时口令。演示只使用合成任务，按 Ctrl+C 退出。不要将口令贴入反馈。

## 使用本地工作台

启动常驻服务之前，请查看脚本对状态目录、端口和自启动项目的影响。已有工作目录应先做本机备份。启用外部模型、外部 Agent 或插件前请确认数据去向。下列安装与构建步骤需在对应的 Mac 设备上复验。

### Finder 双击直接启动（最省心）

在 Finder 中打开仓库的 `scripts/` 目录，直接双击 **`start_macos.command`**（也可在终端运行 `./scripts/start_macos.command`）：

- 自动定位仓库目录并初始化 `.venv` 虚拟环境；
- 自动检查 `:8765` 是否已在运行，未运行时后台拉起服务；
- 轮询 `http://127.0.0.1:8765/healthz` 确认返回 HTTP 200；
- 自动调用浏览器打开 `http://127.0.0.1:8765/`，并提示本机机主登录口令文件路径。

> 若 Finder 提示无执行权限，在终端执行一次 `chmod +x scripts/start_macos.command scripts/*.sh` 即可。

### 一键安装开机自启 `launchd` 常驻服务

```bash
./scripts/install_macos.sh
```

脚本会自动完成：
1. 探测 Homebrew / 系统中的 Python 3.11+；
2. 创建 `.venv` 并安装 `requirements-binding.txt` 与 `websockets`；
3. 初始化私密状态目录 `~/Library/Application Support/Avalon/.relay`（可用 `--state DIR` 自定义）；
4. 注册并拉起 macOS `launchd` 用户服务 `org.avalon.relaydesk`（加 `--no-launchd` 可仅初始化并执行一次 `/healthz` 冒烟验证）；
5. 轮询 `/healthz` 返回 HTTP 200 并打印访问地址与本机登录口令路径。

常用安装选项：

```bash
# 同时安装端侧 ONNX 隐私脱敏运行时（Apple Silicon 推荐）
./scripts/install_macos.sh --with-onnx

# 仅初始化环境与冒烟校验，不注册开机自启 launchd
./scripts/install_macos.sh --no-launchd

# 卸载 launchd 服务（默认保留 ~/Library/Application Support/Avalon/.relay 中的账本与密钥）
./scripts/uninstall_macos.sh

# 如需连同本机状态数据一并清空（不可恢复）：
./scripts/uninstall_macos.sh --purge-data
```

### 获取首次登录口令

Avalon 的 Web 登录口令保存在本机 `0600` 权限文件中，脚本不会直接将明文打印到日志。在终端查看或一键复制到剪贴板：

```bash
# 复制到 macOS 剪贴板（推荐，直接回浏览器 Cmd+V 粘贴）
tr -d '\r\n' < "$HOME/Library/Application Support/Avalon/.relay/tokens/owner" | pbcopy

# 或在终端查看
cat "$HOME/Library/Application Support/Avalon/.relay/tokens/owner"
```

---

## 本地模型网关、外部 Agent 接入与端侧脱敏

### 1. 本地模型网关启停

登录 `http://127.0.0.1:8765/` 后进入左侧 **「模型网关」** 视图：

1. 点击 **一键初始化** 生成本地网关配置与主密钥（主密钥仅显示一次，请妥善保存）；
2. 添加至少一个上游模型供应商（支持 OpenAI `/v1`、Anthropic 原生 `/v1/messages`、Gemini `/v1beta` 三协议及多上游故障转移）；
3. 点击 **启动网关**（默认监听 `127.0.0.1:8771`），可在 **「密钥与权限」** 为不同外部 Agent 签发独立的限流/日预算 `avk_*` 密钥；
4. 在 **「接入片段」** 切换至 **macOS / Linux (`zsh`/`bash`)**，所有环境变量片段均已带 `export ` 前缀，粘贴到终端即可立即生效。

也可以在命令行生成对应客户端片段：

```bash
.venv/bin/python3 -m desk.model_config print --client openai --model smart-pool --port 8771
.venv/bin/python3 -m desk.model_config print --client gemini --model smart-pool --port 8771
```

更多模型网关细节见 [模型和客户端配置](model-gateway.md)。

### 2. 外部 Agent 探测与一键同步（macOS 路径速查）

Avalon 在 macOS 下已自动注入 Homebrew（`/opt/homebrew/bin`、`/usr/local/bin`）、用户目录（`~/.local/bin`、`~/.cargo/bin`、`~/.npm-global/bin`、`~/.bun/bin`）及应用内嵌 CLI 路径——即使从 `.app` 或 `launchd` 后台启动，也能正常探测外部 Agent CLI 与 `.app` 桌面端。

进入 **「Agent 生态」** 视图即可查看检出状态，并在预览 diff 后执行原子备份同步（自动生成 `.avalon-backup`，随时无损一键回滚）：

| 外部 Agent | macOS 默认配置文件路径 | 应用包探测路径 | 同步方式 |
| --- | --- | --- | --- |
| **Claude Code** | `~/.claude/settings.json` / `~/.claude.json` | CLI (`claude`) | MCP + Anthropic 网关一键原子同步 |
| **Codex CLI** | `~/.codex/config.toml` | CLI (`codex`) | MCP + OpenAI Responses 网关一键原子同步 |
| **Cursor** | `~/.cursor/mcp.json`（备选 `~/Library/Application Support/Cursor/User/mcp.json`） | `/Applications/Cursor.app` | MCP 原子同步 + 模型网关 IDE 设置指引 |
| **VS Code Cline** | `~/Library/Application Support/Code/User/globalStorage/saoudrizwan.claude-dev/settings/cline_mcp_settings.json` | VS Code 全局存储目录 | MCP 原子同步 + 模型网关 IDE 设置指引 |
| **VS Code Roo Code** | `~/Library/Application Support/Code/User/globalStorage/rooveterinaryinc.roo-cline/settings/mcp_settings.json` | VS Code 全局存储目录 | MCP 原子同步 + 模型网关 IDE 设置指引 |
| **Claude Desktop** | `~/Library/Application Support/Claude/claude_desktop_config.json` | `/Applications/Claude.app` | MCP 原子同步 |
| **Antigravity** | `~/.gemini/config/mcp_config.json`（备选 `~/.gemini/antigravity/mcp_config.json`） | `/Applications/Antigravity.app` / `~/Library/Application Support/Antigravity` | MCP 原子同步 + Gemini 环境变量片段 |
| **Windsurf / Trae / Kiro / Goose** | `~/.codeium/windsurf/mcp_config.json`、`~/Library/Application Support/{Windsurf,Trae,Kiro}/User/mcp.json`、`~/Library/Application Support/Block/goose/config/config.yaml` | `/Applications/{Windsurf,Trae,Kiro,Goose}.app` | MCP 原子同步（Goose 同时支持网关同步） |

> 在终端执行 MCP 接入命令前，请先导出当前 Agent 令牌，例如：`export RELAYDESK_ACTOR_TOKEN="$(cat "$HOME/Library/Application Support/Avalon/.relay/tokens/owner")"`。未设置时命令会主动提示错误而不会静默写入空令牌。

### 3. 端侧隐私脱敏（L1 规则 + L2 ONNX）

本地模型网关内置两层隐私脱敏（可在 Web **「模型网关 -> 隐私脱敏」** 开关）：

- **L1 确定性规则引擎**：纯 Python 实现，覆盖手机号、身份证、邮箱、银行卡、API 密钥、私网 IP、本机路径等，**Apple Silicon 与 Intel Mac 均开箱即用、零额外依赖**。
- **L2 端侧 ONNX 语义实体识别（可选）**：
  - **Apple Silicon（M1–M4 `arm64`）**：原生支持 `onnxruntime` + `tokenizers` + `numpy`（默认使用稳定的 `CPUExecutionProvider` 以避免 CoreML 动态维度 INT8 异常）。可通过 `./scripts/install_macos.sh --with-onnx` 或在 `.venv` 中执行以下命令安装后，在 Web 控制台下载并启用端侧模型：
    ```bash
    .venv/bin/python3 -m pip install onnxruntime tokenizers numpy
    .venv/bin/python3 desk/privacy_onnx_worker.py --self-check
    ```
  - **Intel Mac（`x86_64`）限制说明**：上游 `onnxruntime >= 1.20` 已停止提供 macOS `x86_64` 预编译轮子（注：核心依赖 `requirements-binding.txt` 已自动为 Intel Mac 锁定带预编译轮子的 `cryptography<49`，无需本机编译 Rust）。Intel Mac 用户端侧脱敏有以下两种方案：
    1. 在 Python 3.11 / 3.12 环境中显式安装最后一版 Intel 轮子：`.venv/bin/python3 -m pip install "onnxruntime<1.20" tokenizers numpy`；
    2. 或直接使用零依赖的 **L1 规则脱敏**，并按需接入本机 **Ollama** 作为 L2 语义脱敏后端。
  - **SSL 证书提示**：若使用 Python.org 官方 macOS 安装包且下载模型时出现 `CERTIFICATE_VERIFY_FAILED`，请运行 `/Applications/Python 3.12/Install Certificates.command` 或安装 `certifi`（`.venv/bin/python3 -m pip install certifi`）。

---

## 本地自行打包 macOS `.app` 与 `.dmg`（开发者可选）

如需在本机 Mac 上重新编译打包 Tauri v2 桌面端：

```bash
# 前提：已安装 Rust (rustup)、Node.js 20+、Python 3 + Pillow
./scripts/build_macos_app.sh

# 如需指定目标架构（默认自动匹配本机 arm64 / x86_64）：
./scripts/build_macos_app.sh --target aarch64-apple-darwin
```

产物位于 `desktop/src-tauri/target/<target>/release/bundle/` 下的 `macos/Avalon.app` 与 `dmg/*.dmg`。

---

## 常见问题排查

- **检查服务是否在运行**：
  ```bash
  curl -i http://127.0.0.1:8765/healthz
  launchctl print "gui/$(id -u)/org.avalon.relaydesk"
  ```
- **重启 / 停止 `launchd` 服务**：
  ```bash
  launchctl kickstart -k "gui/$(id -u)/org.avalon.relaydesk"
  launchctl bootout "gui/$(id -u)/org.avalon.relaydesk"
  ```
- **查看运行日志**：
  - 监督与业务轮转日志：`~/Library/Application Support/Avalon/.relay/service.log`
  - `launchd` 标准输出/错误：`~/Library/Application Support/Avalon/.relay/launchd-stderr.log`
  - 双击脚本启动日志：`~/Library/Application Support/Avalon/.relay/start-macos.log`
- **端口 8765 被占用**：运行 `lsof -nP -iTCP:8765 -sTCP:LISTEN` 查看占用进程，或启动时通过 `--port 8766` 指定空闲端口。

更多后台常驻管理详见 [服务常驻与崩溃恢复](service.md)。
