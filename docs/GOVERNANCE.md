# Avalon governance · 谁可以合入改动

## 提需求与参与开发

想让 Avalon 在交接时多提醒你一次，或遇到模型路由异常，直接[提交 Issue](https://github.com/avalon-relaydesk/relaydesk/issues/new/choose)。说明要解决的问题、预期结果和可复现步骤即可。无需加入组织或提交代码。请用虚构示例，安全问题走[私密报告](../SECURITY.md)。

**本阶段接受文档、测试、独立插件示例及插件 SDK 的外部 PR。** 小幅文档修正可直接提交。测试、插件和 SDK 请先在 Issue 确认目标和验收方式。具体文件范围见[贡献指南](../CONTRIBUTING.md)。

核心、独立协议、供应链、发布、安全、治理、法律及品牌文件暂由维护者负责。核心改动请先提需求或设计建议，待权利范围和额外授权确认后再开放代码合入。

## 维护者如何评审

1. 核实最新提交、关联 Issue 和授权范围。新增、移动、重命名和删除都要检查。不要依赖 PR 标题、文件扩展名或 AI 的自述。
2. 核对作者是否有权提交、第三方声明及对应许可。个人和企业贡献协议仍为草案，不在 GitHub 收取签名。无法确认来源或权利的补丁暂缓处理。
3. 阅读完整差异，复核隐私、依赖和行为。外部插件与测试都是可执行代码。在隔离环境复现，确认未引入敏感读取、网络访问、越权交接或绕过网关限制的行为。不要在带有密钥的维护环境运行陌生补丁。
4. 外部 PR 须通过 `Avalon contribution scope` 并由维护者人工批准。检查只核对文件范围和声明。维护者仍要查看测试证据及实际内容。新提交需要重新复核。合入后核实主分支结果，在 Issue 说明验证和已知限制。
5. 维护者与受控的组织发布应用保留直接发布路径。日常社区贡献走 PR。无人值守合并、自动签约和按赞助额排序均未启用。

## 授权与独立性

贡献者保留著作权，文档与测试使用 AGPL-3.0-or-later，独立插件 SDK 和其示例使用 Apache-2.0。贡献清单不授予额外的闭源再许可权。将来制作不同许可的版本时应逐文件核对，必要时取得单独许可或排除相应改动。参见[许可范围](LICENSE_OVERVIEW.md)、[个人协议草案](CLA.md)和[企业协议草案](CCLA.md)。

提出问题、贡献代码或[洽谈赞助](SPONSORS.md)都不自动获得组织席位、发布权限或技术决策权。没有对外承诺的响应时限。商业和授权材料请保留在双方确认的私密通道中。

## English summary

Anyone can submit an issue. External PRs are open for documentation, tests, standalone plugin examples and the plugin SDK. Please discuss core and protocol changes first. The scope check reads metadata only. A maintainer reviews provenance, privacy, the actual diff and test evidence before approving a merge. The owner and designated publisher retain a direct release path. No automatic merge or CLA signing is enabled.

Contributors retain copyright. Each accepted path follows the license listed in [Contributing](../CONTRIBUTING.md). Alternative licensing requires a separate rights review. Sponsorship never buys review priority, approval, access or changes to provider routing.
