# Avalon RelayDesk 3.5.2

[中文](#中文) · [English](#english) · [Agent compatibility](agent-ecosystem.md) · [Sponsorship](SPONSORS.md)

## 中文

### Codex 重置后，什么时候能看到新额度？

在 **订阅额度 → Codex** 查看最近上报时间。启用本机只读探针，且会话中有可用的用量记录时，Avalon 显示记录中的额度和时间。工作台刷新不会向模型发起请求，也不会把扫描时间冒充上报时间。缺少时间的记录会显示时间未知。来自网关响应头或自设预算的数字另有来源。

在服务端重置额度后，旧记录可能暂时保留。可以先在 Codex 自身的用量页核对。等 Codex 正常工作时写入新的用量记录，再点 **刷新探针**。悬浮窗下次读取时也会重新取值。无需为了检查额度专门发送一次付费请求。若时间已更新而两个客户端仍有差异，请核对账户和额度窗口。反馈时仅提供版本、窗口长度和脱敏后的时间，不要上传会话文件。

### 一封邮件谈合作

机主打开 **设置 → 合作与赞助**，选择品牌展示、技术合作、测试资源或个人支持，复制模板。通过 [Avalon 组织主页](https://github.com/avalon-relaydesk) 公布的邮箱联系。没有启用收款。

在 **模型网关 → 供应商** 列表后预留一个独立位置。本版没有广告商。合作展示可以隐藏，付费文案必须注明“广告”。[了解审核与撤下](SPONSORS.md)。

### 自己验证一次交接

从[演示](agent-quickstart.md)开始，检查任务边界，给接手方补一条背景，再发送一次纠偏。收到确认后，请继续检查实际改动和测试结果。接入真实客户端可参考 [Codex 与反重力](avalon-mcp-handoff.md) 和 [OpenCode 等适配方式](agent-ecosystem.md)。

## English

- **Codex quota.** A locally reported limit shows the sample time when available. Refresh rescans local records and invalidates the floating panel's cached quota. A reset can precede the next usage record. Check Codex directly in the meantime. A refresh never starts a model request.
- **Partnerships.** Owners can copy an email template in Settings. The Providers tab has one hideable placement. No advertiser, payment page or tracking code is active. The organization profile lists the public contact email.
- **Agent handoffs.** Try the [local sample](agent-quickstart.md) before configuring Codex, Google Antigravity (agy), OpenCode or other clients. A receipt confirms that the receiving agent read your guidance. Verify the resulting work separately.

This is a source update. Review the [license boundaries](LICENSE_OVERVIEW.md) and [desktop build instructions](../desktop/README.md) before distributing a build.
