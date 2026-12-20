# Licensing questions · 使用与二次开发

[License map](LICENSE_OVERVIEW.md) · [GNU AGPL](../LICENSE) · [Apache License](../packages/avalon-plugin-sdk/LICENSE)

### Does using Avalon make everything in my workspace public?

Merely running an unmodified tool does not, by itself, require publication of unrelated inputs or other independent programs. Keep credentials, conversations and proprietary data out of public source archives. Check modifications, distribution and network use separately.

### Can I host a modified version for a team?

Yes, subject to the license. For an AGPL-covered modified version with remote interaction, make the corresponding source available without charge to every user who interacts remotely with that version. This can include internal users. Give users a prominent link that works with their access level. Offer the deployed revision, local changes and required build and installation materials. See [AGPL §§1, 5, 6 and 13](https://www.gnu.org/licenses/agpl-3.0.html).

### Can I ship an independent plugin or build an MCP client?

The protocol package and plugin SDK carry [Apache-2.0](https://www.apache.org/licenses/LICENSE-2.0). A separate project using those packages can choose terms compatible with its actual dependencies. Importing the core, copying protected portions, or combining components into one program can change the analysis. A protocol boundary, Python module name or process boundary alone cannot settle that question. The AST check detects imports. It cannot resolve legal classification.

### Can we charge for services or distribution?

The code licenses allow commercial activity under their terms. A separate commercial agreement could cover additional permissions where the licensor has the rights. No fee buys an exception to someone else's license. Support, marks and artwork require their own review.

### How do I reuse the visual identity?

Use your own name and icons for an independently distributed fork. Keep attribution and the upstream license notices. The standard source tree includes the project logo at `assets/brand/avalon/identity/logo/avalon.png`. All rights reserved. The [LicenseRef-Avalon-Logo notice](../LICENSES/LicenseRef-Avalon-Logo.txt) grants no additional rights to it. Character, scene and mascot WebP files are omitted. Earlier grants remain subject to their original terms. See [trademarks](../TRADEMARKS.md).

### How do I build without the Avalon logo?

Follow the [Pure FOSS packaging and verification steps](../assets/brand/avalon/ASSETS_LICENSE.md#building-without-the-logo). Exclude `avalon.png` and any icons derived from it. Generate desktop icons in a clean build with `AVALON_FOSS_BRAND=1` to select the neutral fallback. Setting `AVALON_BRAND_ASSETS=minimal` alone leaves the application logo available.

### Is a star, payment, account or signature required for the demo?

No. The local demo accepts human instructions and simulates a recipient offline. GitHub integration is optional. The [contributor agreements](CLA.md) are draft instruments for contributions. Do not send signatures in comments.

### 中文速查

- 仅使用工具通常不会让自己的独立项目自动适用 AGPL。修改后提供远程交互服务、分发源码或交付安装包时，应分别核对义务。
- 可先从 Apache-2.0 的协议包和插件 SDK 入手，保留要求的版权声明。和核心组合时逐项判断范围。
- 商用并不自动触发付费。需要不同条款时，先确认相应代码的著作权和再许可权限。没有任何 Star 数量会自动改变许可证。
- 项目标识 `avalon.png` 单独保留权利。纯开源发行包应剔除原图及由它生成的图标。请按[打包说明](../assets/brand/avalon/ASSETS_LICENSE.md#building-without-the-logo)生成并核验成品。
