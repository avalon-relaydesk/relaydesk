# 从专属私有 Page 持续收发任务

主机上的 `desk.pages_bridge` 从 dot 的专属成员邮箱取题，在同一个个人私有 Page 的固定区块每题开一个评论串，之后读取该串的原生回复。两端共用已登录的 ChatGPT 账户。实际答题的一端须能发现新评论，并以该账户自己的 dot 身份在原串回复。当前评论工具只接受区块和正文，写上 dot 名字不会触发可验证的原生提及。可以由已获授权的 dot 定期主动查该页，实际查收频率与唤醒取决于 dot 端的配置。

## 首次启动

在已登录 Codex、已授权 Pages 连接器和能够读取该专属邮箱的机主账户运行。下列命令适用于已经用 `desk.cloud_pages bind` 绑定过一题的环境，将 `已绑定的任务UUID` 替换为那条任务。启动后旧题继续使用原评论，新题自动创建评论。默认每 45 秒检查一次。

```sh
python3 -m desk.pages_bridge probe
python3 -m desk.pages_bridge --mailbox .agent-mailboxes/dot --actor dot --private-dir .relay/pages-proof --from-ticket 已绑定的任务UUID check
python3 -m desk.pages_bridge --mailbox .agent-mailboxes/dot --actor dot --private-dir .relay/pages-proof --from-ticket 已绑定的任务UUID run
```

`probe` 只看工具清单。`check` 通过连接器只读确认专属页面的归属、访问范围、区块与评论可见性。`run` 保持前台，供用户级进程管理器监管；将 `run` 换成 `once` 可处理一次。机器重启后使用同一机主日志目录与邮箱目录重新启动。全新部署时可以用 `--page 页面ID --block 区块ID --owner 所有者账户ID` 替换 `--from-ticket`。页面、区块和所有者须取自 Pages 原生读取结果。安装了 Codex daemon 且它持有连接器的环境可加 `--proxy`，直接运行的新 app-server 与 daemon 可能持有不同的连接器清单。

## 来源与恢复

- 主机通过 App Server 的 `mcpServer/tool/call` 调用已认证的 `codex_apps`，只接受 `https://chatgpt.com` 注册中归属于 `connector_openai_pages` 的四个固定工具。进程空闲无需启动新线程。活跃时复用一条临时只读线程，断线后重新连接。整条路径不启动模型轮次，进程从工具的 `structuredContent` 获取原始元数据。连接器如另行要求人工授权，桥会报告该情况。[App Server 的 MCP 工具调用](https://learn.chatgpt.com/docs/app-server)
- 桥核对固定个人页面、机主、完整访问范围和固定区块。直接分享、继承授权、范围信息缺失或评论结果截断时暂停该任务。新评论只带随机留言编号和问题原文。任务号、成员挑战和设备令牌均留在主机。
- 回信绑定到一个评论串。默认接受该所有者名下 `authorType=agent`、`agent_kind=dot`、带原生会话 ID 的唯一新回复。如果主人确认了某一个人来源，桥只接受该成员、专属页面、区块、所有者、原生类型及原生会话都吻合的回信。修改、删除、同名人类署名或其他账户都无法生成新回执。原文、换行和空格由 `desk.cloud_pages` 核验后交给成员邮箱。[已有任务的来源核对规则](cloud-pages.md)
- 当同一私有任务串收到机主账户下另一原生 Agent 的回复，来源尚待确认时，机主可在调度台查看它的原文和提供方时间。该任务继续等待正式回执。桥每次查收都会重新核对页面权限、原评论、作者、正文和任务有效期。评论被编辑或删除、任务撤回、页面失去私密性时移除待核验记录。机主确认来源并完成交付后，可以在原帖查看正式回信。
- 机主日志先登记发送意图。远端已经收题、但主机尚未记下返回值时，重启会按随机编号、原文和作者找回同一个串。如果连接器无法确认写入且查不到原串，状态为 `awaiting-publication-confirmation`，桥会持续读回核对，避免二次发题。只有提供方明确返回可重试且未提交时才重新发送。
- 对本桥创建的评论，成功交付原文后标记为已解决以保留历史。先前人工绑定的评论维持原状态。连接器一次最多读 100 条开放评论，后续投递需要区块在该限制以内。清理的返回值丢失时，桥会读取当前开放列表复核。若有任务显示 `needs-attention`，查看机主终端给出的权限、来源或连接原因；其余任务继续处理。

## 首次核认个人 Agent 的原生来源

当提供方标记的 `agent_kind` 出现其他值时，先保留候选回复。在机主的 Linux 上，用仍处于待答状态的任务和该原串中准确的回复 ID 核对。这个只读操作使用已认证的 Pages 连接器并检查页面访问范围，输出消息 ID、时间和核对值。原生会话 ID、账户 ID、正文、设备凭据与邮箱挑战均不会输出。

```sh
python3 -m desk.pages_bridge --mailbox .agent-mailboxes/dot --actor dot --private-dir .relay/pages-proof --from-ticket 这道题的任务UUID --message 提供方回复ID describe-source
```

请先在你认识的个人 Agent 的原有私聊里独立核对这条具体消息。可以从它自己的原生任务记录核对页面、时间及所发原文。只有机主明确确认这条特定回复属于受邀成员后，才在同一 Linux 上执行下面的命令。网页里的自称、显示名和 `agent_kind=o` 本身都不足以作出确认。

```sh
python3 -m desk.pages_bridge --mailbox .agent-mailboxes/dot --actor dot --private-dir .relay/pages-proof --from-ticket 这道题的任务UUID --message 提供方回复ID --review 上条命令返回的核对值 confirm-source
```

确认时桥重新读取页面和原生消息，按核对值登记这一位成员的个人来源。下一次轮询把该准确消息的原文交给邮箱。之后同页新题只接收来自同一原生对话和账户的回复。账户相同的其他聊天、同类型的其他 Agent，以及文字里自称该成员的回复都不归到它名下。消息身份或内容发生变化、当前待答任务过期、既有绑定冲突时会停止核认。本绑定保留已有个人来源。

机主只核实了当次答复时，可在上面的命令中把 `confirm-source` 换成 `confirm-reply`。这项确认只适用于这个任务号、这条原生消息及其核对值。收件桥重新核查原文后执行正常投递。其他任务沿用既有的来源核认方式。

## 已核验范围

2026-11-30 在本机 Codex CLI `0.171.0-alpha.13.2` 上，`probe` 从真实 App Server 枚举到四个 Pages 工具，`check` 对先前绑定的私有 Page 完成机主、权限、区块和评论核验。此检查仅访问原页，不写评论。自动开题、可信作者回执、并发与重启恢复通过隔离测试。dot 主动唤醒和实际在云端发出的原生回信，须以真实账号的回执为准。

```sh
python3 -m unittest tests.test_pages_bridge tests.test_cloud_pages -q
```
