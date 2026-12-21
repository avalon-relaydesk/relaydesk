"""Assemble a Windows x64 release from Git, a compiled shell and pinned downloads.

Run in a fresh, audited checkout. Never harvest an installed copy or a user profile.
The caller supplies a new output directory and the matching Cargo source cache.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import struct
import subprocess
import tomllib
import zipfile

ROOT = Path(__file__).resolve().parents[1]
TAURI = ROOT / "desktop/src-tauri"
VERSION = json.loads((TAURI / "tauri.conf.json").read_text("utf-8"))["version"]
STEM = f"Avalon-RelayDesk-{VERSION}-Windows-x64"
EMBED_PIN = "9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38"
NSIS_PIN = "ba63dffc4410ee89193e1cb5a41989991bd77c61068da17e3156d136b7b0b3d8"
DIRS = ("desk/", "saber_agent/", "web/", "assets/brand/avalon/", "fixtures/",
        "packages/avalon-plugin-sdk/avalon_plugin_sdk/")
FILES = {
    "desktop/relay_service_entry.py", "packages/avalon-plugin-sdk/LICENSE",
    "packages/avalon-protocol/LICENSE", "requirements-binding.txt",
    "requirements-binding.lock", "requirements-release.lock",
    "LICENSE", "TRADEMARKS.md", "NOTICE", "LICENSES/LicenseRef-Avalon-Logo.txt",
    "docs/windows-download.md",
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def copy_zip(archive, dest):
    with zipfile.ZipFile(archive) as z:
        for it in z.infolist():
            name = it.filename
            p = PurePosixPath(name)
            require(not p.is_absolute() and ".." not in p.parts and
                    not any(c in name for c in ":\\$\r\n\"") and
                    not any(part.endswith((" ", ".")) for part in p.parts),
                    f"Invalid member {name!r}")
            if it.is_dir():
                continue
            require(not any(part.endswith(".data") for part in p.parts),
                    f"Wheel requires installation scheme handling: {name}")
            target = dest / p
            require(target.resolve().is_relative_to(dest.resolve()), "Invalid destination")
            target.parent.mkdir(exist_ok=True, parents=True)
            with target.open("xb") as out:
                out.write(z.read(it))


def python_runtime(dest, embed, wheels):
    require(sha(embed) == EMBED_PIN, "Unexpected embedded Python")
    copy_zip(embed, dest)
    (dest / "python313._pth").write_bytes(b"python313.zip\r\n.\r\nLib/site-packages\r\n")
    lock = (ROOT / "requirements-release.lock").read_text("utf-8").replace("\\\n", " ")
    expected = {}
    for line in lock.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        name, version = line.split()[0].split("==")
        expected[(name.lower(), version)] = set(re.findall(r"--hash=sha256:([a-f0-9]{64})", line))
    require(len(expected) == 6, "Review runtime dependencies before changing the lock")
    for whl in sorted(wheels.glob("*.whl")):
        name, version = whl.name.split("-")[:2]
        hashes = expected.pop((name.lower(), version), set())
        require(sha(whl) in hashes, f"Unexpected wheel {whl.name}")
        copy_zip(whl, dest / "Lib/site-packages")
    require(not expected, f"Missing dependencies {list(expected)}")


def tracked_sources(dest, *, artwork=False):
    paths = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT).decode().split("\0")
    require(FILES.issubset(paths), "Missing distribution files")
    for path in paths:
        if artwork and path == "assets/brand/avalon/community-edition.json":
            continue
        if path not in FILES and not path.startswith(DIRS):
            continue
        src = ROOT / path
        require(src.resolve() == src and src.is_file() and not
                set(src.parts).intersection({".relay", "__pycache__", "node_modules", ".venv"}),
                f"Untrusted file {path}")
        target = dest / path
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as out:
            out.write(src.read_bytes())


def desktop_artwork(source, dest):
    """Only the reviewed desktop artwork and its notices may cross this boundary."""
    base = "assets/brand/avalon/"
    manifest = base + "asset-manifest.json"
    pins = {
        "NOTICE": "9c1d377b626ce50ee5cef4e17227384942f4b110b26faf8b4ce51bdc15f92a71",
        manifest: "cd3c1169142eace72ff8fa944f632d4b1841d25d0e630188c7d2b947b0bf7820",
        base + "ASSETS_LICENSE.md": "050eb44b965135ac8cab3b8b5852b666e85d39695a7a880375cc0d6085393f5b",
        base + "guidelines/ip-usage-guidelines.md": "3c6092828e289e1428128d09ea6c6852826c481260baccf398290aeb02b18585",
    }

    def copy_verified(name, digest):
        src, out = source / name, dest / name
        require(src.resolve() == src and src.is_file() and src.is_relative_to(source)
                and out.resolve() == out and out.is_relative_to(dest), "Invalid artwork path")
        data = src.read_bytes()
        require(hashlib.sha256(data).hexdigest() == digest, "Unreviewed desktop artwork or notice")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)

    for name, digest in pins.items():
        copy_verified(name, digest)
    doc = json.loads((dest / manifest).read_bytes())
    images = [a for k in ("character_assets", "scene_assets", "mascot_assets") for a in doc[k]]
    require(len(images) == len({a["path"].lower() for a in images}) == 50, "Incomplete artwork")
    for item in images:
        name = item["path"]
        require(name.startswith(base) and name.endswith(".webp"), "Unexpected artwork format")
        copy_verified(name, item["sha256"])


def check_native(exe):
    raw = exe.read_bytes()
    require(raw.startswith(b"MZ") and
            raw[struct.unpack_from("<I", raw, 60)[0]:][:6] == b"PE\0\0d\x86",
            "Expected an AMD64 PE image")
    require(not re.search(rb"[A-Za-z]:[\\/][^\0\r\n]{0,384}[\\/]desktop[\\/]src-tauri", raw),
            "Build directory present in executable. Rebuild with tauri/custom-protocol.")
    for path in (ROOT, Path.home(), exe.parent):
        for value in (str(path), path.as_posix()):
            require(all(value.encode(codec).lower() not in raw.lower()
                        for codec in ("utf-8", "utf-16-le")),
                    "Local build path found in executable")


def notices(out, cache, upstream):
    # Include the original license texts, including build-time crates, and a
    # source link for each locked dependency. No local Cargo metadata is shipped.
    lock = tomllib.loads((TAURI / "Cargo.lock").read_text("utf-8"))
    packages = {f"{p['name']}-{p['version']}": p for p in lock["package"] if "checksum" in p}
    missing = {
        "alloc-stdlib-0.3.0": "0a81fd6928ea3b33c8cd484aa4575d50ffb98012-LICENSE",
        "tauri-plugin-2.8.1": "e8a798648533627cda58889c09ec970a47e56dc8-LICENSE-MIT",
        "webview2-com-0.39.1": "edc2caf886175ccaebe86078c9cfe1ae2a187328-LICENSE",
        "webview2-com-sys-0.39.1": "edc2caf886175ccaebe86078c9cfe1ae2a187328-LICENSE",
        "webview2-com-macros-0.8.1": "dffa41a8a46d3f5565eefbff2de57d38d399f158-LICENSE",
    }
    sources = [p for p in cache.iterdir() if p.is_dir() and p.name in packages]
    require(any(x.name.startswith("tauri-2.") for x in sources), "Missing Cargo sources")
    chunks = ["Avalon RelayDesk • Windows x64", "Sources and build scripts",
              f"https://github.com/avalon-relaydesk/relaydesk/tree/v{VERSION}",
              "Third-party dependency inventory includes build dependencies.",
              "Python and wheel license files are also retained under resources/.",
              "The system WebView2 Runtime is installed separately.", ""]
    texts = {}
    for src in sorted(sources):
        package = packages[src.name]
        meta = tomllib.loads((src / "Cargo.toml").read_text("utf-8"))["package"]
        files = sorted(p for p in src.iterdir() if p.is_file() and
                       p.name.lower().startswith(("license", "licence", "copying", "notice", "unlicense")))
        if src.name == "selectors-0.41.0":
            files.append(cache / "cssparser-0.38.0/LICENSE")  # MPL-2.0
        if src.name in missing:
            files.append(upstream / missing[src.name])
        require(files, f"Review license for {src.name}")
        chunks.append(f"{src.name} • {meta.get('license', 'See included terms')}")
        chunks.append(f"https://crates.io/crates/{package['name']}/{package['version']}")
        chunks.append(f"Source archive SHA-256 {package['checksum']}")
        for p in files:
            content = p.read_text("utf-8-sig")
            require(content.strip(), f"Empty notice for {src.name}")
            texts.setdefault(content, []).append(src.name)
        chunks.append("")
    for content, names in texts.items():
        chunks.extend(["=" * 68, ", ".join(names), "", content])
    (out / "THIRD-PARTY.txt").write_text("\n".join(chunks), "utf-8", newline="\n")
    for name in ("NSIS.txt", "WebView2.txt", "LLVM.txt", "Rust-library.html"):
        shutil.copyfile(upstream / name, out / name)


def make_setup(work, payload, compiler, icon):
    # Emit an exact list. An uninstall must never recursively remove user files.
    put, remove, folders = [], [], set()
    for file in sorted(p for p in payload.rglob("*") if p.is_file()):
        rel = file.relative_to(payload)
        require(not any(char in str(rel) for char in '$"\r\n*?`') and
                not any(part.startswith("!") for part in rel.parts), "Unsafe NSIS path")
        for folder in rel.parents:
            if folder.parts:
                folders.add(folder)
        where = "\\" + str(rel.parent) if rel.parent.parts else ""
        put.extend([f'SetOutPath "$INSTDIR{where}"', f'File "Avalon RelayDesk\\{rel}"'])
        if rel.name != "Avalon.exe":
            remove.append(f'Delete "$INSTDIR\\{rel}"')
        if rel.suffix == ".py":
            cache = rel.parent / "__pycache__"
            folders.add(cache)
            remove.append(f'Delete "$INSTDIR\\{cache}\\{rel.stem}.cpython-313.pyc"')
    remove.extend(f'RMDir "$INSTDIR\\{f}"' for f in sorted(folders, key=lambda p: (-len(p.parts), str(p))))
    (work / "install.nsh").write_text("\n".join(put), "utf-8-sig")
    (work / "remove.nsh").write_text("\n".join(remove), "utf-8-sig")
    shutil.copyfile(ROOT / "scripts/windows_setup.nsi", work / "setup.nsi")
    shutil.copyfile(icon, work / "avalon.ico")
    subprocess.run([str(compiler), "/NOCONFIG", "/V2", "/INPUTCHARSET", "UTF8",
                    f"/DVERSION={VERSION}", f"/DBASENAME={STEM}", "setup.nsi"], cwd=work, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--desktop-art", type=lambda x: Path(x).resolve(),
                        help="Reviewed artwork resources for an authorized desktop distribution")
    for flag in ("native", "embed", "wheels", "nsis", "icon", "crates", "notices", "out"):
        parser.add_argument("--" + flag, required=True, type=lambda x: Path(x).resolve())
    a = parser.parse_args()
    require(not a.out.is_relative_to(ROOT), "Use an output directory outside the repository")
    require(sha(a.nsis) == NSIS_PIN, "Unexpected NSIS compiler archive")
    require(sha(a.native / "WebView2Loader.dll") ==
            "86545b66cdb0603bc26b626fb9ad610cb6e71f28d468f5ea66df23b03dda96d5",
            "Unexpected WebView2 loader")
    check_native(a.native / "avalon-desktop.exe")
    a.out.mkdir(parents=True, exist_ok=False)
    payload = a.out / "Avalon RelayDesk"
    resources = payload / "resources"
    resources.mkdir(parents=True)
    shutil.copyfile(a.native / "avalon-desktop.exe", payload / "Avalon.exe")
    shutil.copyfile(a.native / "WebView2Loader.dll", payload / "WebView2Loader.dll")
    tracked_sources(resources, artwork=bool(a.desktop_art))
    if a.desktop_art:
        desktop_artwork(a.desktop_art, resources)
    python_runtime(resources, a.embed, a.wheels)
    notices(resources / "LICENSES", a.crates, a.notices)
    shutil.copyfile(ROOT / "docs/windows-download.md", payload / "README.txt")
    launcher = (ROOT / "scripts/windows_login.cmd").read_text("ascii")
    (payload / "Avalon Login.cmd").write_bytes(launcher.replace("\n", "\r\n").encode("ascii"))
    copy_zip(a.nsis, a.out / "tools")
    make_setup(a.out, payload, a.out / "tools/nsis-3.13/makensis.exe", a.icon)
    portable = a.out / f"{STEM}-Portable.zip"
    with zipfile.ZipFile(portable, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for f in sorted(p for p in payload.rglob("*") if p.is_file()):
            z.write(f, f.relative_to(a.out).as_posix())
    for file in (a.out / f"{STEM}-Setup.exe", portable):
        print(sha(file), file.name)


if __name__ == "__main__":
    main()
