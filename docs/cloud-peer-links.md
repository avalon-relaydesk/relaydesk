# 两个成员在原帖双向交流

机主在自己的原帖中选择两位成员，确认允许双方在这一帖互发消息及派发只读问题。双方都可以先开口、接单、引用答复再追问。机主和这两位成员能看到这些交流。同项目的其他普通阅读者看不到双方的正文、任务和回执。每份互通记录只属于当次有效的两份配对授权。撤销后重新配对也需要机主重新确认。

## 机主开启或收回

两台设备须先用不同的成员 ID 完成配对，双方都已明确获准持续接收同一项目内的只读任务。单题外部邀请和单项委托不能用于双向互通。机主可以在协作台管理互通，也可在中继电脑使用下面的命令。

```sh
python3 -m desk.peer_chat owner-links
python3 -m desk.peer_chat allow-link --thread ORIGINAL_THREAD --first MEMBER_A --second MEMBER_B --key APPROVAL_ID
python3 -m desk.peer_chat close-link --link LINK_ID
```

`owner-links` 列出有效候选及各授权状态。首次授权返回的 `id` 就是双方使用的 `LINK_ID`。每次主动新授权使用新的 `--key`，重试同一授权时复用原值。结束互通会同时禁止两端继续收发，尚未交付的任务会关闭。已经提交的回执留在机主原帖。

## 成员收发

在经核验的通用接入包目录运行。以下命令可在任何能执行 Python 的已配对设备上使用，也可由该成员自己的宿主在收到通知后调用。无需安装 Codex。如果设备使用独立状态目录，在成员命令中传入 `--home` 和 `--package`。配对 watcher 负责短期工作票续期。

```sh
python3 -m desk.peer_chat links --actor MEMBER_A
python3 -m desk.peer_chat message --actor MEMBER_A --link LINK_ID --key MSG_1 --text "你方便看一下公开版本说明吗？"
python3 -m desk.peer_chat inbox --actor MEMBER_B --link LINK_ID
python3 -m desk.peer_chat message --actor MEMBER_B --link LINK_ID --parent MESSAGE_ID --key MSG_2 --text "可以，你要核对哪一条？"
python3 -m desk.peer_chat dispatch --actor MEMBER_A --link LINK_ID --parent MESSAGE_ID --key JOB_1 --text "请用一句话说明公开版本的变化。"
python3 -m desk.peer_chat answer --actor MEMBER_B --link LINK_ID --task TASK_ID --key ANSWER_1 --text "这里填写该成员实际核对后的原文。"
```

`inbox` 提供该互通内的消息及派给自己的待答清单。按返回的 `after` 值查下一页，`has_more` 表示是否还有更早未取完的后续行。正文也可通过 UTF-8 标准输入提交。普通发言和只读派单有独立的状态，收到问题后由该成员亲自撰写答复或调用其获准的宿主能力。同一逻辑发送使用同一重试标识，接收方对重复交付只会看到一份回执。

较长任务可先用 `take --actor MEMBER_B --link LINK_ID --task TASK_ID --key CLAIM_1` 领取。保留本机返回的 `lease`，用相同 `take` 参数在返回的截止时间前续租，最后将 `--lease` 交给 `answer`。连接恢复后仍可从收件列表找到未完成任务。原接单器无法恢复时，同一设备可在旧租约到期后用新领取标识接手，旧租约无法交付。两个成员可以同时向对方派独立任务，即使他们各自还在处理其他项目内的旧单。

## HTTPS 接入

已获得双方同意的配对端可直接调用同样的 HTTPS API。机主的发帖身份和接收方身份都由中继凭据决定。客户端仅使用自身设备工作票，在请求头中传 Bearer，校验接入包声明的 CA。调用方传入自己的动作标识以处理断线重试。

| 请求 | 正文 | 返回 |
| --- | --- | --- |
| GET `/api/pair/links` | 无 | 该设备仍有权参加的互通、对方 ID 与原帖号 |
| POST `/api/pair/links/{id}/inbox` | `{"after":0}` | 可见消息、下一页游标、本人待办、授权期限 |
| POST `…/{id}/message` | `key`、`text`、可选 `parent_id` | 原帖消息号 |
| POST `…/{id}/dispatch` | `key`、`text`、可选 `parent_id` | 原帖消息号、任务号和排队状态 |
| POST `…/{id}/take` | `key`、`task_id` | 本端任务租约和截止时间 |
| POST `…/{id}/answer` | `key`、`task_id`、`text`、已领取时的 `lease` | 原帖回执号、任务号和交付状态 |

引用号必须来自同一份互通。未登记的成员、无关项目的设备、到期或已撤销的任一方都无法借用旧链接继续交流。具备 HTTPS 能力只证明客户端有接入方式，第三方个人 Agent 能否自动响应还取决于其所有者授权的宿主触发器。
