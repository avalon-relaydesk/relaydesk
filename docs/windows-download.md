# Avalon RelayDesk 3.5.3 · Windows x64

[下载与校验 / Downloads](https://github.com/avalon-relaydesk/relaydesk/releases/tag/v3.5.3) · [源码 / Source](https://github.com/avalon-relaydesk/relaydesk/tree/v3.5.3) · [English](#english)

## 中文

安装版和免安装版均含 50 份独立美术。美术与项目图标有单独的使用条件，见包内 `resources/assets/brand/avalon/ASSETS_LICENSE.md`。原会话回执需在已有 Codex 会话中手动启用，见[步骤](https://github.com/avalon-relaydesk/relaydesk/blob/v3.5.3/docs/RELEASE_3_5_3.md)。

适用于 Windows 10/11 x64。安装版和免安装版均内置 Python 3.13.17。桌面窗口使用 [Microsoft Edge WebView2 常青版运行时](https://developer.microsoft.com/microsoft-edge/webview2/)。若系统缺少此组件，请从微软安装，随后重新打开 Avalon。

1. 先退出旧的 Avalon，包括系统托盘中的实例。已有工作台请先备份个人状态目录。只选以下一种方式。
   - **安装版**　打开 `Avalon-RelayDesk-3.5.3-Windows-x64-Setup.exe`，按向导安装，从开始菜单打开 **Avalon RelayDesk**。
   - **免安装版**　将 `Avalon-RelayDesk-3.5.3-Windows-x64-Portable.zip` 完整解压到可写目录，双击 `Avalon RelayDesk\Avalon.exe`，保留旁边的 DLL 和 resources 目录。
2. 等待工作台连接本机服务。若启动页显示服务未运行，点击启动本机服务。默认工作台地址为 `http://127.0.0.1:8765`，MCP 端口为 8775，本地协调服务端口为 8779。请勿将这些端口暴露到公网。
3. 看到登录页后，本机机主可从开始菜单打开 **Avalon Login**，免安装版双击同目录的 `Avalon Login.cmd`。先停止屏幕共享，在本机确认显示口令，只粘贴到本机工作台的「个人口令」框，然后关闭口令窗口。请勿把口令发给他人或附在反馈中。
4. [连接执行 Agent](https://github.com/avalon-relaydesk/relaydesk/blob/v3.5.3/docs/avalon-mcp-handoff.md) 后，打开交接任务，向接手方补充一条约束。收悉后再核对改动和测试结果。真实客户端、模型服务和访问凭据由你自行配置。

**安全与校验**　此版本未使用 Windows 代码签名证书，系统可能显示未知发布者。请只从上方发布页下载，使用 PowerShell 查看文件的 SHA-256，与同页 `SHA256SUMS.txt` 中对应文件名逐字比对。遇到不一致请停止。校验值用于核对文件完整性，无法证明发布者身份。无需关闭安全防护。

```powershell
Get-FileHash -Algorithm SHA256 -LiteralPath .\Avalon-RelayDesk-3.5.3-Windows-x64-Setup.exe
```

**隐私与卸载**　程序会在本机探测可用的 Agent。两个版本默认共用 `%LOCALAPPDATA%\Avalon\.relay`，其中可能含配对密钥、令牌和任务记录。免安装版也会在此设备保存状态。使用 `AVALON_STATE_DIR` 可指定独立目录。此版本默认不注册开机任务，局域网对等监听默认关闭；需要跨机配对时，可在受信任的私网中为启动进程设置 `AVALON_ENABLE_LAN_PEER=1`。`AVALON_DISABLE_LAN_PEER=1` 优先关闭监听。

从系统托盘退出后，可在 Windows 设置的应用列表卸载安装版，或移除免安装版的程序目录。两者都保留上述个人状态。安装版程序位于 `%LOCALAPPDATA%\Programs\Avalon RelayDesk`。再次安装前，请先卸载同路径的旧版。

## English

Both packages include 50 artwork files. See resources/assets/brand/avalon/ASSETS_LICENSE.md for artwork and icon terms. [Origin receipts](https://github.com/avalon-relaydesk/relaydesk/blob/v3.5.3/docs/RELEASE_3_5_3.md) require an explicit pull in the original Codex chat.

On Windows 10/11 x64, exit any existing copy from the system tray and back up your state. Choose the per-user Setup executable or extract the entire Portable ZIP to a writable directory and open `Avalon.exe`. Keep the DLL and resources folder next to it. Both editions include Python. If your PC needs [WebView2 Evergreen](https://developer.microsoft.com/microsoft-edge/webview2/), install it from Microsoft first.

This build is unsigned. Windows may show an unknown publisher. Compare the SHA-256 of your chosen file with `SHA256SUMS.txt` on the release page before running it. The PowerShell example above checks Setup. A matching checksum verifies file integrity only. Keep Windows security protections enabled.

Open Avalon RelayDesk from Start. Start the local service if prompted. The workspace, MCP endpoint and coordinator use loopback ports 8765, 8775 and 8779. Avalon discovers local agent tools. Configure your own [clients](https://github.com/avalon-relaydesk/relaydesk/blob/v3.5.3/docs/agent-ecosystem.md), credentials and providers as needed. Neither edition registers a login task. LAN peer listening stays off unless you set `AVALON_ENABLE_LAN_PEER=1` on a trusted network.

At the login screen, the local owner can open **Avalon Login** from Start or `Avalon Login.cmd` next to the portable app. Stop screen sharing first. Confirm locally, paste the key only into your own Avalon window and close the prompt. Never share the key in a report.

Both editions use `%LOCALAPPDATA%\Avalon\.relay` unless overridden with an absolute `AVALON_STATE_DIR` path. Keep that directory private. Quit from the tray before uninstalling via Windows Settings or removing the extracted portable files. Uninstalling preserves your tasks, settings and credentials.

[Report a problem / 提交反馈](https://github.com/avalon-relaydesk/relaydesk/issues/new/choose) · [Build instructions / 构建说明](https://github.com/avalon-relaydesk/relaydesk/blob/v3.5.3/docs/windows-build.md)
