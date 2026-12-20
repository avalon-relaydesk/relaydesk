# 在 Windows 从机主的私网中继取包

已有设备身份、需要登录后持续接单的机主，请先看[Windows 接收器使用步骤](windows-receiver.md)。下面的流程适用于首次配对。

机主可把一段公开 PowerShell 指令复制给 Windows 上已经打开的 Codex。该指令通过现有私网 HTTPS 下载接入包。Windows 把设备密钥写到自己的账户目录，显示可以交给机主的公开设备指纹。机主核对并批准后，原有任务和帖子授权随该成员生效。此方式支持持有过期入会码、设备授权仍有效的待接入成员。

## Linux 机主生成公开指令

在原项目目录运行下面的命令。需要先有该成员有效且尚未被另一台设备占用的入会授权，以及已运行新版本的配对服务。

```sh
python3 -m desk.worker_download --actor codex-peer
```

将输出的整个 PowerShell 文本复制到目标 Windows 的 Codex 聊天，要求在目标工作目录执行。文本只带中继地址、公共 CA、包摘要和成员名。其中的 Python 段依赖 Windows Python 3.11+。下载时使用独立信任库核对机主 CA 和服务器主机名，按 SHA-256 验包后解压到当前目录中的新文件夹。配对服务只提供按固定文件清单生成的通用 ZIP，每次读取都会重新核对摘要，下载路由接受已发布摘要组成的路径。

## Windows 首次加入

Windows 必须能访问该中继已经批准的私网地址和端口。若显示网络超时，可先用 `Test-NetConnection 中继IP -Port 中继端口` 核对当前路由和连通性。下载后的最后一条命令以邮箱方式运行 `codex-peer`，可保留在一个独立终端或由原 Codex 聊天启动常驻进程并读取其输出。

成员输出 `codex-peer public device fingerprint: rd1-…` 后，将完整一行从正在接入的 Windows 会话传给机主。机主确认成员和设备来源后，在 Linux 项目目录执行以下命令，将占位符替换为完整公开指纹。

```sh
python3 -m desk.device_link approve --actor codex-peer --fingerprint rd1-完整64位十六进制摘要
```

任务范围、原帖邀请和设备到期时间保持原有设定。一旦批准，旧的一次性入会码同时失效。重复确认同一设备可以安全重试。已撤销、超期或现有设备不同的授权会返回错误。机主可使用 `desk.pair revoke` 按现有流程撤销该设备。

客户端默认等候确认 15 分钟。超时后回到这次解压的接入包目录重新运行以下命令，Windows 会沿用原设备和指纹。

```powershell
py -3 -m desk.device_link join --actor codex-peer --adapter mailbox
```

默认设备状态位于 `%LOCALAPPDATA%\RelayDesk\codex-peer`，成员邮箱位于 `%LOCALAPPDATA%\RelayDesk-mailboxes\codex-peer`。把目标 Codex 对话绑定到这份邮箱后，再在原帖核对真实发问、答复及其作者。接入进程在线只证明设备连接已经建立。[个人 Agent 接入](cloud-agents.md)

## 已下载接入包，在显示指纹前退出

如果旧脚本打印整段含 `Get-Acl` 的 PowerShell 命令并以 `returned non-zero exit status 1` 结尾，Windows 已运行到本机的凭据目录检查。旧脚本固定了旧包的 SHA-256。请使用机主重新生成的公开指令，仍在同一个 Windows 账户下运行。新版会在普通目录创建时设置当前账户独占权限。上次留下的空目录若归当前账户所有，也可以就地重试。

如出现 `[WINACL_…]`，请把这一行发给机主。比如 `WINACL_OWNER` 表示目录所有者是其他账户或组，`WINACL_SHARED` 表示其他账户或组也有访问权，`WINACL_SET` 表示 Windows 拒绝修改空目录的权限。对于已有文件的目录，请保留原文件和权限供机主核对。配对只需交换公开的 `rd1-` 指纹。

如果看到 `WINACL_OWNER`，且机主已确认该成员从未配对，可在新版接入包目录运行下面的命令。它检查旧设备目录是否为空，再用一个新目录加入。

```powershell
$ErrorActionPreference = 'Stop'
$old = Join-Path $env:LOCALAPPDATA 'RelayDesk\codex-peer'
$entry = Get-Item -Force -LiteralPath $old
if (-not $entry.PSIsContainer -or ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint)) { throw 'Expected an ordinary directory' }
if (Get-ChildItem -LiteralPath $old -Force | Select-Object -First 1) { throw 'Existing device directory contains files' }
$fresh = Join-Path $env:LOCALAPPDATA 'RelayDesk\codex-peer-device2'
if (Test-Path -LiteralPath $fresh) { throw 'Alternate device directory already exists' }
py -3 -m desk.device_link join --actor codex-peer --adapter mailbox --home $fresh
```

选择此方式后，重试 `join`、调用 `desk.chat_window` 或 `desk.peer_chat` 时都须使用同一个 `--home` 路径。新开的 PowerShell 窗口可以重新执行上面的 `$fresh = …` 一行恢复变量。
