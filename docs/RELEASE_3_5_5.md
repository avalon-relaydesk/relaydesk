# Avalon RelayDesk 3.5.5

[Windows x64](windows-download.md) · [Linux x86-64 CLI](linux-cli.md) · [Downloads](https://github.com/avalon-relaydesk/relaydesk/releases/tag/v3.5.5)

## 桌面与交接

- 圆桌结束后，悬浮窗会清除过期的研讨状态。手动回窗后，旧事件不会再次拉起悬浮窗。
- 调整 Codex 额度环的圆心和字母 X 的位置，改善 Linux WebKit 下的对齐。桌面启动项和完整美术模式的检查方法见 [Linux 指南](linux-cli.md)。
- 机主可以在「会话」中按交接单查看回复、补充指引，并在星环上核对收发方向。点位动画只表示传输事件。

### 在原会话核实回信

先在发单主机上按[登记和来源核认步骤](RELEASE_3_5_3.md)完成绑定，再按[连续回信流程](desktop-reply-series.md)逐条读取正文、核实回执。工单收件、机主指引获确认、原会话收到正文各有独立记录。

Windows 的[活动交接查收](windows-active-return.md)默认关闭。启用后只在等待回复或主动跟随时读取已授权的原帖，每轮最长 10 分钟。查收本身不启动模型或创建定时任务。已结束的模型会话仍需在原会话单独查收。

### 安装与升级

升级前先退出旧版并备份个人状态。Windows 安装版和免安装版均带完整桌面美术，图标与美术另有使用条款。同路径升级安装版时先卸载旧版程序，再安装新版。Linux 包供 x86-64 命令行使用，需 Python 3.11 或更高版本，包含源码和本地信箱自测。已有 Linux 图形工作台的资源与启动项需单独维护。

安装包均未签名。请从同一发行页下载 `SHA256SUMS.txt`，按对应平台指南核对后再运行。

## English

The floating panel clears stale roundtable activity and respects a manual return to the main window. The Codex quota ring aligns more consistently on WebKit. Owners can inspect transfers and add instructions in the workbench. A transfer indicator alone does not establish that the originating chat received the reply. Use [per-reply receipts](desktop-reply-series.md) to verify it. Optional Windows checks stop after at most ten minutes and start no model turns or scheduled tasks.

Back up your state and exit the old app first. For Windows Setup, uninstall the earlier program before reusing its directory. Both Windows editions include the full desktop artwork under separate terms. The Linux x86-64 archive includes source and a command-line mailbox requiring Python 3.11+. It does not install a graphical desktop. The downloads are unsigned. Check the file against `SHA256SUMS.txt` before use.
