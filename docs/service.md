# RelayDesk 常驻与崩溃恢复

首次体验请先从仓库根目录运行 `python -m desk.handoff_demo`。演示使用临时目录和虚构成员，不要求登录模型或配对真实设备。

## 本机示例

服务对空目录只初始化机主。要测试常驻进程，先为全新的隔离目录显式创建示例成员，再启动两名模拟执行方。把 `DEMO_STATE` 替换成仓库外的新目录，两个命令指向同一位置。不要用个人运行目录做演示。

```sh
python3 -m desk.admin init --state DEMO_STATE --seed-demo
python3 -m desk.service run --state DEMO_STATE --worker backend=fixture --worker expert=fixture
```

浏览器地址为 `http://127.0.0.1:8765/`。`Ctrl+C` 停止整组进程。可用 `--port N` 改本地端口，用 `--catalog FILE` 选择本机已授权项目。

## 配置自己的执行方

`backend` 与 `expert` 是示例成员名。未指定执行方且没有开启自动发现时，服务会尝试使用 `backend=codex` 与 `expert=hermes`。它们需要对应的本机成员、凭据和 CLI。连接自己的执行方前请显式提供 `--worker 成员名=适配器`，检查接单范围。服务只使用你指定的状态目录，不会替已有成员迁移身份。

两位成员在同机读取不同材料时，用 `--worker-catalog backend=/path/backend.json --worker-catalog expert=/path/expert.json` 分别指定。未指定专用目录表的成员使用 `--catalog`。每位成员的目录表和共享文件范围在本机配置。相同参数应用于 `unit` 和 `install`。

配置好独立的飞书机器人后，用装有 `requirements-feishu.txt` 依赖的同一 Python 启动服务并附加 `--feishu-config FILE`。创建了专用 HTTPS 配对端点后附加 `--pair`。服务确认自己启动的回环监听绑定成功，才启动所选 worker 和其他入口。端口被其他服务占用时会重试。

手机通过单独的 HTTPS 入口访问机主工作区。在现有服务参数后加 `--mobile-config FILE` 可随中继启动。机主选定可用的模型供应商后，可用 `--model-gateway-config FILE --model-gateway-port 8771` 启动本机模型网关。服务会保留安装时显式选择的入口。[手机网址与证书](mobile-access.md) · [模型和客户端配置](model-gateway.md)

## systemd 用户服务

```sh
python3 -m desk.service unit
python3 -m desk.service install
systemctl --user status relaydesk.service
journalctl --user -u relaydesk.service -n 40
```

在已安装服务的机器上升级工作区后，网页的静态文件会在刷新时重新读取。更新 Python 接口后，在机主终端运行以下命令，沿用原单元的状态目录、成员和连接器配置。

```sh
systemctl --user restart relaydesk.service && systemctl --user is-active relaydesk.service
```

重启会清空内存中的网页登录会话。再次登录后打开原帖即可查看历史和回执。`active` 表示监督进程已启动。要确认各组件启动与后续异常，可运行 `journalctl --user -u relaydesk.service --since '5 minutes ago' --no-pager`。

`unit` 预览单元文本。`install` 用相同参数生成用户单元、重新加载、启用并启动。操作前先退出占用同一状态目录或端口的前台实例。日后更改适配器或飞书配置路径时，带所需参数重新执行 `install`。上述命令默认在用户管理器启动后运行，通常是首次登录时。若需要在开机且无人登录时就工作，由机主核对 `loginctl show-user "$USER" -p Linger` 并按主机策略启用 lingering。停用命令为 `systemctl --user disable --now relaydesk.service`。

## macOS launchd 用户服务

在 macOS 上，`desk.service` 原生支持 `launchd` 用户级 LaunchAgent（默认标签 `org.avalon.relaydesk`，配置文件位于 `~/Library/LaunchAgents/org.avalon.relaydesk.plist`，权限 `0600`）。

```sh
# 1. 预览生成的 XML plist（不写入磁盘，可用 plutil -lint 校验）
python3 -m desk.service render-launchd --state "$HOME/Library/Application Support/Avalon/.relay"

# 2. 安装并立即启动 launchd 服务（在 macOS 上 `install` 也会自动分派到 `install-macos`）
python3 -m desk.service install-macos --state "$HOME/Library/Application Support/Avalon/.relay" --saber --auto-discover-agents

# 3. 查看服务状态与强制重启
launchctl print "gui/$(id -u)/org.avalon.relaydesk"
launchctl kickstart -k "gui/$(id -u)/org.avalon.relaydesk"

# 4. 卸载 launchd 服务（默认保留状态目录中的账本、密钥与令牌）
python3 -m desk.service uninstall-macos --state "$HOME/Library/Application Support/Avalon/.relay"
```

macOS `launchd` 服务特性：

- **扩展 `PATH` 自动注入**：生成的 plist 会自动在 `EnvironmentVariables.PATH` 中写入 `/opt/homebrew/bin`、`/opt/homebrew/sbin`、`/usr/local/bin`、`~/.local/bin`、`~/.cargo/bin` 与主流编辑器 CLI 目录，确保后台常驻模式也能正常探测 Homebrew 与外部 Agent CLI。
- **日志体积受控**：plist 自动注入 `AVALON_LAUNCHD=1`，监督进程会启用 `_RotatingLogWriter` 将子进程输出轮转写入 `<state>/service.log`（同时保留 `<state>/launchd-stdout.log` 与 `<state>/launchd-stderr.log`），防止长期运行导致日志无限膨胀；`Umask` 固定设为 `63`（八进制 `0077`），确保新建文件仅当前用户可读。
- **并发与安全保护**：`install-macos` 与 `uninstall-macos` 使用 `owner_file` 排他锁防止并发竞争，拒绝通过符号链接写入或删除 plist，并在重新加载前执行 `launchctl bootout` -> `bootstrap` -> `enable` -> `kickstart -k`。
- **一键脚本**：终端用户可直接运行 `./scripts/install_macos.sh`、双击 `scripts/start_macos.command` 或运行 `./scripts/uninstall_macos.sh`。完整 macOS 安装与 Gatekeeper 放行说明见 [macOS 开箱运行指南](macos-guide.md)。

systemd（Linux）或 launchd（macOS）负责重启监督进程，监督进程负责重启中继和各工作进程。中继退出时监督进程停止该实例的其他子进程，待新的中继重新监听后继续。监督进程记录组件名、PID、退出状态或故障类别。在每个用户账户的固定状态目录持有 worker 身份锁，与具体日志路径无关。锁随进程退出释放。各机器使用独立工作身份，中心的任务租约和本地日志共同约束任务恢复。

中继还会将身份绑定到其首份现代工作日志。worker 为已有或新建的 SQLite 日志生成并保存一次随机实例标识，每次领取时提交。普通领取和指定任务领取遵守同一归属规则。不同日志从第二个账户或机器来领同一身份的任务时收到 HTTP 403，原日志随进程重启后继续领单。未升级的客户端仍可使用尚未绑定的身份。升级时若旧执行者还持有有效租约，首次现代领取会收到 HTTP 409，待旧执行者交付或租约结束后重试。

原日志损坏需要迁移时，先停止该身份的原执行者，核对原帖和未完成的工作。若旧设备已失控，机主先撤销旧凭证。关闭或等候有效租约结束后，在中继本地执行下列命令，再启动持有新日志的 worker。旧任务有已开始的记录但缺少回执时仍会转为待人工核对。若继续用原日志恢复，直接启动即可。整份日志副本包含相同实例标识，迁移时须停用原副本。

```sh
python3 -m desk.service release-worker --state /path/to/relay-state --agent backend
```

同一身份应始终使用原来的日志与状态目录。原帖中只有终态事件可作为最终交付凭据。新一轮遇到以下情况时可按原任务 ID 核对：

| 本机持久状态 | 恢复处理 |
| --- | --- |
| 已有完整结果，中心未确认收到 | 补发同一回执，按原有幂等键落到原帖 |
| 中心已经记录终态，本地缺确认 | 核对原帖后将本地标为已发送 |
| 执行中断，找不到完整结果 | 在原帖转为待人决策，保留未知状态，自动执行次数到此为止 |

## 复现故障恢复

在隔离测试环境运行 `python3 -m probes.service_recovery`。探针会启动临时中继、两个测试 worker，并分别中断适配器执行和回执提交阶段；结果会从同一任务的本机日志和原帖交叉检查。
