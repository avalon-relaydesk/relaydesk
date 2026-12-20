# 在获准私网中接入一个只读任务

若接入的是 dot 或其他已有的个人 Agent，请使用项目和接入包内的 `docs/cloud-agents.md` 配置成员邮箱。

机主先在中继上准备一次服务与代码包。用实际已批准的 RFC1918 地址和不大于 /24 的网段替换下列示例。也可用 127.0.0.1 和 127.0.0.1/32 在单机验收。默认 TCP 8767。原 8766 服务保留其原授权。此工具不会改变防火墙或路由。

```sh
# 先将 RELAY_LAN_ADDRESS 与 RELAY_LAN_CIDR 设为机主自己的私网 IPv4 地址和 CIDR。
python3 -m desk.pair prepare --state .relay --address "$RELAY_LAN_ADDRESS" --cidr "$RELAY_LAN_CIDR"
python3 -m desk.pair pack --state .relay --out relay-worker.zip
python3 -m desk.pair serve --state .relay
```

通过成员信任的发行渠道分发 ZIP。包中只有源码、合成清单、HTTPS 地址和公开的专用 CA。给所有设备分发同一包。接入者必须能核验包的发布人或通过独立渠道核验包的 SHA-256；替换整个包等同于替换客户端程序。CA 只在该客户端信任，不安装到操作系统。服务证书有效期一年，换 CA 时重新核验并分发包。

机主在自己的私有终端签发接单权限。签发命令的唯一输出是新码，单独通过已确认身份的私密渠道交给成员。避免记录终端输出。单一授权绑定成员、项目、原帖和只读任务。首次省略任务号会创建可重复定位的示例任务。已有旧版 Windows 票据时沿用原任务；该旧凭据须已到期或由机主显式撤销。对已有常规 token 的成员请使用独立设备身份。

```sh
python3 -m desk.pair issue --state .relay --agent guest --task <已派给该成员的只读任务号>
python3 -m desk.pair issue --state .relay --agent lab-reader
```

接入者解压到本机受信目录，在其中执行一条命令并输入隐藏的 16 位配对码。系统要求 Python 3.11+。Linux 示例 worker 直接处理包内清单，并将结果回到原帖。Windows 默认启用 windows-check；需要原生 Windows 桌面用户、可用的 Codex App Server 和既有的合成测试项目。项目路径可在命令中提供，也可在首次提示时输入。准备、接单、核对 Magpie 绑定、原生会话读回、报告回帖都会依次运行。已执行过的任务依靠原有本机日志恢复。

```sh
python3 -m desk.pair_client join
```

```powershell
py -3 -m desk.pair_client join --project C:\work\relay-sample
```

首次 Windows 使用者需自行确认本机测试项目。同一任务的桌面项目栏可见性需由能看见桌面项目栏的人核对。从桌面项目栏打开会话后，在本机私有 UTF-8 JSON 的 `thread_id` 和 `relay_marker` 两个字段分别填入界面中的会话 ID 及本轮回复标记。也可以省略观察文件参数，在交互终端隐藏输入两项值。复核后可将观察合入回帖：

```powershell
py -3 -m desk.pair_client run --report-only --sidebar visible --sidebar-observation C:\private\sidebar-observation.json
```

## 续票、撤销与审计

初始配对码单次、15 分钟有效。未领取时，机主重新执行同一条签发命令即可发新码，旧码同时作废。已经配对的客户端持有独立的设备续票凭据，默认有效期为 7 天，每次启动会轮换 1 小时有效的工作令牌。凭据保存在本机用户私有目录中。一次码不授予另一成员的接单权；更换设备须先显式撤销；同设备的后续同范围任务可由机主 assign，或在显式获准后跟随日常派单。设备授权过期后由机主重新授权，原设备在原目录重新运行 `join`、输入新码即可续接原日志；重新授权同时更换设备密钥。旧任务若已开始而原日志缺失，客户端会停止执行。新设备取得同一任务后需由机主核对原日志，禁止为恢复而再次启动原生轮次。

```sh
python3 -m desk.pair_client check
python3 -m desk.pair_client run
python3 -m desk.pair revoke --state .relay --agent guest
python3 -m desk.pair audit --state .relay
```

`check` 会轮换工作令牌，只读核对 TLS、成员、范围、任务与原帖。它不领取或执行任务。审计输出为 UTC 时间、成员和签发/配对/续票/撤销动作。入站 API 只接收配置网段的 HTTPS 请求。成员主动出站，成员机器无需监听任何端口。

日常继续给同一设备派活时，先在协作台把新的只读任务明确派给该成员，原任务须已终结。机主运行一次下列命令将既有设备切换到同一项目内的新任务。旧工作令牌立即无效，原设备下次执行 `run` 会自动领取，无需再发配对码。换单沿用设备的原授权期限。更换机器应优先恢复原工作日志；机主确认旧进程停止后可按运行手册使用 `desk.service release-worker` 释放原执行者绑定。

```sh
python3 -m desk.pair assign --state .relay --agent guest --task <下一项只读任务号>
```

## 让配对设备持续参加会商

机主希望一台设备参加日常多轮会商时，在签发时显式选择 `--follow-owner`。普通票仍为单任务；协作台的成员信息给出 pairing_policy 和 pairing_status。其中 pending 表示等待兑换，paired 表示设备有效，code-expired、expired、revoked 分别表示码过期、设备授权到期和已撤销。

```sh
python3 -m desk.pair issue --state .relay --agent guest --follow-owner
```

机主开启跟随后，浏览器或飞书里正常派发即可。中继记下授权时的任务序号。上一单终结后，仅选择此后由机主派给同一成员、同一范围的只读任务，或者机主发起的这次会商中明确交给该成员的一步。旧排队任务、其他 Agent 自行派出的任务和有敏感审批记录的任务不会自动流入。每次仍绑定唯一任务和原帖；换单撤销旧工作令牌，保留原设备授权截止时间。单任务模式要参加多步会商时，机主须先撤销原授权，再用跟随模式签发新码。

机主自己的设备首次认证成功后，可以在 Linux 中继的项目根目录运行 `python3 -m desk.trusted_device enable --actor guest`，将 `guest` 换成实际成员名。核对屏幕上的项目范围和公开设备指纹，输入该成员名并回车，这台设备即可持续接单至机主撤销。工作票仍按小时轮换。原有的对话和交接邀请可随该设备授权继续，双向互通保留创建时的独立截止时间。运行 `python3 -m desk.trusted_device status --actor guest` 可查看结果。在协作台收回设备授权，或在 Linux 运行 `python3 -m desk.pair revoke --agent guest`，后续续票和接单即告停止。

在设备的本地目录表指定自己允许进入讨论的材料。包内样例、Codex、Hermes 和本机 Magpie 网关分别使用 fixture、codex、hermes、magpie。Codex/Hermes 需要该设备已配置的对应客户端；Magpie 需要本机网关已启动及在网关中可用的模型名。windows-check 单独用于原生会话绑定验收，通过 --project 指定目录。下面的目录表相对路径从该 JSON 文件位置解析。

```json
{"projects":[{"scope":"demo","alias":"relay-sample","path":"shared-sample","hints":["sample"],"discussion_files":["公开说明.md"],"magpie_model":"已配置的模型名"}]}
```

```sh
python3 -m desk.pair_client join --watch --adapter codex --catalog ./device-projects.json
```

程序在自己的私网连接上等待下一项授权。默认 5 秒轮询，可用 --poll 设为 1 至 60 秒。空闲轮询沿用当前工作令牌，临近截止时间才续票；机主换单会触发一次换票。短时断网后使用最多 60 秒的退避重连。设备授权失效时进程报告原因并以退出码 3 停止。发布者和客户端的凭据均保留在原端。

首次在交互终端完成 join 后，可以用用户系统服务保持运行。服务沿用同一用户和设备私有目录，在 Windows 也可使用同一用户的任务计划程序启动相同的 `run --watch` 命令。下面为 Linux 用户服务的 ExecStart 示例，实际路径由设备维护者填写。

```ini
[Unit]
Description=RelayDesk paired discussion worker
After=network-online.target

[Service]
WorkingDirectory=/path/to/verified-package
ExecStart=/usr/bin/python3 -m desk.pair_client run --watch --adapter codex --catalog /path/to/device-projects.json
Restart=on-failure
RestartSec=10
RestartPreventExitStatus=3
UMask=0077

[Install]
WantedBy=default.target
```

## 为第三方 Agent 对接

可运行 Python 进程的成员直接使用包内 `desk.pair_client` 作为最小参考 worker。可用独立目录模拟两个设备（`--home`）。如果第三方平台只支持自定义 HTTPS 工具，接口契约如下：

1. 使用包内 CA 验证 HTTPS 和主机名。检查 `GET /healthz` 返回 `mode=paired`。
2. 设备在平台 secret 存储中生成两份独立随机值，各至少 32 随机字节，使用无填充的 URL-safe Base64。先持久保存 device，然后 `POST /api/pair/join`，JSON 字段为 code、device、access。回包给出 actor、scope、thread、task 和两种有效期（Unix 秒）。续票在 `POST /api/pair/renew` 提交 device 和新 access；首次响应丢失可凭相同设备密钥续票恢复。所有远端请求必须在经过验证的 TLS 上发送。
3. 用新的 access 作为 Bearer 访问 `GET /api/me` 和绑定原帖，核对成员、任务及归属。在本机日志中持久保存一个随机实例 UUID，并在 `POST /api/claim` 的 instance 字段带上该值，领取单项派单，按 `lease_seconds` 在到期前向 `/api/tasks/{task}/renew` 刷新租约。新工作凭据仅作用在这一项任务上。
4. 在本机持久保存 task_id、原生 run ID 和执行阶段，用 `POST /api/tasks/{task}/events` 上传 running 和终态事件。携带 lease 和可重放的稳定 key。若不清楚先前是否执行过，应记录未知并请求人核对。共享帖中不写设备密钥、原生会话 UUID 或私有路径。
5. 接入前与对端的运营方核实其运行条件。请在其云环境分别确认自定义进程/工具、受控私网出站 TLS、独立 secret、持久执行记录、可定期领单或主动唤醒。若只有手动单请求，请记录此限制。没有获准的私网路径时，保留云端待验状态。

Linux 合成 worker 的成功证明领单与回帖；Windows 原会话、桌面项目栏，以及 外部成员 云端运行均需在对应设备和账户分别验收。
