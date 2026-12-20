# Avalon 内的反馈与 GitHub 连接

[返回项目首页](../README.zh-CN.md) · [贡献指南](../CONTRIBUTING.md) · [安全报告](../SECURITY.md)

## 使用者

如果只想反馈问题或提出插件想法，可以直接[选择 GitHub 模板](https://github.com/avalon-relaydesk/relaydesk/issues/new/choose)。合作与非公开联络请使用[组织主页列出的邮箱](https://github.com/avalon-relaydesk)。邮件中请勿附带密钥、聊天记录和配置文件。

选择 **帮助与反馈 → 提交反馈**。选择报告问题、功能建议或插件提案，写下标题和正文，点「预览反馈」。可以回去修改，也可以复制。

- **没有仓库地址**时，草稿只在本页。关闭对话框可以继续编辑，刷新、退出或重新登录前请先复制。设备之间不会同步。
- **只连接仓库网址**时，点「前往 GitHub 提交」选择模板，再粘贴已审阅的内容。跳转链接不附带草稿、设备信息或日志。打开页面后仍需在 GitHub 确认提交。
- **已启用应用内提交**时，点「连接 GitHub」，在 GitHub 核对应用、权限与设备码。回到 Avalon，核对目标仓库、账号和预览，点「以 @账号 身份发布 Issue」。看到编号后可打开对应 Issue。遇到连接中断先检查仓库，避免重复。
- **安全漏洞**走私密渠道。这个选项不会开放普通 Issue 表单。若维护者未开通私密报告，请先确认一个可信的私密联系渠道。不要把漏洞细节、登录口令或未经处理的样本写进普通反馈。

反馈正文只来自你的输入。标题会加上 `[bug]`、`[idea]` 或 `[plugin]`。Avalon 不自动附带聊天、交接单、模型配置和运行日志。检查器会拦截一些常见的联系方式、路径或密钥格式，仍需你复核人名、客户信息、内部链接等内容。仓库读者可以看到发布者的 GitHub 身份和反馈。私有仓库日后可能公开。

在 **帮助与反馈 → 支持项目** 里可以自愿点 Star。已配置目标仓库时，普通主窗口首次成功登录后会邀请一次。跳过、关闭或按 Esc 都不影响使用。记录以浏览器存储和仓库为单位，清除本地数据、更换设备或使用新仓库后可能重新出现。直接打开交接原帖、独立悬浮窗、正在输入或清爽模式会避开邀请。程序不会代替访客、Agent 或安装脚本自动加星。

## 维护者配置

默认不连 GitHub。只在确认目标的中继进程设置以下环境变量，再启动该中继。示例为占位符，不要填写访问令牌或私钥。

| 环境变量 | 作用 |
| --- | --- |
| `AVALON_COMMUNITY_REPO` | `OWNER/REPOSITORY` 格式的 GitHub.com 项目。决定邀请、反馈、关于页的目标。只设该项即可使用网页跳转。 |
| `AVALON_COMMUNITY_CLIENT_ID` | 可选。支持 Device Flow 的 GitHub App 的公开 Client ID。不是 App ID 或 Client Secret。 |
| `AVALON_COMMUNITY_PRIVATE_REPORTING` | 可选。只有确认公开仓库已经启用私密漏洞报告并实际试过链接，才设为 `1`。私有测试阶段留空。 |

1. 先在 GitHub 仓库启用 Issues。私有仓库只有获准访问的人可以参与，私有阶段不应向无权用户分发该地址。关于页中的文档默认位于 `main`。
2. 如需客户端内完成操作，注册独立 GitHub App，开启 Device Flow，安装到经核实的目标仓库。授予用户权限 Starring 写、仓库权限 Metadata 读和 Issues 写。仅需网页入口时留空 Client ID。不得复用维护者、机器人或发布流水线的令牌。
3. 仅在受信任的中继上使用直连。Avalon 验证已登录的人类网页会话、请求来源、会话随机值、目标、账号与操作。中继使用 GitHub App 的用户访问令牌，实际能力受用户与应用共同权限限制。Agent 的中继 Bearer 凭据无法代发。
4. 设备授权与写操作分开。令牌只保存在中继进程内存里，授权后最长可用 15 分钟，不写入前端存储、账本或配置。断开连接、退出或关闭进程会清除本地关联。要撤销应用本身的 GitHub 授权，请到 GitHub 的应用设置处理。
5. 用受邀测试者分别验证仓库可访问、Star 按钮和 Issues 功能。登录后不得出现自动加星或自动发帖。未连接或授权失败时仍可单独使用网页入口。网页回退不会自动传递正文。若要停止社区功能，清除这三项后重启中继。

### 允许客户端直连的范围

主工作区只在回环或安全入口开放直接操作。使用手机 HTTPS 入口时沿用机主限制。公共或不受信任的中继建议只开网页跳转。客户端不应把本机登录口令交给 GitHub，也不要把自己的 GitHub 令牌粘贴进 Avalon。独立交接演示 `python -m desk.handoff_demo` 始终关闭远端连接。

## For users and operators

Open **Help & feedback** to draft a report, suggestion or plugin proposal. Preview it, remove private details, then copy it or choose a configured GitHub destination. Web links carry no draft text. Device login alone performs no write. Check your GitHub login and repository before confirming a star or posting an issue. Security reports stay out of the normal issue form.

The relay defaults to no GitHub target. Set `AVALON_COMMUNITY_REPO` for web links. Add a GitHub App Client ID in `AVALON_COMMUNITY_CLIENT_ID` only on a trusted relay with device flow enabled. The user token is held in relay memory for up to 15 minutes. Set `AVALON_COMMUNITY_PRIVATE_REPORTING=1` only after enabling and verifying private reports on the public repository. The standalone handoff demo disables GitHub access.

## GitHub 官方说明

[可接受使用政策](https://docs.github.com/en/site-policy/acceptable-use-policies/github-acceptable-use-policies) · [GitHub App 设备授权](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-a-user-access-token-for-a-github-app) · [Star 接口](https://docs.github.com/en/rest/activity/starring#star-a-repository-for-the-authenticated-user) · [创建 Issue](https://docs.github.com/en/rest/issues/issues#create-an-issue) · [私密漏洞报告](https://docs.github.com/en/code-security/how-tos/report-and-fix-vulnerabilities/report-privately)
