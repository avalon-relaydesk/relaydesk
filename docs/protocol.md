# 工程入口与协议

| 入口 | 职责 |
| --- | --- |
| `desk/server.py`、`desk/store.py` | HTTP/浏览器身份、范围校验、事务事件、租约、批准 |
| `desk/worker.py`、`desk/codex_reader.py` | 出站领取、本机选项目、会话与执行日志、Codex 调用 |
| `web/` | 登录、线程列表、双模式输入、任务状态、决策与下载 |
| `desk/admin.py`、`desk/demo.py` | 开发身份初始化、一键启动、幂等样例 |
| `fixtures/`、`tests/`、`probes/` | 合成数据、故障回归及真实进程/浏览器探针 |

浏览器使用个人口令兑换 HttpOnly 会话；程序使用 `Authorization: Bearer …`。服务器从凭证确定发件人。POST 使用 JSON，普通写入需要 `key`。同一身份、同一 key、同一请求返回原回执；不同内容复用 key 返回 409。HTTP 200 表示中继操作已确认。

| 方法与路径 | 主要字段与结果 |
| --- | --- |
| POST `/api/login`、`/api/logout` | 个人口令 `token` 换取会话，退出使会话失效 |
| GET `/api/me`、`/api/threads` | 当前身份、成员和范围；可见帖子 |
| POST `/api/threads` | `title, scope, key` → 帖子 ID |
| GET `/api/threads/{id}` | 帖子、按序消息、任务及时间，隐藏无权读取的澄清内容 |
| POST `/api/threads/{id}/messages` | `text, key`，可带 `target, parent_id`，仅创建消息 |
| POST `/api/threads/{id}/tasks` | `target, goal, hint, context, acceptance, action, version, key`，代理子单另带 `parent_id, lease` |
| POST `/api/claim` | 空对象，以代理凭证决定接收者，返回空任务或任务与租约 |
| POST `/api/tasks/{id}/claim` | 只领取指定任务，同时检查接收者、范围、状态与租约。用于已有帖和任务号的单次验收 |
| POST `/api/tasks/{id}/renew` | `lease` → 延长当前租约 |
| POST `/api/tasks/{id}/events` | `lease, key, status, text, details` → 消息 ID 与状态 |
| POST `/api/tasks/{id}/clarify` | 发起者以 `hint, key` 澄清并重新入队；敏感动作变更后重新等待决策 |
| POST `/api/tasks/{id}/decision` | 仅机主，提交 `action, version, approve, key`，路径绑定 task_id |

接单和状态事件在单个事务落库后确认。消息带原发件人、目标、全局消息/线程/任务 ID 和前因消息 ID。首次入队、首次领取、开始与完成均采用中继 UTC 时间。阶段差值包含排队、轮询、进程启动、网络和适配器开销，详见实测表。

每个接单身份在一台机器使用同一份持久日志。续租失败、回执确认丢失或进程退出时，worker 先核对本地记录和中继状态，有完成回执则补发。已进入执行但结果未知时，停在用户决策。当前决策选项用于关闭未确定结果的任务，另行核实后可由发起者显式建新单。不要把同一个代理令牌分发给使用不同日志的并行执行者。
