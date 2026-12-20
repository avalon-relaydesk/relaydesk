# 支持 Avalon · Sponsor Avalon

**开放个人、企业和算力赞助洽谈。当前没有官方收款页。**

Avalon 想让人看清 Agent 之间正在交接什么，并在接手方执行时及时补充与纠偏。我们希望优先把支持用在跨客户端兼容测试、可复现的问题排查和独立插件示例上。

## 从工作台发起洽谈

机主在 **设置 → 合作与赞助** 选择方向，复制模板，再到 [Avalon 组织主页](https://github.com/avalon-relaydesk) 找公开邮箱。也可按 Ctrl+K 搜索“赞助”。在自己的邮件应用里填写、复核、发送。模板没有附带本机身份、对话、用量或配置。请勿在公开 Issue 中留下联系方式。

**个人支持**　开放意向登记。还没有经核验的收款页，请勿向自称代表项目的人转账。

**品牌展示**　供应商列表下方保留一个独立位置。没有在投品牌时，那里只有合作入口。付费内容标明“广告 · 付费赞助”，显示品牌、简短说明和需主动打开的官网。展示不改变供应商列表、推荐顺序、模型路由或默认选择。页面不加载第三方图片、脚本或跟踪像素。点开官网后，访问受该网站的隐私规则约束。

**如何隐藏**　点击展示旁的「隐藏」，或在「设置 → 合作与赞助」勾选隐藏。此选择仅保存在当前浏览器或客户端。纯净模式和服务端 `AVALON_HIDE_SPONSORS=1` 优先。即使隐藏了展示，仍可从设置查看联络方式。

## 怎么联系

前往 [Avalon 组织主页](https://github.com/avalon-relaydesk)，使用主页列出的公开联络邮箱。建议邮件主题写成 `Avalon 赞助洽谈｜个人支持`、`Avalon 赞助洽谈｜企业合作` 或 `Avalon 赞助洽谈｜算力支持`。

| 希望支持的方式 | 第一封邮件只需说明 |
| --- | --- |
| 个人支持 | 最想支持哪项工作，以及是否希望在官方赞助页开放后收到链接。 |
| 品牌展示 | 品牌名称、官网、拟用短句、计划起止日期和预算范围。请先说明与开发者的关系。 |
| 企业合作 | 希望解决的兼容性或维护问题、合作周期、是否希望公开致谢。 |
| 算力支持 | 可提供的模型类型、测试额度范围、有效期、地域和使用限制。请勿发送 API 密钥。 |

也可以直接用下面这两句话写信。

> 我希望支持 Avalon 的跨客户端交接测试。希望优先验证切换 Agent 后，任务约束和纠偏回执能否保留。请告诉我目前可参与的方式。

**当前仅接受洽谈。** 请勿向评论、私信或邮件中的个人二维码转账。第一封邮件无需附付款凭证、合同、证件、客户资料、真实对话或密钥。今后如开放收款，核实后的官方入口会同时出现在本页及 GitHub 仓库的 Sponsor 按钮中。

## 合作原则

- 赞助和 Star 始终自愿。下载、功能、许可证、合入和评审顺序都不与赞助挂钩。商业许可需[单独协商](COMMERCIAL_LICENSE.md)。
- 算力合作只讨论公开问题与隔离测试。维护用额度与用户自己的模型调用分开。不会把用户任务或私密工单交给赞助方。赞助方不能控制默认路由，也不能影响漏洞披露。
- 经双方同意后才公开致谢。有偿展示须披露合作关系。提出合作意向不会产生收费、展示或服务承诺。

## 审核与撤下

仅由维护者在核对主体、授权、实际落地页、文案、期限及适用规则后，通过代码审查设置 `desk/partnerships.py` 内的一条 `PLACEMENT` 和对应的 `APPROVED_LINKS`。审核记录与合同另行保管，不进公共仓库。首次发布保持空位。无需向用户推送配置。

- 文案限品牌名 40 字、说明 90 字。官网必须是逐条核准的完整 HTTPS 地址，不带账号、查询参数或片段。桌面端还要核对原生外链许可。禁止跳转中转页、推广跟踪和收集凭据。
- 按 UTC 自开始日零点展示，到结束日零点撤下，一次至多 90 天。更新前使用隔离测试核实显示、隐藏、到期和无外部请求。撤下时清空记录和许可链接并发布修订。已离线的旧版本需更新、切换纯净模式或等本地到期。
- 只洽谈公开展示、项目维护和独立测试资源。合作方不会得到人员名单、任务内容、调用数据、调度或合入权限。

## Sponsorship inquiries

Choose **Settings → Partnerships** to copy an email template. Use your email app to contact the organization. The optional Providers placement is separate from model selection. A paid message must be labeled “Ad”, use a reviewed HTTPS link, and expire within 90 days. Select **Hide** or enable clean mode. No third-party images, scripts or tracking pixels load with the placement.


**We welcome inquiries about individual support, company sponsorship and dedicated testing credits. No payment page is active.** Use the public email on the [Avalon organization profile](https://github.com/avalon-relaydesk). Put `Avalon sponsorship` in the subject. Tell us which work you would like to support, the form of support and any constraints.

Please do not send funds, API keys, personal records, contracts or customer data in an introductory message. A verified payment destination will be listed here and in the repository's Sponsor button when available.

Sponsorship does not confer a proprietary license, access to user data, control over model selection or priority in code review. We keep project testing credits separate from user workloads. We disclose paid placements and ask before publishing acknowledgments.

[Governance](GOVERNANCE.md) · [Commercial licensing](COMMERCIAL_LICENSE.md) · [Status history](SPONSORS_CHANGELOG.md)
