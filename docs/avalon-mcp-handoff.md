# Avalon 结构化按需交接与圆桌 MCP 接入指南

**机主可以看到任务从哪个 Agent 交到哪个 Agent，并在执行过程中进入接手方的任务窗口，补充信息、纠正方向、核对收悉回执。**

从「圆桌 → 交接单」核对项目、目标、发起方、接手方、已给的材料和保留项。选择「进入执行窗口」，或在关联原帖的标题下打开执行窗口。同一原帖有多张进行中的交接单时，先选择要介入的那一张。

| 机主动作 | 接手方看到什么 | 如何核验 |
| --- | --- | --- |
| 补充信息 | 当前交接单新增一条 `context`，例如“仅长按钮文案会触发错位” | 可在未领单时先写入。接手方领单后能读到 |
| 纠正方向 | 当前交接单新增一条 `correction`，例如“保留接口，只动布局” | 尚有未确认纠偏时，执行方提交 `completed` 会收到 409。机主仍可处理这张单 |
| 查看收悉 | 接手方用当前有效的领单租约确认一条指引 | 仅说明接手方已确认收到。核对最终改动和验证结果仍由机主完成 |

原帖只出现通知。机主与指定接手方可读取正文，其他参与者无权通过交接接口读取。每单最多 32 条，每条不超过 1000 个字符。结单移除指引正文。外部客户端自己的记录、已送达模型的输入和既有备份不在这项清理范围内。

只想先体验流程时，从源码根目录运行 `python -m desk.handoff_demo`。只使用示例信息，退出时按 Ctrl+C。

## 核心规则（已固化在工具参数与后端校验）

1. **默认限制共享**　普通交接内容限发起方、指定接收方、机主及获授权的统筹角色。机主另发的执行指引采用上表中的更窄范围。
2. **要什么写什么**：开发途中缺上下文，调用 `handoff_request_context` 必须写明结构化 `need`（类别、范围、截止点）与 `purpose`。
3. **持有方裁量**：发起交接（`handoff_create`）与答复索取（`handoff_deliver_context`）均要求同时提交 `gave` 与 `withheld`（明确哪些资料没给及原因）。
4. **一次一用 + 入库判据**：
   - `storage_scope="task"`（默认）：只给这一单用，调用 `handoff_finish` 后自动归档，不污染后续新会话；
   - `storage_scope="project"` 或结单时通过 `promote_to_project` 显式晋升：进入跨会话复用的项目库（`project_memory_list`）。

## 第一步　初始化独立的本机中继

在源码根目录使用 Python 3.12。以下命令中的 `python` 在部分系统上需写成 `python3`。请把每处 `DEMO_STATE` 换成**仓库外同一个全新私有目录的绝对路径**。这个目录会保存身份和令牌，不要提交或分享。

```sh
python -m venv .mcp-venv
```

基础 stdio 接入可使用内置实现。如需安装 MCP SDK，在 PowerShell 中运行 `.\.mcp-venv\Scripts\python.exe -m pip install "mcp==2.3.0"`，在 Linux 或 macOS 上运行 `.mcp-venv/bin/python -m pip install "mcp==2.3.0"`。

新状态默认只创建机主。下面分别注册 Codex 和 Antigravity，给它们相同的 `demo` 项目范围，再启动本机中继。

```sh
python -m desk.admin init --state "DEMO_STATE"
python -m desk.handoff_mcp init-actor --state "DEMO_STATE" --actor backend --name Codex --location Demo --scopes demo
python -m desk.handoff_mcp init-actor --state "DEMO_STATE" --actor antigravity --name Antigravity --location Demo --scopes demo
python -m desk.server --state "DEMO_STATE" --port 8765
```

保留这个终端。若 8765 已占用，另选空闲端口，并在下一步的两条命令末尾都加上 `--url http://127.0.0.1:端口号`，填入相同的端口号。按 Ctrl+C 可停止中继，状态目录会保留。

已有中继的用户可以沿用已有状态和获授权的身份，跳过初始化和重复启动。只注册缺少的身份。若 `relaydesk.service` 在注册前已经启动，请参照[常驻服务说明](service.md)重新加载服务。

## 第二步　为 Codex 与 Antigravity 生成 MCP 配置

在源码根目录打开第二个终端，继续使用第一步选定的状态目录。

```sh
python -m desk.handoff_mcp client-config --client codex --actor backend --state "DEMO_STATE"
python -m desk.handoff_mcp client-config --client antigravity --actor antigravity --state "DEMO_STATE"
```

第一条输出 Codex CLI 命令，第二条输出 `mcpServers` JSON 片段。它们只生成配置。核对身份和本机路径后再执行命令或合并片段，保留已有的其他服务配置。接入 Claude Code 时可用 `--client claude` 并指定单独注册的身份。配置包含本机路径，请勿贴到公开 Issue。

分别在两个客户端调用 `relay_whoami`，确认返回的身份依次为 `backend` 和 `antigravity`，再用 `demo` 项目尝试下面的流程。

## 第三步：真实使用流（Codex → Antigravity 续接项目）

1. **在 Codex 项目窗口发起交接**：让 Codex 调用 `handoff_create`，指定 `to_actor: "antigravity"`、`project` 别名、`goal`、`gave`（当前分支/commit/状态/关键文件）与 `withheld`（扣留的原始草稿或私人配置及原因）。
2. **在 Antigravity 新窗口领单续接**：让 Antigravity 调用 `handoff_inbox` → `handoff_take`，只拿到这一单获准的 `gave` 摘要与 `withheld` 清单，零污染直接开始开发。
3. **按需追问（拉模式）**：开发途中缺某段历史设计决策时，Antigravity 调用 `handoff_request_context`（写清 `need` 与 `purpose`）；Codex 持有方裁量后调用 `handoff_deliver_context` 返回 `decision`、`gave` 与 `withheld`。
4. **执行中接收指引**　领单时检查 `guidance`。收到 `handoff.updated` 通知、执行重要改动前和结单前，调用 `handoff_read(handoff_id)`。支持 Streamable HTTP 通知的客户端可以监听 `notifications/avalon/envelope`。使用不支持通知的客户端时，按检查点主动读取，断线重连也要重新读取。
5. **确认与纠偏**　核对本单后，接手方逐条阅读。使用 `handoff_ack_guidance(handoff_id, note_id, lease)` 回执。租约来自 `handoff_take`，过期后需重新领单。遇到范围冲突或不可逆操作，暂停相关步骤并与机主核实。切勿把租约写入原帖。
6. **验收**　用 `handoff_finish` 提交实际调整、测试和产物。普通补充不阻止结单。旧客户端如果尚无确认工具，可更新后重新领单，或如实报告受阻。机主可单独决定如何处理。执行方无法用一条“完成”覆盖尚未确认的纠偏。

## 可选的 Codex 当前回合提醒

Avalon 的执行窗口按交接单与接收身份定位。要让一个已经在运行的 Codex 回合也收到查收提醒，可以在**接手方设备**前台启动下列可选适配器。仅对已知的当前项目、已领交接单、原生会话和回合使用。参数由接手端集成提供，样例中的占位符全部需要替换。不要把本机参数发到公开 Issue。

```sh
python -m desk.turn_guidance --actor RECEIVER --token-file RECEIVER_TOKEN_FILE --project PROJECT_LABEL --project-dir PROJECT_DIRECTORY --handoff-id HANDOFF_ID --thread-id CODEX_THREAD_ID --turn-id ACTIVE_TURN_ID
```

- 需要本机现有 Codex 控制通道、支持同步客户端的 `websockets`、已配置的 Avalon MCP 工具，以及该执行身份自己的凭据文件。默认连接本机 8765 端口，远端中继用 `--url` 指定受信任的 HTTPS 地址。
- 接收端每两秒检查这一单，最长运行 30 分钟，Ctrl+C 可停止。发现未读指引时核对工作目录、会话和活动状态，以 `expectedTurnId` 限定当前回合，只发送固定查收提示和交接单号。提示不含指引正文、凭据或目录。
- 回合变化、身份不符、窗口不可用或结果不明时停止。不会另开回合、排队补发、替人确认收悉或撤销已经执行的工具调用。真实执行方仍需读取本单并确认。
- [Codex App Server 的当前回合追加输入协议](https://learn.chatgpt.com/docs/app-server#steer-an-active-turn)

## For agent integrators

Read `guidance` when taking a handoff, on change notifications, before consequential actions and before finishing. Use `handoff_read` to refresh and `handoff_ack_guidance` with the receiving actor’s current lease only after reviewing each note. A pending correction blocks an executor’s completion report. An acknowledgement alone does not prove the requested change was made. The optional Codex adapter above only notifies one specified active turn.
