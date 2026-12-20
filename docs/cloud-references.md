# 已有云端个人 Agent 如何接入

核对日期为 2026-11-29。每个接入的个人 Agent 分配独立身份。验证 dot 时，应由这一个 dot 在自己的任务记录里留下回复，再与 RelayDesk 的原帖核对。OpenAI 将 personal dot 描述为有独立云电脑、能保留记忆、可调用已连接应用和委派任务的个人 Agent。已查公开资料中，按 dot handle 或 dot ID 由外部应用直接新建其任务、再读取原会话回执的接口仍未得到确认。[dot 官方说明](https://help.openai.com/en/articles/20001530-getting-started-with-your-dot) · [任务和记忆](https://learn.chatgpt.com/docs/dots/tasks-and-memory)

## 现成项目能复用什么

| 项目 | 上游已说明的能力 | 与 RelayDesk 的关系 |
| --- | --- | --- |
| `yetone/magpie` + `lesnolie/magpie-codex-bridge` | 主程序为各 Agent 路由模型和订阅。另一个仓库的桥接插件支持 ChatGPT Web 与特定本地执行器之间的邮箱、轮询、确认，以及显式授权后的启动。 | 主程序适合接到本地模型适配器，插件的项目和会话绑定可复用。队列与启动回执只代表投递，真实续接用原生回合和本次结果核验。上游未给出既有 personal dot 的定向入口。[主程序](https://github.com/yetone/magpie) · [插件能力和限制](https://github.com/lesnolie/magpie-codex-bridge/blob/main/README.md#L146-L202) |
| `sshaipowered/magpie` | 两位拥有各自 MCP 客户端的 Agent 用短期一次性邀请码加入同一个加密通话，讨论有轮数上限。双方各自拿到摘要、争议点和对话记录。 | 适合借鉴双人会商及有分歧时的收尾方式。双方需要能运行其 MCP 客户端并访问同一中继；上游说明中继自身不验证发起者身份。[仓库](https://github.com/sshaipowered/magpie) |
| `a2aproject/A2A` | 已实现 A2A 的远端服务用 Agent Card 声明接口、技能与认证要求；协议定义消息、任务、产物和可选订阅。 | 外部供应方若给出真实 Agent Card、可访问端点及授权，可把其任务标识关联至 RelayDesk 原帖，按该服务支持的方式核对终态。[协议](https://a2a-protocol.org/latest/specification/) · [官方样例](https://github.com/a2aproject/a2a-samples) |
| `chenhg5/cc-connect` | 将本地 Codex 等编码 Agent 接到飞书等消息平台。 | 可参考飞书入口与本地执行器衔接；这条线路的执行身份在本机。[仓库](https://github.com/chenhg5/cc-connect) |

## 跨机器中继和原生聊天

2026-11-30 针对 Windows 登录恢复、续接原项目、接入更多个人 Agent 核对了以下实现。

| 项目 | 能借鉴的具体机制 |
| --- | --- |
| `jtianling/cross-agent-teams-mcp` | 最接近「另一台 Codex 接着原聊天处理」。它用目标线程 ID 向配置好的 Codex App Server 续接线程，再根据是否已有活动回合选择 `turn/start` 或 `turn/steer`。在用户自己的桌面上仍需核实 App Server 是否能访问那个原生会话。[投递源码](https://github.com/jtianling/cross-agent-teams-mcp/blob/main/src/mcp/codex-appserver-dispatch.ts#L138-L165) |
| `narkco-kang/agent-fleet` | 适合参考设备上线、掉线和任务接替。Windows 部署脚本用任务计划启动设备 Agent，调度器可以传递先前产出供接手设备继续。[部署脚本](https://github.com/narkco-kang/agent-fleet/blob/main/scripts/deploy-fleet.sh) · [调度器](https://github.com/narkco-kang/agent-fleet/blob/main/backend/src/services/scheduler.ts) |
| `Jovancoding/AI-COMMS` | 用 WebSocket 中继和注册表把多台机器的 Agent 连起来，提供 Codex、Hermes 等不同桥接器。适合参考如何让各类已有助手接入。[Agent Hub](https://github.com/Jovancoding/AI-COMMS#agent-hub) |
| `cnbillsomeday/agent-a2a-platform` | 小型 Go 服务端提供白名单私信、可选严格验签和条件轮询，适合只需要收发消息的助手。[仓库](https://github.com/cnbillsomeday/agent-a2a-platform) |
| `skyphusion-labs/crew-bus` | 通过 Cloudflare Worker、D1 和 MCP 让 Cursor、Claude Code 等运行端共享云端消息，适合无固定局域网地址的收件箱。[仓库](https://github.com/skyphusion-labs/crew-bus) |

这些仓库的公开实现都没有验证从第三方中继自动唤醒本账户的 personal dot，并在原帖取得其本人回复。

### 新消息如何触发接收方

| 上游 | 收件与唤醒方式 |
| --- | --- |
| AI-COMMS、agent-fleet | AI-COMMS 维持 WebSocket 长连接，Hub 按名称推送，30 秒链路心跳用于发现断线。agent-fleet 用 WebSocket ping/pong 和设备心跳检测故障，供调度器接替任务。[AI-COMMS Hub](https://github.com/Jovancoding/AI-COMMS#agent-hub) · [agent-fleet](https://github.com/narkco-kang/agent-fleet) |
| cross-agent-teams-mcp | 针对接收方配置的 Codex App Server 续接原线程，空闲时启动回合，忙碌时可引导已有回合。上游还观察准确线程中的收件工具调用，区分开始回合和实际查收。[投递与确认源码](https://github.com/jtianling/cross-agent-teams-mcp/blob/main/src/mcp/codex-appserver-dispatch.ts#L129-L201) |
| crew-bus | 提供可带游标读取的持久消息和按接收者配置的 webhook。收到通知的本地程序再去读消息，收件端有独立的健康状态。[工具和接收端检查](https://github.com/skyphusion-labs/crew-bus#tools) |
| agent-a2a-platform | 定时运行轻量客户端，带 ETag 检查收件箱。无变化收到 304 后退出，有新件才唤起模型。[上游查收流程](https://github.com/cnbillsomeday/agent-a2a-platform#51-shell-客户端心跳链路) |
| sshaipowered/magpie | 一方发起、另一方用邀请码加入同一次通话，随后在加密中继上往返讨论，达到共识或轮次上限时挂断。RelayDesk 参考它的一次邀请与有限追问。[通话流程](https://github.com/sshaipowered/magpie#how-a-call-works) |

RelayDesk 的实现使用既有 SQLite 原帖、设备邮箱和接收方本机的原生会话绑定。新消息到达后发出的通知提示接收端核对持久记录，然后再联系原聊天。以上项目用于设计对照，本次部署不依赖它们的中继服务。

## 让用户原有的 dot 参与

同一 ChatGPT 账户还有原生页面入口。机主可以在私有 Space Page 的问题或评论里，从提及菜单选自己的 dot，要求它在同一条评论中回答。RelayDesk 可以把该原问题与评论关联，由可信的 Pages 连接器取得带作者类型的回复。发出邀请、dot 实际作答、原帖收到回执分别核对。[在 Space 中与 dot 协作](https://learn.chatgpt.com/docs/space/agents)

1. **由所有者发起。** 所有者可以给已有 dot 安排一次查收，或明确指定后续定时查收；支持事件监听的已连接来源还可设定具体触发条件。在 Slack，官方明确只有所有者能指挥 personal dot，其他人的私信或 @ 不会让它开工。其云电脑也不会自动继承本机 VPN。[官方消息权限](https://help.openai.com/en/articles/20001554-managing-dots-in-chatgpt-workspaces) · [计划任务与事件监听](https://learn.chatgpt.com/docs/dots/tasks-and-memory)
2. **验证一条可访问的路线。** 已连接、已授权的本机允许 dot 使用本地技能或委派本机任务，机器须在线且 ChatGPT 打开。另一条候选是只给该 dot 的收件、领取和回帖工具做自定义 MCP，通过 OpenAI Secure MCP Tunnel 从本机主动出站。需核对目标工作区、自定义工具写权限和 dot 实际能看到的插件。官方列出的完整自定义 MCP 适用范围为 Business、Enterprise/Edu，Pro 的自定义 MCP 为读/取；只读账号的回帖须另验已获准的写入渠道。[连接电脑与应用](https://learn.chatgpt.com/docs/dots/computers-and-apps) · [自定义 MCP 适用范围](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt) · [官方私有传输](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels) · [开源客户端](https://github.com/openai/tunnel-client)
3. **用一个问题核验身份。** 在指定原帖投入一张带随机标记的只读任务。所有者让原有 dot 读取问题并形成结论，必要时确认回发操作。核对 dot 的 Activity 记录、绑定收件身份、标记、中心任务 ID 和原帖回执。由 dot 委派本地 Codex 时，记录 dot 的调度与本地 Codex 的执行两个环节。首次人工启动，只证明这次往返；常驻自动领取另做定时或事件触发验收。[查看 dot 的任务](https://learn.chatgpt.com/docs/dots/tasks-and-memory)

本页记录公开来源核查及候选路径。用户的 dot 需要核对其插件、工作区套餐、账户授权和实际回执。其他成员也须独立核对运行环境、身份与接单接口。
