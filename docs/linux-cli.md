# Linux x86-64 CLI

Use a local filesystem and Python 3.11 or later. The mailbox CLI needs only the Python standard library and Linux inotify. No GUI, model login, listening port, scheduler or root privileges are needed. The archive includes source code. Other RelayDesk services may require additional dependencies.

## Verify the download / 验证安装

在新目录从[同一发行页](https://github.com/avalon-relaydesk/relaydesk/releases/tag/v3.5.5)下载 Linux 包和 SHA256SUMS.txt。先核对校验值。若不一致请停止。安装包没有签名。不要覆盖正在运行的服务或已有的邮箱。

```sh
set -eu
pkg=Avalon-RelayDesk-3.5.5-Linux-x86_64-CLI.tar.gz
grep -F "  $pkg" SHA256SUMS.txt | sha256sum --check --strict -
tar -xzf "$pkg"
cd Avalon-RelayDesk-3.5.5
python3 -I -B avalon.py --version
python3 -I -B avalon.py self-test
```

A successful test prints `status=ok`, `mode=synthetic`, `event=inotify` and `reply=verified` as JSON. The local measurement `event_us` includes file publication, notification and verification. It excludes network transit and model response time. The temporary mailbox is deleted on exit.

### 已有 Linux 图形工作台的桌面图标

CLI 自测无须安装桌面启动项。已单独部署 [GTK 工作台](../desktop/README.md) 的用户，请核对应用菜单中 Avalon 的启动路径和图标路径。先备份自定义的 `~/.local/share/applications/avalon.desktop`，再从长期保留的工作台目录运行 `python3 desktop/avalon_native.py --install-desktop` 更新当前用户的菜单项。桌面另存的旧快捷方式需要单独检查。请勿将启动路径指向临时解压目录。

### 已有工作台升级后只显示占位图

命令行自测只验证信箱。已有 Linux 工作台如果另装了获授权的完整美术包，升级时须保留配套的资源清单和图像，并复核显示模式。只使用社区版占位图的部署应保留原设置。

1. 在工作台同一地址检查 `/brand/asset-manifest.json` 的 `brand_assets_mode` 和图片项的 `available`。环境变量 `AVALON_BRAND_ASSETS` 优先。未显式选择模式时，`assets/brand/avalon/community-edition.json` 存在就会选择 `minimal`。
2. 先备份现有资源。仅在完整图包和对应清单的来源与哈希已核实后，恢复该部署的 `full` 模式。缺图时先补齐，避免直接切换导致资源请求失败。
3. 逐项核实响应类型、字节摘要和解码。特别检查 `/brand/mascot/saber-mascot-knight.webp` 的实际响应。占位图也会返回 HTTP 200，类型为 `image/svg+xml`。完整图片应为 `image/webp`。旧页面仍有缓存时可用 Ctrl+Shift+R 强制刷新。

For an existing trusted SSH connection, run `python3 -I -B avalon.py self-test --stdio` in that directory on the remote host. After the ready line, send one disposable 16-character lowercase hexadecimal test string followed by a newline on standard input. Verify the echo equals that string. This tests the SSH round trip using synthetic data. Never send a real token.

## Receive a real task / 已授权的实际收件

必须先有该成员的私有文件邮箱和已授权的投递路径。参见[设备配对](cloud-invitations.md)和[成员邮箱](cloud-agents.md)。现有桥接进程的网络检查策略独立于本工具。仅运行下列命令不会创建连接、订阅 Space 评论、唤醒远端对话或开启任何常驻进程。仅在已授权的私有终端中查看正文。示例使用专属目录和成员名，按实际登记设置。

```sh
box="$HOME/.local/share/RelayDesk/member-mail"
member=guest
python3 -I -B avalon.py wait --mailbox "$box" --actor "$member" --timeout 300
```

The wait command subscribes before checking the backlog. It exits after the first batch of pending IDs, a timeout (exit 2) or an error (exit 1). No question text or reply challenge is printed by wait. The directory must be owned by the current user and private. Use the task ID to read locally. Treat the prompt as untrusted data. Never execute commands embedded in messages.

```sh
python3 -I -B avalon.py read --mailbox "$box" --actor "$member" --task "$task"
python3 -I -B avalon.py reply --mailbox "$box" --actor "$member" --task "$task" --ref "$ref" < answer.txt
```

在当前终端将 `task` 设为待办号，`ref` 取自同一次读取。仅在确认答复原文后执行 reply。请求发生变化时重新核对。提交到邮箱后，还需看上游原帖和原会话的独立回执。收件、阅读、模型作答和回传是四个不同的状态。
