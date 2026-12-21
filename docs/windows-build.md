# Building the Windows x64 packages

The source for the Windows 3.5.3 release is the [v3.5.3 tag](https://github.com/avalon-relaydesk/relaydesk/tree/v3.5.3). See [Windows downloads](windows-download.md) for end-user instructions. A rebuild can differ in timestamps and compiler metadata. This guide describes the standalone packaging route. The separate cross-platform release workflows stay gated.

## Inputs

The default build uses fallback visuals. Both published Windows packages also contain 50 separately licensed artwork files. An authorized publisher can supply the reviewed artwork with `--desktop-art <resources-directory>`. Use a clean extraction of the verified official portable ZIP. Only the pinned artwork manifest, its listed WebP files, artwork notices and the matching NOTICE are read. The artwork, fonts and logo have separate terms. The application source and dependency inputs below are shared by both builds.

Start in a clean checkout on a disposable x64 Windows builder. Use a new build directory outside the checkout with no spaces, a fresh Cargo cache and an empty runtime staging directory. Keep credentials, installed copies, private assets and any real workspace state off the builder.

- Rust 1.100.1, host `x86_64-pc-windows-gnu`, including the rust-mingw component. [LLVM-MinGW 20261215 MSVCRT x64](https://github.com/mstorsjo/llvm-mingw/releases/tag/20261215) archive SHA-256 `e390be04258b2d8b18d9c62b4cbdca0e91cc590201f4a3ecf0572a14d5c14278`. Put the Rust self-contained tools and LLVM-MinGW bin directory on PATH.
- Build host Python 3.12 with Pillow for icon generation. For redistributable forks use `$env:AVALON_FOSS_BRAND = "1"` and omit the project logo as described in [the icon notice](../LICENSES/LicenseRef-Avalon-Logo.txt). Only an authorized publisher may include the project logo. The packaging script below targets the original distribution.
- Download the [Python 3.13.17 embedded archive](https://www.python.org/ftp/python/3.13.17/python-3.13.17-embed-amd64.zip) and [NSIS 3.13 tool archive](https://github.com/tauri-apps/binary-releases/releases/download/nsis-3.13/nsis-3.13.zip). The packager checks both SHA-256 values. The six runtime wheels must match `requirements-release.lock`.
- Preserve the x64 `WebView2Loader.dll` produced by the locked Cargo build next to the desktop binary. Its digest must match the x64 file in [Microsoft.Web.WebView2 1.0.3800.47](https://www.nuget.org/packages/Microsoft.Web.WebView2/1.0.3800.47).

## Build

In PowerShell, set `$build` to the fresh directory, `$llvm` to the LLVM-MinGW bin directory, and `$env:CARGO_HOME` to a new cache. Save the two archives under `$build` using the filenames in the final command. The application icon generator uses the project PNG by default.

```powershell
$env:CARGO_TARGET_DIR = Join-Path $build "target"
$env:CARGO_INCREMENTAL = "0"
$env:RUSTFLAGS = "--remap-path-prefix=$PWD=source --remap-path-prefix=$build=build --remap-path-prefix=$HOME=home -C link-self-contained=yes -C dlltool=$llvm\dlltool.exe -C linker=$llvm\x86_64-w64-mingw32-gcc.exe -C link-arg=-Wl,--stack,16777216 -C link-arg=-Wl,--no-insert-timestamp"
python -I -B probes/publication_check.py --repo-root .
python -I -B scripts/ci/check_license_boundary.py --repo-root .
python -m pip download --only-binary=:all: --require-hashes --platform win_amd64 --python-version 3.13 --implementation cp --dest "$build\wheels" -r requirements-release.lock
python desktop/scripts/gen_icons.py
Push-Location desktop/src-tauri
New-Item -ItemType Directory -Path bundled-python
Set-Content bundled-python/bundle-info.txt "Staged separately for Windows x64."
cargo fetch --locked --target x86_64-pc-windows-gnu
cargo build --release --locked --offline --features tauri/custom-protocol --bin avalon-desktop
cargo test --release --locked --offline --features tauri/custom-protocol --lib
Pop-Location
```

Use the exact crate source directory below `$env:CARGO_HOME\registry\src`. In `$build\notices` collect the following original notices, with no edits to their terms.

| File | Origin |
| --- | --- |
| `Rust-library.html` | Rust distribution `share/doc/rust/COPYRIGHT-library.html` |
| `LLVM.txt` | LLVM-MinGW archive `LICENSE.TXT` |
| `NSIS.txt` | NSIS archive `COPYING` |
| `WebView2.txt` | Microsoft WebView2 NuGet package `LICENSE.txt` followed by `NOTICE.txt` |
| `0a81fd6928ea3b33c8cd484aa4575d50ffb98012-LICENSE` | [rust-alloc-no-stdlib](https://github.com/dropbox/rust-alloc-no-stdlib/blob/0a81fd6928ea3b33c8cd484aa4575d50ffb98012/LICENSE) |
| `e8a798648533627cda58889c09ec970a47e56dc8-LICENSE-MIT` | [Tauri](https://github.com/tauri-apps/tauri/blob/e8a798648533627cda58889c09ec970a47e56dc8/LICENSE-MIT) |
| `edc2caf886175ccaebe86078c9cfe1ae2a187328-LICENSE` | [webview2-rs](https://github.com/wravery/webview2-rs/blob/edc2caf886175ccaebe86078c9cfe1ae2a187328/LICENSE) |
| `dffa41a8a46d3f5565eefbff2de57d38d399f158-LICENSE` | [webview2-rs macros](https://github.com/wravery/webview2-rs/blob/dffa41a8a46d3f5565eefbff2de57d38d399f158/LICENSE) |

```powershell
$crates = (Get-ChildItem "$env:CARGO_HOME\registry\src" -Directory | Select-Object -First 1).FullName
python -I -B scripts/package_windows.py `
  --native "$build\target\release" --icon desktop/src-tauri/icons/icon.ico `
  --embed "$build\python-3.13.17-embed-amd64.zip" --wheels "$build\wheels" `
  --nsis "$build\nsis-3.13.zip" --crates $crates --notices "$build\notices" --out "$build\out"
```

The builder enumerates tracked application files, loads runtime packages from verified archives and generates an explicit removal list. Child services import packages from the embedded interpreter's own directory. `python313._pth` contains only `python313.zip`, `.` and `Lib/site-packages`. Setup and ZIP carry the same payload. Audit both artifacts, the third-party notices and the published checksums before distribution. Run installation tests on a fresh Windows machine without live credentials.
