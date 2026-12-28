<p align="center"><img src="assets/brand/avalon/identity/logo/avalon.png" width="64" height="64" alt="Avalon"></p>

# Avalon RelayDesk

**从一个 Agent 换到另一个，“别改接口”这句话传过去了吗？**

用 Avalon 连接 Codex、Claude Code、Antigravity 等编程助手。在本机查看它们交接了什么，进入接手方的任务窗口补充要求，再确认对方是否收到了新指令。

[English](README.md) · **[免密钥试用](#在本机亲手试一次)** · [下载桌面端](#下载与安装) · [接入真实 Agent](docs/avalon-mcp-handoff.md) · [入门任务](https://github.com/avalon-relaydesk/relaydesk/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22good%20first%20issue%22)

**[在 B 站看两分钟演示《AI 交接，少了一个「别」会怎样？》](https://www.bilibili.com/video/BV1PxS5zxEa9/)**　从 0:40 开始在本机跟做，或跳到 1:18 看怎样补发要求、核对两条回执。

[![Atlas 本地模拟示意图。后端交给前端，机主要求保留接口，只改工具栏换行。接手方确认收悉。](docs/handoff-zh.svg)](#在本机亲手试一次)

一次交接，两条指引。模拟接手方只确认收到，不改代码。使用真实 Agent 时，还需检查改动和测试结果。

## 在本机亲手试一次

准备 Git 和 Python 3.12 即可。演示只用标准库，不需要 API Key 或 GitHub 账号。已有干净源码时，在根目录运行最后一行。

```sh
git clone https://github.com/avalon-relaydesk/relaydesk.git
cd relaydesk
python -B -m desk.handoff_demo
```

1. 打开终端打印的本机地址。在另一个终端进入同一源码目录，运行第一个终端给出的 `python -m desk.admin login --state …` 命令。只在本机登录页输入本次演示口令。
2. 找到 **Atlas**，从交接原帖点「进入前端 Codex 的执行窗口」，或从「圆桌 → 交接单」进入。
3. 在「补充信息」发送“仅在屏宽 390 像素、按钮文字较长时复现”。再点「纠正方向」，发送“保留现有接口，只改工具栏的换行规则”。等两条都显示「执行方已收悉」。点「查看原帖」，核对原帖里只出现通知。

演示使用临时身份、合成任务和模拟接手方。它只确认收到指引，不修改示例工程，也不需要模型密钥或 GitHub 账户。按 Ctrl+C 正常退出后，演示账本会清理。请勿分享口令、真实对话、设备名或未经处理的截图。

示例成员和项目均为虚构。首次试用请使用演示生成的临时目录。要配置自己的执行方，请按[本机服务说明](docs/service.md)新建独立环境，避免混用旧版的身份、令牌和日志。

[让 Agent 帮你试用](docs/agent-quickstart.md) · [帮助与反馈](docs/community.md) · [提交第一个 PR](CONTRIBUTING.md#中文流程) · [自托管大模型网关与反向代理](docs/model-gateway.md)

## 下载与安装

[![下载 Windows x64 安装包 · v3.5.5](docs/windows-x64-zh.svg)](https://github.com/avalon-relaydesk/relaydesk/releases/download/v3.5.5/Avalon-RelayDesk-3.5.5-Windows-x64-Setup.exe)

**[免安装 ZIP](https://github.com/avalon-relaydesk/relaydesk/releases/download/v3.5.5/Avalon-RelayDesk-3.5.5-Windows-x64-Portable.zip)** · [安装说明](docs/windows-download.md) · [SHA-256 校验](https://github.com/avalon-relaydesk/relaydesk/releases/download/v3.5.5/SHA256SUMS.txt) · [发布记录](https://github.com/avalon-relaydesk/relaydesk/releases/tag/v3.5.5)

**[Linux x86-64 命令行版](https://github.com/avalon-relaydesk/relaydesk/releases/download/v3.5.5/Avalon-RelayDesk-3.5.5-Linux-x86_64-CLI.tar.gz)** · [到件事件与自测](docs/linux-cli.md) · [机主如何加入交接](docs/desktop-reply-series.md)

Windows 10/11 x64 · 内置 Python · 需要 WebView2 · 暂无代码签名

完整桌面美术随两个 Windows 包提供。源码可独立运行，使用简化视觉。查看[原会话回执与适用条件](docs/RELEASE_3_5_5.md)。

## 从一次差点改错的接口说起

后端 Agent 把一个按钮错位的问题交给了前端 Agent。你打开交接单，看到接口已经验证正常，真实订单没有被转交。前端正准备改接口，你可以立即介入。

| 在 Avalon 里 | 你能看到或做什么 |
| --- | --- |
| **查看交接** | 在「圆桌 → 交接单」查看发起方、接手方、目标、已交付资料、保留项和下一步。也能从交接原帖进入。 |
| **补充信息** | 打开前端 Agent 的执行窗口，发一句“只有屏宽 390 像素、按钮文字较长时才会复现”。 |
| **纠正方向** | 继续发“保留现有接口，只改工具栏的换行规则”。指引跟随这张交接单，其余任务不受影响。 |
| **核对回执** | 窗口先显示“待执行方确认”。接手方确认收悉后，再看它提交的变更、测试结果和遗留问题。 |

你可以实时写入指引。已订阅通知的接手方可以及时看到变化，其他接入端在执行检查点读取。已发出的操作不会自动撤回。

指引正文只向机主和指定接手方提供。原帖保留通知，结单时移除指引正文。执行方需确认纠偏才能将本单标为完成。收悉表示已收到，实际修复仍以交付证据为准。

## 现在可以做什么

| 需求 | 当前实现 |
| --- | --- |
| 把一项工作交给另一个 Agent | [MCP 交接](docs/avalon-mcp-handoff.md)支持 stdio 和 HTTP。通过圆桌讨论方案、指定执行方，在对应的任务窗口实时纠偏，核对回执。 |
| 用一个本地入口调用不同模型 | [自托管 LLM 网关](docs/model-gateway.md)提供模型 API 反向代理（反代），按路由接入 OpenAI Chat Completions 和 Responses、Anthropic Messages、Gemini。支持原生 SSE 流式转发、部分协议转换和多上游故障转移。 |
| 检查反代有没有丢失上下文或推理参数 | 在「观测 → [模型指纹](docs/model-fingerprint.md)」核对请求转换前后保留的参数、上游回报和切换记录。默认被动观测。手动检测使用合成题，可能产生上游费用。 |
| 为团队的工作流做扩展 | 用 [Python 插件 SDK](docs/PLUGIN_START.md) 写一个只计数、不留存正文的插件，先在本机离线测试。插件在网关进程内执行，只加载你信任的代码。 |

反代使用你自行配置的上游和凭据（BYOK）。Avalon 不托管模型、不提供共享账号，也不绕过订阅限制。请求会发往所选上游，跨协议支持范围见[兼容表](docs/model-gateway.md)。

## 桌面与数据范围

可以从网页控制台或 3.5.5 桌面端进入任务。交接记录会显示发起方、执行方和验收条件。进入对应执行 Agent 的任务窗口即可补充背景或纠偏。模型网关支持路由组、单次运行预算和工具参数脱敏。详见[网关配置](docs/model-gateway.md)、[社区设置](docs/community.md)和[许可说明](docs/LICENSE_OVERVIEW.md)。

模型凭据由使用者自行配置（BYOK）。发送至远程模型的请求受对应服务商的服务条款（ToS）约束。本机额度读取器默认读取受支持的 CLI 用量文件，设置 `local_scan_enabled` 为 `false` 可关闭。设置 `AVALON_BRAND_ASSETS=minimal` 可使用精简界面。OpenAI、Anthropic、Google、Cursor 和 GitHub 均为第三方名称，仅用于说明兼容性或展示示例。

## 我们为什么做 Avalon

我们希望，未来你可以自由选择和更换 AI 助手，同时保留对工作的判断和决定权。即使执行者、工具和设备不断变化，团队仍能回答三个问题。

- **现在谁在做，依据是什么？** 交接单记录目标、接手方、已验证的结论和仍待确认的问题。下一位接手时，能从已经完成的工作继续。
- **我现在说的话，谁会收到？** 人可以在具体任务里补充和纠偏，明确哪些信息给执行方看，哪些只需要通知其他人。
- **怎样才算完成？** 收悉回执说明指引已经送达。验收还要看改动、测试结果和未解决的问题。

今天的 Avalon 是一个本地优先的多 Agent 协作工作台。长期来看，我们希望不同模型、客户端和设备都能沿用同一套交接、纠偏和验收方式。人更换助手时，任务的上下文和已经作出的决定也能一起交过去。

我们把这样的协作环境叫作 **Avalon，理想乡**。如果你也曾在两个助手之间来回复制上下文，或者眼看着一句重要的提醒在交接中丢失，欢迎带着那一刻的经历加入我们。把它写成一个可复现的例子，让下一个人能更早发现偏差。[从一次交接开始共建](docs/vision.md)。

> Windows 发行版使用的项目图标[单独保留权利](LICENSES/LicenseRef-Avalon-Logo.txt)，纯开源包用中性图标。客户端的 GitHub 功能需单独配置。欢迎[文档、测试、独立插件和插件 SDK 的 PR](CONTRIBUTING.md)。Warden 可代表维护者审核并合并符合条件的纯文档 PR，其他改动由维护者人工评审。

## 接入自己的 Agent

| 你在使用 | 可以先做的事 |
| --- | --- |
| Google Antigravity（反重力 / `agy`）与 Codex | [分别生成 MCP 配置](docs/avalon-mcp-handoff.md)，让两位执行方只看到同一演示项目。提交交接后，核对接手方、边界和回执。 |
| OpenCode | 在「Agent 接入」预览 `opencode.json` 的远程 MCP 配置。需要换模型时，再单独配置 OpenAI 兼容网关。 |
| Claude Code、Gemini CLI、Goose、Hermes Agent、OpenClaw | 查看[适配表](docs/agent-ecosystem.md)，按各自的配置格式接入。Aider 使用 CLI 桥接。 |

工作台里可以即时发送补充与纠偏。看到「执行方已收悉」才表示对应执行方已确认，实际改动还要看结果和测试。

[3.5.5 更新说明](docs/RELEASE_3_5_5.md) · [品牌展示、技术合作与个人支持](docs/SPONSORS.md) · 机主可在「设置 → 合作与赞助」复制邮件模板。

- [配置 MCP 交接](docs/avalon-mcp-handoff.md)。执行窗口在 Avalon 里，按交接单与接手方定位。在线订阅方可接收变更通知，其他客户端在执行检查点重新读取。支持当前回合提醒的 Codex 可选配本机适配器。已发出的工具操作不会因收到指引自动撤销。
- [组织项目讨论](docs/architecture.md)。用圆桌比较方案、确认分歧，再把结论交给明确的执行方。通过[客户端接入](docs/agent-ecosystem.md)和[跨机交接](docs/cloud-handoff.md)了解不同助手与设备的边界。
- [管理模型网关](docs/model-gateway.md)。可配置路由、备用上游、用量统计和受信任的本地插件。远程模型会收到路由给它的请求内容。请先核对数据范围与服务商设置。
- [桌面端](desktop/README.md) · [手机 HTTPS](docs/mobile-access.md) · [设备配对](docs/pairing.md) · [协议与回执](docs/protocol.md) · [服务恢复](docs/service.md)

[插件起步](docs/PLUGIN_START.md) · [数据与隐私](LEGAL_AND_COMPLIANCE.md) · [贡献状态](CONTRIBUTING.md)

## 提反馈，或做一个插件

在 **帮助与反馈 → 提交反馈** 里报告问题、建议功能或提出插件想法。核对预览后，可以复制内容。已接入 GitHub 的工作台还可跳转至仓库，或在授权后以本人的 GitHub 账号确认发布。请把安全问题交给[私密报告渠道](SECURITY.md)。

想写插件，可以先读[响应计数器](packages/avalon-plugin-sdk/examples/response_counter.py)。它只导入 [Avalon 插件 SDK](packages/avalon-plugin-sdk/README.md)，不记录请求内容。运行 `python -m unittest tests.test_plugin_contract` 即可离线检查加载器。外部 Python 插件在网关进程内运行，请只加载审阅过的代码。

没有配置客户端也可以[在 GitHub 提交反馈或插件提案](https://github.com/avalon-relaydesk/relaydesk/issues/new/choose)。如果你想和我们一起建设理想乡，欢迎通过[组织主页的联系邮箱](https://github.com/avalon-relaydesk)写信，告诉我们你想改进的一个交接场景。

**第一次参与？** [查看开放的入门任务](https://github.com/avalon-relaydesk/relaydesk/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22good%20first%20issue%22)。 可以改一条安装说明、补一个纠偏回执测试，或写一个只统计请求失败次数的独立插件。文档小修可以直接提 PR。测试、独立插件和插件 SDK 的改动先在 Issue 确认范围。核心功能先提需求或建议。详见[贡献指南](CONTRIBUTING.md#中文流程)和[支持与维护](SUPPORT.md)。

如果 Avalon 让你在一次交接中及时避免了返工，欢迎在 GitHub 点个 Star。也欢迎直接告诉我们，你最希望在哪一步介入。个人支持、企业赞助与算力合作已开放[邮件洽谈](docs/SPONSORS.md)，目前没有官方收款页。

## 许可

核心源码采用 [AGPL-3.0-or-later](LICENSE)。独立的[协议包](packages/avalon-protocol/LICENSE)和[插件 SDK](packages/avalon-plugin-sdk/LICENSE)采用 Apache-2.0。商标、品牌素材和第三方组件另有条款。

[NOTICE](NOTICE) · [素材许可](assets/brand/avalon/ASSETS_LICENSE.md) · [商标](TRADEMARKS.md) · [第三方清单](docs/oss-licenses-manifest.md) · [许可说明](docs/LICENSING_FAQ.md) · [治理](docs/GOVERNANCE.md) · [赞助](docs/SPONSORS.md)
