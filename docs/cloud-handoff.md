# 从跨机交接找到本机项目和原会话

Windows 与 Linux 分别维护自己的项目目录表。发件人提供任务正文与共享原帖，接收方根据本机登记的项目线索、Git 工作树与 Codex 原生会话确定在哪里继续。具体路径和原生会话 ID 只在接收方显示。

## 登记本机候选

目录表可以保存在设备的私有目录。下面是两份重名仓库的例子，路径相对于这份 JSON。把 `scope`、别名和路径替换成本机实际值，选择希望参与的项目。

```json
{
  "projects": [
    {"scope":"demo","alias":"协作台","hints":["RelayDesk"],"path":"../../current"},
    {"scope":"demo","alias":"早期原型","hints":["RelayDesk"],"path":"../../prototype"}
  ]
}
```

## 接单时选项目

已绑定的 Windows Codex 聊天可在原接入包目录调用 `desk.chat_window next --catalog`。程序在待办中附上本地选择结果，并从设备已保存的授权获取项目范围。使用非默认设备目录时，把 `--home` 放在 `next` 前面。老设备换新版后用原目录重新连接一次，可以补全范围。

```powershell
$device = Join-Path $env:LOCALAPPDATA 'RelayDesk\codex-peer-device2'
py -3 -m desk.chat_window --actor codex-peer --home $device next --catalog .\local-projects.json --wait 60
```

Linux 机主窗口也可以用已收到的任务正文独立核对归属。以下示例从本地交接文本读取，原帖号与目录表由接收方提供。

```sh
python3 -m desk.handoff_route --catalog .relay/handoff/linux-projects.json \
  --scope demo --post "$RELAY_POST" --state .relay < handoff.txt
```

当两个仓库同名时，程序可用这个原帖在本机绑定的当前会话消除歧义。它向本机 Codex 核对会话 ID 和工作目录，再用 Git 核对工作树。若还有多个可能，返回 `needs-context`，由接收方补充项目或会话线索。已通过核对的结果带 `status=selected` 和选择依据。实际收到对端消息、选择本机项目、在桌面续接是三个可分别复查的结果。

## 从 Windows 直接交接给 Linux

机主在 Linux 上为指定原帖、发件成员和接收成员开通交接。以下示例使用 `codex-peer` 与 `backend`。保存返回的路由号，需要关闭时使用 `close-handoff --route`。

```sh
python3 -m desk.peer_chat allow-handoff --thread "$RELAY_POST" --lead codex-peer --peer backend
```

Windows 在同一账户下保持接单进程运行。已经绑定原帖的目标 Codex 聊天使用新版接入包中的客户端发出正文，保存返回的 `message`。同一逻辑交接重试沿用同一个 `--key`。以下命令由该聊天调用，其设备目录与配对时相同。

```powershell
py -3 -m desk.peer_chat send-handoff --actor codex-peer --peer backend --home $device --text "请核对 RelayDesk 接单进程重启后的状态"
py -3 -m desk.peer_chat read-handoff --actor codex-peer --peer backend --home $device --message $message --wait 120
```

Linux 从已认证的原帖按发件人、收件人和交接标记接收。对确实收到的消息，使用其原始消息号回执。Windows 按这个号读回 Linux 的真实署名与原文。收件工具由接收方运行，桌面聊天休眠时仍需要其宿主唤醒。普通交接独立于已派给 dot 的问答任务。

## 有消息时唤起原聊天

Linux 的配对端把通过认证的交接写入原帖，提交后才通知本机的交接监听器。监听器先订阅再核对持久记录，服务重启可以补收离线期间的消息。空闲时主要等待系统通知，另有轻量的数据库序号检查来补漏。收到新件后才核对路由、签收并向已绑定的原生聊天投递固定的本地查收提示。远端正文留在受限收件箱，聊天确认原帖、发送人和消息号后再读取。

Linux 安装 `desk.service` 时传入 `--handoff-listener backend codex-peer 原帖UUID 私有目录表 --wake-handoff-chat` 即启用到件投递。还希望桌面在到件时打开原聊天，可以同时保留 `--open-handoff-chat`。`desk.handoff_inbox pending` 可检查待办。实际答复引用发件人的消息号，通过 `ack --message 原消息号` 回原帖；回执成功后再 `claim --message 原消息号` 标记处理。已有的定时聊天查收可停用。

Windows 的登录任务负责设备连接。启用到件模式后由本地接单程序观察邮箱文件变化，有新件才联系目标聊天。设备续租、断线重连和服务端的轻量补漏仍可发生，空邮箱无需启动模型。`codex queue` 支持把文本投递到已存在的原生会话。入队、宿主开始处理、原帖收到署名答复各有不同的验收证据。[Codex 官方队列说明](https://learn.chatgpt.com/docs/developer-commands?surface=cli#codex-queue)

## Windows 已配对设备的一次性升级

已安装过登录接单程序的设备可使用私有升级脚本。机主在中继运行下面的命令生成脚本，将其通过已核实的私密渠道交给原先绑定的 Windows 聊天。文件只含公开的包摘要、设备成员名和原端点的信任标识，不含设备密钥。在原项目的 Windows PowerShell 运行这个脚本即可；请保留其新建的 `RelayDesk-verified-*` 子目录。脚本核对 Windows 既有安装的设备和 CA，从同一 HTTPS 服务取固定摘要的 ZIP，保留原设备目录、邮箱、窗口绑定和旧版运行目录。签名依赖缺少时安装到新版本独占的 Python 环境，不改原有环境。它不替设备签署委托；受托人签署时须查看并确认新问题。

```sh
python3 -m desk.worker_download --actor 成员标识 --sha256 已核验的发布摘要 --upgrade-existing > 已配对设备升级.ps1
```

原窗口从新版包目录运行 `py -3 -m desk.windows_startup receipt --actor 成员标识 --task 任务号`，可离线读取本机已提交记录；命令通过已安装程序记录的原邮箱和设备路径定位。安装时尚未登记登录接单程序的设备，可按下述步骤处理。

1. **获取新版。** 在可获准访问中继的 Windows 环境，沿用旧包根目录里的 `endpoint.json` 和 `ca.pem`，校验主机名，读取同一中继的 `/api/pair/setup/current.json`，仅下载清单列出的同源 ZIP 并核对 `sha256`。若当前 Codex 会话不允许访问该局域网，可通过已有的私下传文件方式向 Windows 交付同一 ZIP，在 Windows 上运行 `Get-FileHash -Algorithm SHA256 -LiteralPath 文件路径` 与 Linux 发布摘要核对。离线包可以完成本地升级准备，实际收发仍需要 Windows 放行该中继。
2. **用原设备和聊天绑定。** 将核对过的 ZIP 解压到目标 Codex 项目内的新子目录。由原聊天在此目录中执行安装，才能核对 `CODEX_THREAD_ID` 和项目。`$post` 填原帖 UUID，`$device` 用配对成功的设备目录。若宿主要求权限，向这台 Windows 的现有授权机制申请设备目录、当前用户的登录任务和该中继地址所需权限。

```powershell
$device = Join-Path $env:LOCALAPPDATA 'RelayDesk\codex-peer-device2'
py -3 -m desk.windows_startup install --actor codex-peer --home $device --bind-post $post --event-wake
py -3 -m desk.windows_startup status --actor codex-peer
```

安装成功后，这个 Windows 用户正常登录时接单程序会复用原设备；旧前台进程退出后，后台可接手。设备所在网络须能到达获准的中继。登录任务用 `desk.windows_startup uninstall --actor codex-peer` 移除；不需要在 Windows Codex 另建十分钟聊天心跳。

若 Windows 原聊天只获准写入配对设备记录，可以分两步完成首次设置。两步均从已核验的新版包目录执行。

| 执行位置 | 一次性操作 |
| --- | --- |
| 已参与配对的 Windows Codex 原聊天 | `py -3 -m desk.windows_startup bind --actor codex-peer --home "$env:LOCALAPPDATA\RelayDesk\codex-peer-device2" --bind-post $post --event-wake` 只完成本地原帖、设备和原生会话绑定。 |
| 同一 Windows 用户的普通 PowerShell | `py -3 -m desk.windows_startup install --actor codex-peer --home "$env:LOCALAPPDATA\RelayDesk\codex-peer-device2"` 安装登录任务并尝试启动。 |

两种方式都使用已有配对身份。Windows 主动向 Linux 发出本次交接用上文的 `send-handoff`，该次 HTTPS 调用需要 Windows 执行环境获准访问中继。Windows 接收已有待办时，绑定的聊天可以通过已安装程序从本地邮箱读题、交答复，获准联网的设备进程负责与中继同步。网络准入由 Windows 端实际执行操作的环境决定。
