# Assets in this source edition

## Avalon application icon

The standard source tree includes one project logo, `assets/brand/avalon/identity/logo/avalon.png`. All rights reserved. [LicenseRef-Avalon-Logo](../../../LICENSES/LicenseRef-Avalon-Logo.txt) identifies this artwork separately from the software and fonts. This notice grants no permission to reuse the logo or icons made from it. It makes no claim of trademark registration.

The neutral menu controls, handoff symbol (`identity/logo/avalon-star.svg`), `web/mark.svg` and fallback code remain under GNU AGPL-3.0-or-later. The source tree omits original character, scene and mascot WebP files.

### Building without the logo

Use a fresh output path outside the checkout. From the repository root, create and check the Pure FOSS bundle.

```sh
python scripts/build_foss_bundle.py --out "../avalon-foss.zip"
python scripts/build_foss_bundle.py --verify-bundle "../avalon-foss.zip"
```

Exclude `avalon.png` and all copies of the logo from the distribution. For a desktop build, set `AVALON_FOSS_BRAND=1` before generating icons in a clean build directory. Check the installer and launcher for previously generated PNG, ICO or ICNS copies. `AVALON_BRAND_ASSETS=minimal` controls optional artwork and does not remove the logo. Environment flags alone do not strip files from an archive.

标准源码包含一个单独保留权利的项目标识 `identity/logo/avalon.png`。纯开源发行包应剔除这张图片及其派生图标，使用中性图形。请从干净的构建目录重新生成桌面图标，核对最终安装包。软件、字体与中性图形各自适用的许可保持不变。

### Earlier artwork

The source preview excludes `characters/saber/*.webp`, `scenes/*.webp` and `mascot/*.webp`. Only the separate project icon described above is included as original brand artwork.

The historical **Avalon Brand IP License** and references to CC BY-NC-SA 4.0 describe assets outside this distribution. Existing grants remain subject to their original terms. No new license to omitted assets is supplied. See the [scope notes](guidelines/ip-usage-guidelines.md) and [trademark policy](../../../TRADEMARK_POLICY.md).

Production reference only. Earlier project materials referenced VRoid Studio,
VRoid_V110_Female_v1.1.3.vrm and hinzka/52blendshapes-for-VRoid-face.
No VRM file, production model or facial shape dataset is included here.
See https://github.com/hinzka/52blendshapes-for-VRoid-face for upstream
information. No license to those absent files is offered here.

## 1. Typography Assets (`assets/brand/avalon/fonts/*.woff2`) — SIL OFL 1.1

All self-hosted variable font files under `assets/brand/avalon/fonts/` are open-source fonts licensed under the **SIL Open Font License, Version 1.1** (`SPDX: OFL-1.1`), allowing offline bundling and redistribution with Avalon:

| File | Upstream Project | Version / Source | Copyright | License |
| --- | --- | --- | --- | --- |
| `assets/brand/avalon/fonts/InterVariable.woff2` | `rsms/inter` (`https://github.com/rsms/inter`) | `v4.1` (`web/InterVariable.woff2`) | Copyright (c) 2016 The Inter Project Authors | SIL Open Font License 1.1 |
| `assets/brand/avalon/fonts/JetBrainsMono-Variable.woff2` | `JetBrains/JetBrainsMono` (`https://github.com/JetBrains/JetBrainsMono`) | `v2.304` (variable WOFF2 distribution) | Copyright 2020 The JetBrains Mono Project Authors | SIL Open Font License 1.1 |

### Verbatim SIL Open Font License, Version 1.1

```text
SIL OPEN FONT LICENSE Version 1.1 - 26 February 2007
-----------------------------------------------------------

PREAMBLE
The goals of the Open Font License (OFL) are to stimulate worldwide
development of collaborative font projects, to support the font creation
efforts of academic and linguistic communities, and to provide a free and
open framework in which fonts may be shared and improved in partnership
with others.

The OFL allows the licensed fonts to be used, studied, modified and
redistributed freely as long as they are not sold by themselves. The
fonts, including any derivative works, can be bundled, embedded, 
redistributed and/or sold with any software provided that any reserved
names are not used by derivative works. The fonts and derivatives,
however, cannot be released under any other type of license. The
requirement for fonts to remain under this license does not apply
to any document created using the fonts or their derivatives.

DEFINITIONS
"Font Software" refers to the set of files released by the Copyright
Holder(s) under this license and clearly marked as such. This may
include source files, build scripts and documentation.

"Reserved Font Name" refers to any names specified as such after the
copyright statement(s).

"Original Version" refers to the collection of Font Software components as
distributed by the Copyright Holder(s).

"Modified Version" refers to any derivative made by adding to, deleting,
or substituting -- in part or in whole -- any of the components of the
Original Version, by changing formats or by porting the Font Software to a
new environment.

"Author" refers to any designer, engineer, programmer, technical
writer or other person who contributed to the Font Software.

PERMISSION & CONDITIONS
Permission is hereby granted, free of charge, to any person obtaining
a copy of the Font Software, to use, study, copy, merge, embed, modify,
redistribute, and sell modified and unmodified copies of the Font
Software, subject to the following conditions:

1) Neither the Font Software nor any of its individual components,
in Original or Modified Versions, may be sold by itself.

2) Original or Modified Versions of the Font Software may be bundled,
redistributed and/or sold with any software, provided that each copy
contains the above copyright notice and this license. These can be
included either as stand-alone text files, human-readable headers or
in the appropriate machine-readable metadata fields within text or
binary files as long as those fields can be easily viewed by the user.

3) No Modified Version of the Font Software may use the Reserved Font
Name(s) unless explicit written permission is granted by the corresponding
Copyright Holder. This restriction only applies to the primary font name as
presented to the users.

4) The name(s) of the Copyright Holder(s) or the Author(s) of the Font
Software shall not be used to promote, endorse or advertise any
Modified Version, except to acknowledge the contribution(s) of the
Copyright Holder(s) and the Author(s) or with their explicit written
permission.

5) The Font Software, modified or unmodified, in part or in whole,
must be distributed entirely under this license, and must not be
distributed under any other license. The requirement for fonts to
remain under this license does not apply to any document created
using the Font Software.

TERMINATION
This license becomes null and void if any of the above conditions are
not met.

DISCLAIMER
THE FONT SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND,
EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO ANY WARRANTIES OF
MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT
OF COPYRIGHT, PATENT, TRADEMARK, OR OTHER RIGHT. IN NO EVENT SHALL THE
COPYRIGHT HOLDER BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY,
INCLUDING ANY GENERAL, SPECIAL, INDIRECT, INCIDENTAL, OR CONSEQUENTIAL
DAMAGES, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING
FROM, OUT OF THE USE OR INABILITY TO USE THE FONT SOFTWARE OR FROM
OTHER DEALINGS IN THE FONT SOFTWARE.
```
