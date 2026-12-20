# Choosing the right license · Avalon 许可说明

[简体中文首页](../README.zh-CN.md) · [English](../README.md) · [Questions](LICENSING_FAQ.md)

### 先看你要使用哪部分

| 你使用的部分 | 当前仓库所附条款 | 交付时请检查 |
| --- | --- | --- |
| 桌面端、网页、服务端和网关核心 | [GNU AGPL-3.0-or-later](../LICENSE) | 保留版权与许可证。发布修改版时标出修改与日期。交付二进制时按相应条款提供对应源码和必要的构建材料。 |
| 独立协议包 | [Apache-2.0](../packages/avalon-protocol/LICENSE) | 分发时附许可证，保留适用声明，注明修改，按第 4 条处理 NOTICE。 |
| 独立插件 SDK | [Apache-2.0](../packages/avalon-plugin-sdk/LICENSE) | 同上。请另外核对插件本身的依赖、复制的代码及同核心的结合方式。 |
| 网页第三方库与字体 | [MIT 及 Markdown 的 BSD-3-Clause 声明](../web/vendor/LICENSES.txt)及 [SIL OFL 1.1](../assets/brand/avalon/ASSETS_LICENSE.md) | 保留上游版权和许可证，修改字体时检查保留字名限制。 |
| Avalon 应用标识 `assets/brand/avalon/identity/logo/avalon.png` | [LicenseRef-Avalon-Logo](../LICENSES/LicenseRef-Avalon-Logo.txt) 单独保留权利 | 纯开源发行时剔除原图及其派生图标，使用 AGPL 下的中性图形。参见[打包与核验](../assets/brand/avalon/ASSETS_LICENSE.md#building-without-the-logo)。 |
| 项目名称、角色及场景图 | [商标说明](../TRADEMARKS.md)及[素材说明](../assets/brand/avalon/ASSETS_LICENSE.md) | 源码许可不授予商标权或品牌背书。本版未附角色、场景和吉祥物原图。 |

**网络服务。** 如果你修改了受 AGPL 约束的程序，修改版支持远程网络交互，须依第 13 条向与该版本远程交互的所有用户显著提供免费获取相应源码的机会。为每个部署版本提供可访问的源码链接、所需脚本和本地修改。一个不含这些修改的上游首页链接不足以交代所部署的版本。[AGPL 原文](https://www.gnu.org/licenses/agpl-3.0.html)

**商业使用。** 可以依适用开源条款用于商业场景。另行商业许可适用于希望协商不同条款且权利人有权许可的部分。这里没有报价、付款入口或已生效的商业豁免。[商业授权说明](COMMERCIAL_LICENSE.md)

**参与开发。** [个人贡献协议](CLA.md)和[企业贡献协议](CCLA.md)是供审阅的草案，拟保留贡献者著作权。普通使用、下载和提交问题都不需要签署。请勿将身份文件、工作邮箱或签字页发到公开 PR。

### English summary

Core code is offered under AGPL-3.0-or-later. The two independent Apache-2.0 packages are scoped by their own LICENSE files. Preserve the vendor and font notices. If you modify the covered program and it supports remote network interaction, prominently offer all users interacting with that version remotely the corresponding source for free under AGPL Section 13. Distribution obligations also apply separately. A plugin's legal treatment depends on how it is built and combined. See [NOTICE](../NOTICE), the [dependency inventory](oss-licenses-manifest.md) and [path mapping](../REUSE.toml).

The application logo, `assets/brand/avalon/identity/logo/avalon.png`, is separately reserved under [LicenseRef-Avalon-Logo](../LICENSES/LicenseRef-Avalon-Logo.txt). Exclude it and icons derived from it from Pure FOSS bundles. The neutral SVG symbols and fallback generator remain under AGPL-3.0-or-later.

The executed agreements and applicable licenses control. This summary does not alter previous grants, license third-party material, activate contributor signing, or promise a license change at any star count.
