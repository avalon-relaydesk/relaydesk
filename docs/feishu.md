# 在飞书里派单和会商

RelayDesk 使用一个专用的企业自建应用。机主在指定群 @ 这个机器人，或者在已绑定的单聊里发文字，就能在中心开帖派单。机器人在原消息下发一张卡，随后在这张卡上更新接单、会商进度、审批和最终结论。回到同一飞书话题继续派单会沿用同一个中心帖子。开启群入口意味着群内其他成员也能看到回传的结论，请选择合适的群。

## 首次配置

1. 由机主或租户管理员在飞书开放平台「开发者后台 → 创建企业自建应用」新建 **RelayDesk 协作台**，在「添加应用能力」启用机器人。在「凭证与基础信息」取得该新应用的 App ID 和 App Secret。若同时使用其他机器人，请分别配置独立应用和长连接。RelayDesk 在同一 Linux 用户下按 App ID 加锁，即使两个实例使用不同的项目状态目录也只能运行一个接收进程。请把这组专用凭据留在唯一的接收主机。[官方长连接接入文档](https://open.feishu.cn/document/ukTMukTMukTM/uYDNxYjL2QTM24iN0EjN/event-subscription-configure-)
2. 在「权限管理」申请 `im:message:send_as_bot`。群里 @ 机器人需要 `im:message.group_at_msg:readonly`，启用单聊时需要 `im:message.p2p_msg:readonly`。只开放计划使用的接收方式。卡片由这同一个应用回复和更新。[官方互动机器人示例](https://open.feishu.cn/document/uAjLw4CM/ukzMukzMukzM/feishu-cards/quick-start) · [消息权限说明](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/guide/faq)
3. 在该应用的 API 调试台用成员选择器选中机主本人，核对账号，取此应用下的 `ou_…`。从群选择器选择计划回传的群，取得 `oc_…`。如需单聊，取本人与此机器人的单聊 `chat_id`。也可通过开发者后台查看本人发出的测试事件，在本机核对其中 `sender.sender_id.open_id` 和 `message.chat_id`。每个应用的 open_id 独立，群昵称无法用于绑定。[API 调试台](https://open.feishu.cn/document/tools-and-sdks/api-explorer-guide)
4. 在本仓库用独立虚拟环境安装可选 SDK，运行向导输入核对过的值。配置保存在本地，权限为 `0600`。生产使用时核对 `scope`、`hint` 和默认接单身份，它们决定默认派给谁、在哪个已授权项目工作。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-feishu.txt
.venv/bin/python -m desk.feishu --config .relay/feishu.json --configure
.venv/bin/python -m desk.feishu --config .relay/feishu.json --check
```

5. 先从仓库根目录启动中继、worker 和飞书接收器。然后从开发者后台的「事件与回调」分别把事件、回调设为长连接，事件订阅添加「接收消息 `im.message.receive_v1`」，回调订阅添加「卡片回传交互 `card.action.trigger`」。选择新版卡片回调。后台检测到已连接后保存，创建应用版本，设置可用范围并发布，由相应管理员完成审核；把机器人加入目标群。已有中继时可使用下方的单独启动方式。开机常驻见项目的 `desk.service install` 说明，使用同一个虚拟环境启动。[官方卡片回调](https://open.feishu.cn/document/event-subscription-guide/callback-subscription/receive-and-handle-callbacks)

```sh
.venv/bin/python -m desk.service run --state .relay --feishu-config .relay/feishu.json
```

```sh
.venv/bin/python -m desk.feishu --config .relay/feishu.json --state .relay --relay-port 8765
```

如已安装 SDK 并配置常驻用户服务，可沿用现有参数启用飞书接收器。以下命令使用示例目录表，实际配置请保留其他成员的选项。

```sh
.venv/bin/python -m desk.service install --worker-catalog expert=fixtures/sample-worker.json --pair --feishu-config .relay/feishu.json
```

## 飞书中怎么说

| 文字 | 结果 |
| --- | --- |
| `读取测试项目版本` | 默认成员读取已配置的测试项目，回卡含版本结论。 |
| `这份方案的主要风险在哪里？` | 默认成员的只读问答。需要配置支持问答的 worker。 |
| `派给 expert 我们需要验证哪些条件？` | 指定成员在原帖回复。 |
| `会商 backend expert 对比这两个方案的接入成本` | backend 提问，expert 答复，backend 综合结论。进度和结论合并在一张卡。 |
| `让后端 Codex 和 Expert 一起核对这个接口` | 同样发起双人会商。说明对象时可继续写具体问题或公开的接口约定。 |
| `审批派单 backend release v2 发布指定测试版本` | 建立等待本人确认的动作，卡片列出任务、动作和版本。审批后的操作仍取决于该 worker 已实现的能力。另有 `permission`、`irreversible`、`product` 三种受控动作。 |

普通文字进入只读问答。接单方如需私人澄清，卡上提示在协作台处理，私密询问和回复留在中心。完整讨论在协作帖中，飞书卡回传有长度上限的摘要。

## 核对实际收发

1. 在允许的群 @ 机器人发 `读取测试项目版本`。等卡片出现版本结论后，用卡上的中心任务 ID 或飞书原消息 ID 查关联记录。`mid` 是原消息，`root` 是话题根消息，`topic` 是入站事件携带的话题 ID（如有），`thread` 和 `task` 是中心帖子与任务，`card` 是飞书回帖 ID。`claimed_at`、`finished_at` 与 `touched` 分别是领单、中心终态和回传确认时间，均为 UTC。
2. 请同一群中另一位未绑定成员 @ 同一个机器人发同样的文字。在专用应用事件记录中取得此次消息 ID，用同一命令查询。结果应标记「身份或会话未经绑定」，中心任务和卡片均为空。
3. 验收审批可用 `product` 创建待决任务，在群中分别由未绑定用户和机主本人点击。只有本人的点击会进入决策处理。近期状态变化或旧版本卡片由中继拒绝。通过本地查询和中心帖子核对实际结果。

```sh
.venv/bin/python -m desk.feishu --config .relay/feishu.json --trace "替换为原消息或中心任务ID"
```

飞书重投会沿用原消息的派单键。进程重启后先处理已落盘的点击，再用中心当前状态更新原卡。如果首次发卡请求已送出、回帖 ID 未返回，桥在前 55 分钟内以原 UUID 和原内容补发。超出这个期限时，`--trace` 标记「首次发送结果不明」，由人核对原话题；中心的任务继续按原状态处理。飞书对卡片更新设有时间限制，长时间未处理的任务仍以中心帖子为准。[官方消息发送去重](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/create?lang=en-US) · [卡片更新时限](https://open.feishu.cn/document/feishu-cards/configuring-card-interactions)

## 运行适配器测试

`python3 -m unittest discover -s tests -p test_feishu.py -v` 使用合成消息与卡片记录验证重复投递、身份检查和回执恢复。真实租户的收发可以按上一节检查。
