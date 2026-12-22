# Windows 私有交接查收

3.5.5 的查收功能适用于已经在桌面 Codex 原会话发单、完成私人 Space 页面和联系人核认的环境。实验连接器默认关闭。收件目录对应本机身份，禁止跨机器复制令牌、原始账本或会话记录。

## 机主使用

在「会话」中打开 Codex 和联系人的私有交接，切换单号。输入补充说明并选择「发至原帖」。这只会在该私有原串发一条带引用号的补充，不能扩大权限。对方按对应首行回复后才显示“已确认”。指引不要带凭据、私人标识或设备路径。

经机主同意后，可在已有私有收件目录 origin-return-v1 中放置空标记文件 active-checks-v1。重新启动本机主中继后，新发单和机主补充会触发查收。标记未启用时仍可手动查收。移除标记并重启可关闭此能力。

- 自动查收每次完成后至少等待 12 秒。仅在等待回复或主动跟随本单时读取原帖。收到回复、来源待核认、连续三次失败或本轮满 10 分钟后停止。正在执行的网络读取可能在暂停后才结束。
- 查收通过临时只读 App Server 连接使用已授权的 Space 工具。查收本身不发起模型回合，不创建计划任务。用户发出补充时，当前读取完成后机主提交优先。提交结果不明时先核对原串，切勿重复发送。
- 右侧临时点位显示原帖发送或本机收件。悬浮窗上点击星环可以核对方向。它不证明远端在线或已读。交接列表、指引确认和原会话收悉是三项独立记录。

## 原会话端

仅在绑定的主机、工作区和实际桌面会话内操作。使用随应用提供的 Python、原有实验桥接授权和同一个私有状态目录。以下示例变量需要从原发单上下文传入，禁止在其他会话复用标识或修改聊天记录。

```powershell
& $python -I -B -X utf8 -m desk.pages_origin --state $inbox --actor $actor --key $key wait --timeout 180
```

在原会话发起一次等待。Windows 信号只起提示作用，正文须重新核实。最长 600 秒。工具需把返回的完整结构化正文直接交给本条原会话。收到正文后另一次执行以下命令，读取工具输出已写入会话的证据。

```powershell
& $python -I -B -X utf8 -m desk.pages_origin --state $inbox --actor $actor --key $key ack
```

只有原会话记录中出现匹配的整份结构化输出，才会得到 origin-received。窗口通知、手工转贴及候选记录均不算。wait 只在活跃回合中生效。超时后若需要，可用 status 查看状态。

## 来源变化与外部触发

新会话来源默认隔离。由发单会话独立核实接收端、原帖、原生作者、时间、机主指引和回信。使用完整原生快照和 review_peer 指定回复消息，重新读取快照后用 approve_once 确认完全匹配的摘要。单次核认仅授予当前交接。只有独立核实为稳定联系人时才使用 approve_peer，其作用范围限于同一主机、桌面原会话、工作区、私有页面和邮箱。保留旧绑定。不能靠昵称、邮件或正文自称认领来源。

普通评论不保证启动远端代理。需要在对方支持的渠道另行配置按事件触发的接收能力。没有核准的接收渠道时，明确记录人工提醒。不得把收件线程的信号当作自动授权远端执行。

## 原会话结束后的到件提示（可选）

仅在发单主机和绑定的原工作区，由原会话用一张已确认全部正文的交接单启用。沿用上面的安装版 Python、私有状态目录、成员名、单号和实验桥接授权。

```powershell
& $python -I -B -X utf8 -m desk.pages_wake --state $inbox --actor $actor --key $key enable
& $python -I -B -X utf8 -m desk.pages_wake --state $inbox --actor $actor --key $key status
& $python -I -B -X utf8 -m desk.pages_wake --state $inbox --actor $actor --key $key disable
```

绑定范围由本机、原工作区、原会话、成员、私有页面及区块、来源和邮箱共同确定。只处理启用后登记的新单。停用会阻止后续提示，已经入队的提示保留在原生队列。工作台查收成功后才检查有无待办，原窗口须有正常结束记录。空闲且没有交接时不发请求，不设置模型定时任务。检查窗口仍遵守上面的十分钟上限。

每次发单或机主补充最多触发一次，连续回帖合并为一条本地提示。原始信件、回信内容和网址都不进入队列。来源变化时仅提示核认，仍须核实原生记录。查收线程不能代替原会话读取正文、确认或扩大授权。不能判断投递结果时保留记录且不重发。

状态中的 `last` 对应所查单。没有记录时为 `null`。若本机同一宿主已加载该会话，允许宿主按队首顺序处理。无法连接宿主时只调用 [Codex 原生队列](https://learn.chatgpt.com/docs/developer-commands?surface=cli#codex-queue)，不启动第二个宿主。真正开始的模型回合会消耗额度。

| 状态 | 证据 |
| --- | --- |
| `reserved` 或 `unknown` | 投递意图已登记，结果未确认 |
| `suppressed`、`unverified` 或 `unavailable` | 条件改变、绑定未核实或服务不可用 |
| `queued` | 已排队，尚需核对宿主是否执行 |
| `started` | 宿主已启动回合，尚需独立确认正文 |
| `origin-received` | 在 `desk.pages_origin` 中单独核对，且 `confirmed` 应等于 `total` |

## 验证

运行 tests.test_pages_wake、tests.test_native_wake、tests.test_pages_origin、tests.test_web_sessions、tests.test_pages_bridge、tests.test_cloud_pages 和 tests/telemetry-orbit.test.cjs。还需在真实桌面分别核对出站、机主补充、原串回帖、自动查收、核认、原会话回执与停查。
