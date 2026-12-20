# Avalon / RelayDesk third-party notices and source inventory

The core uses [AGPL-3.0-or-later](../LICENSE). The standalone protocol and plugin SDK have their own Apache-2.0 licenses. See the [license map](LICENSE_OVERVIEW.md), [REUSE.toml](../REUSE.toml) and [NOTICE](../NOTICE).

## 1. What to verify before distribution

The checked-in browser libraries run locally. The frontend carries MIT notices plus the Markdown BSD-3-Clause conditions supplied with Marked. Preserve the complete [notices](../web/vendor/LICENSES.txt). The offline tests below inspect vendored files for dynamic code execution, HTML injection and remote resource references. Optional network integrations and package installation have separate requirements.

The tables describe selected dependencies. To distribute a build, inventory its actual contents, including embedded runtimes, native libraries, build assets and optional plugins. Record each applicable license, include notices and provide the corresponding sources where required. Review target-specific features and changes against `desktop/src-tauri/Cargo.lock`. That lock includes MPL-2.0 dependencies, Unicode data licenses and multiple-license alternatives. A lock entry alone cannot establish which files were distributed. See the [MPL FAQ](https://www.mozilla.org/en-US/MPL/2.0/FAQ/).

The release and binding Python locks include file hashes. The optional sidecar pins selected packages. Resolve its remaining dependencies for each environment. The Feishu input specifies a version only. The desktop CLI accepts a version range. Recheck all inputs for an installer separately.

The standard source tree includes the project logo at `assets/brand/avalon/identity/logo/avalon.png` under a separate [LicenseRef-Avalon-Logo notice](../LICENSES/LicenseRef-Avalon-Logo.txt). Pure FOSS packages omit that image and icons derived from it. Original character and scene WebPs remain excluded. See the [asset and font terms](../assets/brand/avalon/ASSETS_LICENSE.md).

---

## 2. Frontend Master Project Inventory (`web/vendor/` & References)

| Project | GitHub Repository | Pinned Version / Tag | SPDX | Integration Path(s) | Purpose in Avalon |
|---|---|---|---|---|---|
| `markedjs/marked` | `https://github.com/markedjs/marked` | `v18.4.1` (`marked@18.4.1`) | `MIT` and bundled `BSD-3-Clause` notice | `web/vendor/marked.umd.js` | Offline GFM Markdown block/inline tokenization via `marked.lexer()` (pure-DOM rendering, no HTML string injection) |
| `PrismJS/prism` | `https://github.com/PrismJS/prism` | `v1.30.0` (`prismjs@1.30.0`) | `MIT` | `web/vendor/prism-core.js`, `web/vendor/prism-{clike,javascript,typescript,python,bash,json,css,diff}.min.js`, `web/vendor/prism-avalon.css` | Offline syntax tokenization via `Prism.tokenize()` (8 languages + `clike` base) rendered as pure-DOM `<span>` nodes |
| `tabler/tabler-icons` | `https://github.com/tabler/tabler-icons` | `v3.56.0` (`@tabler/icons@3.56.0`) | `MIT` | `web/vendor/tabler-sprite.svg` | 66 curated outline `<symbol>` icons normalized to `viewBox="0 0 24 24"`, `stroke-width="1.5"` |
| `sindresorhus/modern-normalize` | `https://github.com/sindresorhus/modern-normalize` | `v3.0.1` (`modern-normalize@3.0.1`) | `MIT` | `web/vendor/modern-normalize.css` | Minimal cross-browser CSS normalization layer beneath Avalon neutral surface visual tokens |
| `yetone/magpie` | `https://github.com/yetone/magpie` | `v0.1.5197` | `MIT` | Static visual-hierarchy design reference (not a runtime dependency) | Design reference for calm neutral 4-step surface hierarchy, restrained slate-indigo selection states, and reading typography |
| `microsoft/fluentui-system-icons` | `https://github.com/microsoft/fluentui-system-icons` | Reference / Optional | `MIT` | Optional Windows-native icon reference (not vendored) | Evaluated as optional Windows icon complement; Avalon standardizes on `tabler/tabler-icons` `1.5px` SVG sprite |

---

## 3. Backend Python Core & Vendored Components

The core RelayDesk daemon runs on Python 3.11+ standard library with optional feature extras locked in `requirements-*.txt` / `requirements-*.lock`:

| Component / Path | Upstream Repository | Version / Constraint | SPDX | Scope & Purpose |
|---|---|---|---|---|
| `cryptography` | `https://github.com/pyca/cryptography` | `>=41` (`requirements-binding.txt`) | `Apache-2.0 OR BSD-3-Clause` | X25519 key agreement, Ed25519 signatures, X.509 certificate handling, TLS/E2EE primitives |
| `PyNaCl` | `https://github.com/pyca/pynacl` | `>=1.5` (`requirements-binding.txt`) | `Apache-2.0` | libsodium bindings for XChaCha20-Poly1305 / Ed25519 peer federation and revocation signature verification |
| `mcp` | `https://github.com/modelcontextprotocol/python-sdk` | `==2.3.0` (CI / optional MCP extra) | `MIT` | Official Model Context Protocol SDK for `handoff_*`, `roundtable_*`, and `avalon_*` tool integrations |
| `lark-oapi` | `https://github.com/larksuite/oapi-sdk-python` | `==1.7.5` (`requirements-feishu.txt`) | `MIT` | Optional Feishu / Lark webhook and bot bridge |
| `websockets` | `https://github.com/python-websockets/websockets` | `==17.4` (Windows embedded bundle) | `BSD-3-Clause` | Optional WebSocket transport support for embedded Windows runtime |
| `Pillow` | `https://github.com/python-pillow/Pillow` | 13.0.0 (release lock) | `MIT-CMU` | Offline icon / brand asset build verification tooling (not required at core relay runtime) |
| `google-adk`, `a2a-sdk`, `google-genai`, `starlette`, `uvicorn`, `sse-starlette`, `httpx`, `openai`, `pydantic`, `typing-extensions` | Upstream PyPI / GitHub projects | `requirements-saber.txt` (optional) | `Apache-2.0` / `MIT` / `BSD-3-Clause` / `PSF-2.0` | Optional full `google-adk` + A2A sidecar mode (`saber_agent/`); core falls back cleanly to zero-dependency stdlib `native-lite` kernel |

---

## 4. Desktop Rust / Tauri v2 & Node.js Build Components (`desktop/`)

| Component | Upstream Repository | Manifest / Version | SPDX | Purpose |
|---|---|---|---|---|
| `tauri`, `tauri-build` | `https://github.com/tauri-apps/tauri` | `desktop/src-tauri/Cargo.toml` (`2.x`) | `MIT OR Apache-2.0` | Native Windows / Linux desktop shell, IPC capabilities, tray icon, and OS window management |
| `tauri-plugin-notification` | `https://github.com/tauri-apps/plugins-workspace` | `desktop/src-tauri/Cargo.toml` (`2.x`) | `MIT OR Apache-2.0` | Native OS notifications for incoming handoff envelopes |
| `serde`, `serde_json` | `https://github.com/serde-rs/serde`, `serde-rs/json` | `desktop/src-tauri/Cargo.toml` (`1.x`) | `MIT OR Apache-2.0` | Structured Rust JSON serialization for IPC and desktop preferences |
| `url` | `https://github.com/servo/rust-url` | `desktop/src-tauri/Cargo.lock` (transitive) | `MIT OR Apache-2.0` | Strict HTTPS allowlist URL parsing for external link opening |
| `@tauri-apps/cli` | `https://github.com/tauri-apps/tauri` | `desktop/package.json` (`^2.5.0`; release CI uses SHA-pinned standalone `cargo-tauri.exe`) | `MIT OR Apache-2.0` | Desktop installer bundler (NSIS / WiX) |

---

## 5. Self-Hosted Typography Assets (`assets/brand/avalon/fonts/`)

| File | Upstream Repository | Version | SPDX | Copyright |
|---|---|---|---|---|
| `assets/brand/avalon/fonts/InterVariable.woff2` | `https://github.com/rsms/inter` | `v4.1` | `OFL-1.1` | Copyright (c) 2016 The Inter Project Authors |
| `assets/brand/avalon/fonts/JetBrainsMono-Variable.woff2` | `https://github.com/JetBrains/JetBrainsMono` | `v2.304` | `OFL-1.1` | Copyright 2020 The JetBrains Mono Project Authors |

Full verbatim SIL Open Font License 1.1 text is stored in [assets/brand/avalon/ASSETS_LICENSE.md](../assets/brand/avalon/ASSETS_LICENSE.md).

---

## 6. Vendored File Inventory (`web/vendor/`)

- `web/vendor/modern-normalize.css` — verbatim from `modern-normalize@3.0.1/modern-normalize.css`
- `web/vendor/marked.umd.js` — from `marked@18.4.1/lib/marked.umd.js` (trailing `sourceMappingURL` comment removed)
- `web/vendor/prism-core.js` — from `prismjs@1.30.0/components/prism-core.min.js` with MIT license header and strict-CSP patch
- `web/vendor/prism-clike.min.js` — verbatim from `prismjs@1.30.0/components/prism-clike.min.js`
- `web/vendor/prism-javascript.min.js` — verbatim from `prismjs@1.30.0/components/prism-javascript.min.js`
- `web/vendor/prism-typescript.min.js` — verbatim from `prismjs@1.30.0/components/prism-typescript.min.js`
- `web/vendor/prism-python.min.js` — verbatim from `prismjs@1.30.0/components/prism-python.min.js`
- `web/vendor/prism-bash.min.js` — verbatim from `prismjs@1.30.0/components/prism-bash.min.js`
- `web/vendor/prism-json.min.js` — verbatim from `prismjs@1.30.0/components/prism-json.min.js`
- `web/vendor/prism-css.min.js` — verbatim from `prismjs@1.30.0/components/prism-css.min.js`
- `web/vendor/prism-diff.min.js` — verbatim from `prismjs@1.30.0/components/prism-diff.min.js`
- `web/vendor/prism-avalon.css` — hand-authored Avalon static CSS token stylesheet (`MIT`, inherits Avalon theme CSS variables)
- `web/vendor/tabler-sprite.svg` — 66 curated `<symbol>` icons compiled from `@tabler/icons@3.56.0/icons/outline/*.svg`
- `web/vendor/LICENSES.txt` — MIT notices, the original Markdown BSD-3-Clause terms accompanying Marked and copyright notices

---

## 7. Licenses and local modifications

### 7.1 Copyright & License Evidence

1. **`modern-normalize@3.0.1`** (`license` in npm tarball):
   - License: `MIT`
   - Copyright: `Copyright (c) Sindre Sorhus <sindresorhus@gmail.com>`, `Copyright (c) Jonathan Neal`, `Copyright (c) Nicolas Gallagher`
2. **`marked@18.4.1`** (`LICENSE` in npm tarball):
   - License: `MIT`
   - Copyright: `Copyright (c) 2018+, MarkedJS`, `Copyright (c) 2011-2018, Christopher Jeffrey` (with upstream Gruber Markdown BSD-3-Clause notice included verbatim in `web/vendor/LICENSES.txt`)
3. **`prismjs@1.30.0`** (`LICENSE` in npm tarball):
   - License: `MIT`
   - Copyright: `Copyright (c) 2012 Lea Verou`
4. **`@tabler/icons@3.56.0`** (`LICENSE` in npm tarball):
   - License: `MIT`
   - Copyright: `Copyright (c) 2020-2026 Paweł Kuna`
Frontend license texts and upstream notices are stored in `web/vendor/LICENSES.txt`.

### 7.2 Local Modifications Log

- **`web/vendor/marked.umd.js`**: Stripped trailing `//# sourceMappingURL=marked.umd.js.map` comment so offline browsers do not attempt missing `.map` fetches.
- **`web/vendor/prism-core.js`**:
  1. Prepended upstream MIT license header.
  2. Set default `manual:!0` so Prism never auto-scans the DOM on `DOMContentLoaded`.
  3. Replaced DOM HTML assignment inside `highlightElement` with a strict-CSP `Error` throw (`Avalon CSP forbids DOM HTML injection; use Prism.tokenize()`), leaving `Prism.tokenize()` 100% functional.
- **`web/vendor/tabler-sprite.svg`**: Extracted 66 outline SVGs from `@tabler/icons@3.56.0`, stripped empty `d="M0 0h24v24H0z"` bounding paths, and normalized each `<symbol>` to `viewBox="0 0 24 24"`, `fill="none"`, `stroke="currentColor"`, `stroke-width="1.5"`, `stroke-linecap="round"`, `stroke-linejoin="round"`.
- **`desktop/src-tauri/tauri.conf.json`**: Updated `bundle.resources` globs so Tauri builds package `desk/`, `web/vendor/`, `LICENSE`, `TRADEMARKS.md`, and `NOTICE`.

---

## 8. Offline Verification Commands

```bash
# 1. R4 offline execution, CSP, Tabler sprite, Tauri glob, Windows bundle & manifest tests
python3 -m unittest tests/test_r4_oss_offline.py -v

# 2. Syntax check on all vendored frontend JS modules
for f in web/vendor/*.js; do node --check "$f"; done

# 3. Publication privacy, asset integrity & license boundary gates
python3 -I probes/publication_check.py
python3 -I scripts/ci/check_license_boundary.py
```
