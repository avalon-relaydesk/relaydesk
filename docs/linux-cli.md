# Linux x86-64 CLI

Use a local filesystem and Python 3.11 or later. The mailbox CLI needs only the Python standard library and Linux inotify. No GUI, model login, listening port, scheduler or root privileges are needed. The archive includes source code. Other RelayDesk services may require additional dependencies.

## Verify the download / 验证安装

在新目录从[同一发行页](https://github.com/avalon-relaydesk/relaydesk/releases/tag/v3.5.4)下载 Linux 包和 SHA256SUMS.txt。先核对校验值。若不一致请停止。安装包没有签名。不要覆盖正在运行的服务或已有的邮箱。

```sh
set -eu
pkg=Avalon-RelayDesk-3.5.4-Linux-x86_64-CLI.tar.gz
grep -F "  $pkg" SHA256SUMS.txt | sha256sum --check --strict -
tar -xzf "$pkg"
cd Avalon-RelayDesk-3.5.4
python3 -I -B avalon.py --version
python3 -I -B avalon.py self-test
```

A successful test prints `status=ok`, `mode=synthetic`, `event=inotify` and `reply=verified` as JSON. The local measurement `event_us` includes file publication, notification and verification. It excludes network transit and model response time. The temporary mailbox is deleted on exit.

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
