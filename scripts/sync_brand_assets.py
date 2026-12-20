#!/usr/bin/env python3
"""Cross-platform brand asset importer, optimizer, SHA-256 locker, and CI verifier.

Usage:
  # Lock existing assets under assets/brand/avalon/ into asset-manifest.json:
  python3 scripts/sync_brand_assets.py

  # Import & optimize WebP/WOFF2 assets from a directory or .zip/.tar.gz archive:
  python3 scripts/sync_brand_assets.py --source /path/to/avalon-assets-dir-or-archive.zip

  # Read-only CI integrity check (fails if any required asset is missing/tampered):
  python3 scripts/sync_brand_assets.py --check
"""
from __future__ import annotations

import argparse
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import struct
import sys
import tarfile
import tempfile
from typing import Any
import zipfile

REPO_ROOT = Path(__file__).resolve().parents[1]
MANIFEST_REL = Path("assets/brand/avalon/asset-manifest.json")
LICENSE_REL = Path("assets/brand/avalon/ASSETS_LICENSE.md")

MAX_WEBP_BYTES = 600 * 1024
MAX_MASCOT_WEBP_BYTES = 250 * 1024
MAX_WOFF2_BYTES = 500 * 1024

WHITELIST_DIR_RULES: dict[str, tuple[str, int]] = {
    "assets/brand/avalon/fonts": (".woff2", MAX_WOFF2_BYTES),
    "assets/brand/avalon/characters/saber": (".webp", MAX_WEBP_BYTES),
    "assets/brand/avalon/scenes": (".webp", MAX_WEBP_BYTES),
    "assets/brand/avalon/mascot": (".webp", MAX_MASCOT_WEBP_BYTES),
}

MANIFEST_SECTIONS = ("typography_assets", "character_assets", "scene_assets", "mascot_assets")
DEFAULT_LICENSES = {
    "typography_assets": "SIL Open Font License 1.1",
    "character_assets": "CC BY-NC-SA 4.0 + Avalon Community Guidelines (see assets/brand/avalon/ASSETS_LICENSE.md)",
    "scene_assets": "CC BY-NC-SA 4.0 + Avalon Community Guidelines (see assets/brand/avalon/ASSETS_LICENSE.md)",
    "mascot_assets": "CC BY-NC-SA 4.0 + Avalon Community Guidelines (see assets/brand/avalon/ASSETS_LICENSE.md)",
}
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

V34_BASELINE_MASCOT_FILES: tuple[str, ...] = (
    "saber-mascot-knight.webp",
    "saber-mascot-knight-blink.webp",
    "saber-mascot-knight-happy.webp",
    "saber-mascot-knight-thinking.webp",
    "saber-mascot-scholar.webp",
    "saber-mascot-traveler.webp",
    "saber-mascot-explorer.webp",
    "saber-mascot-poet.webp",
    "saber-mascot-paws.webp",
)
V35_MASCOT_FORMS: tuple[tuple[str, str], ...] = (
    ("knight", "圣光骑士 Saber"),
    ("scholar", "智慧学者 Saber"),
    ("traveler", "星海旅人 Saber"),
    ("explorer", "未来探索者 Saber"),
    ("poet", "梦境诗人 Saber"),
)
V35_MASCOT_EXPRESSIONS: tuple[tuple[str, str, str], ...] = (
    ("", "neutral", "常态"),
    ("-blink", "blink", "眨眼帧"),
    ("-happy", "happy", "欢呼/成功帧"),
    ("-thinking", "thinking", "思考/中继帧"),
)
V35_EXPECTED_MASCOT_FILES: tuple[str, ...] = tuple(
    [
        f"saber-mascot-{form}{suffix}.webp"
        for form, _ in V35_MASCOT_FORMS
        for suffix, _, _ in V35_MASCOT_EXPRESSIONS
    ]
    + [
        "saber-mascot-paws.webp",
        "saber-mascot-paws-scholar.webp",
        "saber-mascot-paws-traveler.webp",
        "saber-mascot-paws-explorer.webp",
        "saber-mascot-paws-poet.webp",
    ]
)
V35_MASCOT_FILE_SET = frozenset(V35_EXPECTED_MASCOT_FILES)


def build_v35_mascot_entry(fname: str) -> dict[str, Any]:
    """Build canonical asset-manifest.json metadata for any of the 25 v3.5 3D mascot WebP files."""
    if fname not in V35_MASCOT_FILE_SET:
        raise ValueError(f"非 v3.5 标准 25 张 Mascot 资产文件名：{fname}")
    stem = fname[:-5]
    rel_path = f"assets/brand/avalon/mascot/{fname}"
    web_url = f"/brand/mascot/{fname}"
    if stem == "saber-mascot-paws":
        return {
            "id": stem,
            "form": "knight",
            "expression": "paws",
            "layer": "front",
            "asset_kind": "3d-foreground-paws",
            "name": "3D 趴姿前景小手压边层（圣光骑士）",
            "path": rel_path,
            "web_url": web_url,
            "optional_local_asset": False,
            "alpha": True,
            "usage": ["composer-mascot-foreground", "hero-prompt-mascot-foreground"],
            "license": DEFAULT_LICENSES["mascot_assets"],
        }
    if stem.startswith("saber-mascot-paws-"):
        form_id = stem.removeprefix("saber-mascot-paws-")
        form_label = dict(V35_MASCOT_FORMS).get(form_id, form_id)
        return {
            "id": stem,
            "form": form_id,
            "expression": "paws",
            "layer": "front",
            "asset_kind": "3d-foreground-paws",
            "name": f"3D 趴姿前景小手压边层（{form_label}）",
            "path": rel_path,
            "web_url": web_url,
            "optional_local_asset": False,
            "alpha": True,
            "usage": ["composer-mascot-foreground", "hero-prompt-mascot-foreground"],
            "license": DEFAULT_LICENSES["mascot_assets"],
        }
    form_labels = dict(V35_MASCOT_FORMS)
    expr_map = {suffix: (expr_key, expr_label) for suffix, expr_key, expr_label in V35_MASCOT_EXPRESSIONS}
    rest = stem.removeprefix("saber-mascot-")
    form_id = rest
    expr_key, expr_label = "neutral", "常态"
    for suffix in ("-blink", "-happy", "-thinking"):
        if rest.endswith(suffix):
            form_id = rest[: -len(suffix)]
            expr_key, expr_label = expr_map[suffix]
            break
    form_label = form_labels.get(form_id, form_id)
    return {
        "id": stem,
        "form": form_id,
        "expression": expr_key,
        "layer": "back",
        "asset_kind": "3d-peeking-sprite",
        "name": f"3D 趴姿{form_label}（{expr_label}）",
        "path": rel_path,
        "web_url": web_url,
        "optional_local_asset": False,
        "alpha": True,
        "usage": ["composer-mascot", "hero-prompt-mascot"],
        "license": DEFAULT_LICENSES["mascot_assets"],
    }


def _discover_v35_mascot_candidates(root: Path, source: Path | None) -> set[str]:
    """Detect any v3.5 mascot WebP filenames present on disk or in an incoming source dir/archive."""
    found: set[str] = set()
    mascot_dir = root / "assets" / "brand" / "avalon" / "mascot"
    if mascot_dir.is_dir():
        for item in mascot_dir.iterdir():
            if item.is_file() and not item.is_symlink() and item.name in V35_MASCOT_FILE_SET:
                found.add(item.name)
    if source is not None:
        if source.is_dir():
            for item in source.rglob("*.webp"):
                if item.is_file() and not item.is_symlink() and item.name in V35_MASCOT_FILE_SET:
                    found.add(item.name)
        elif source.is_file() and not source.is_symlink():
            low = source.name.lower()
            if low.endswith(".zip"):
                try:
                    with zipfile.ZipFile(source, "r") as zf:
                        for info in zf.infolist():
                            if not info.is_dir():
                                base = Path(info.filename).name
                                if base in V35_MASCOT_FILE_SET:
                                    found.add(base)
                except zipfile.BadZipFile:
                    pass
            elif low.endswith((".tar", ".tar.gz", ".tgz", ".tar.xz", ".tar.bz2")):
                try:
                    with tarfile.open(source, "r:*") as tf:
                        for member in tf.getmembers():
                            if member.isfile():
                                base = Path(member.name).name
                                if base in V35_MASCOT_FILE_SET:
                                    found.add(base)
                except tarfile.TarError:
                    pass
    return found


def _register_discovered_v35_mascots(manifest: dict[str, Any], discovered_names: set[str]) -> list[str]:
    """Auto-register newly discovered v3.5 mascot WebPs into `manifest['mascot_assets']` in canonical order."""
    if not discovered_names:
        return []
    items = manifest.get("mascot_assets")
    if not isinstance(items, list):
        items = []
        manifest["mascot_assets"] = items
    existing_paths = {
        str(e.get("path") or "").replace("\\", "/").strip()
        for e in items
        if isinstance(e, dict)
    }
    added: list[str] = []
    for fname in V35_EXPECTED_MASCOT_FILES:
        if fname not in discovered_names:
            continue
        rel = f"assets/brand/avalon/mascot/{fname}"
        if rel not in existing_paths:
            items.append(build_v35_mascot_entry(fname))
            existing_paths.add(rel)
            added.append(rel)
    return added


def detect_magic_ok(ext: str, raw: bytes) -> bool:
    """Strictly verify binary magic signature for allowlisted asset extensions."""
    low = ext.lower()
    if low == ".webp":
        return len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"
    if low == ".woff2":
        return len(raw) >= 4 and raw[:4] == b"wOF2"
    return False


def parse_webp_dimensions(raw: bytes) -> tuple[int, int] | None:
    """Extract (width, height) from VP8X / VP8L / VP8 WebP headers without external deps."""
    if not detect_magic_ok(".webp", raw) or len(raw) < 30:
        return None
    chunk_fourcc = raw[12:16]
    if chunk_fourcc == b"VP8X" and len(raw) >= 30:
        w = 1 + int.from_bytes(raw[24:27], "little")
        h = 1 + int.from_bytes(raw[27:30], "little")
        return (w, h) if w > 0 and h > 0 else None
    if chunk_fourcc == b"VP8L" and len(raw) >= 25 and raw[20] == 0x2F:
        bits = struct.unpack_from("<I", raw, 21)[0]
        w = (bits & 0x3FFF) + 1
        h = ((bits >> 14) & 0x3FFF) + 1
        return (w, h) if w > 0 and h > 0 else None
    if chunk_fourcc == b"VP8 " and len(raw) >= 30:
        # Uncompressed data chunk starts at offset 20; frame tag is 3 bytes + 3-byte sync 9d 01 2a
        if raw[23:26] == b"\x9d\x01\x2a":
            raw_w, raw_h = struct.unpack_from("<HH", raw, 26)
            w = raw_w & 0x3FFF
            h = raw_h & 0x3FFF
            return (w, h) if w > 0 and h > 0 else None
    return None


def optimize_webp_bytes(raw: bytes, *, max_bytes: int = MAX_WEBP_BYTES) -> bytes:
    """Recompress an oversized WebP to <= max_bytes while preserving alpha & high fidelity."""
    if not detect_magic_ok(".webp", raw):
        raise ValueError("输入文件不是有效的 WebP（魔数必须为 RIFF....WEBP）")
    if len(raw) <= max_bytes:
        return raw

    try:
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError(
            f"WebP 体积为 {len(raw)} bytes，超过上限 {max_bytes} bytes，"
            "但当前 Python 环境未安装 Pillow，无法自动压缩；请运行 `pip install Pillow` 后重试。"
        ) from exc

    with Image.open(BytesIO(raw)) as img:
        has_alpha = img.mode in ("RGBA", "LA") or ("transparency" in img.info)
        base = img.convert("RGBA" if has_alpha else "RGB")

    # 1. Try lossless re-encode with highest effort first.
    buf = BytesIO()
    base.save(buf, format="WEBP", lossless=True, quality=100, method=6)
    candidate = buf.getvalue()
    if len(candidate) <= max_bytes and detect_magic_ok(".webp", candidate):
        return candidate

    # 2. Try high-quality lossy WebP descending quality while keeping original dimensions.
    for quality in (95, 92, 88, 84, 80, 76, 72, 68, 62):
        buf = BytesIO()
        base.save(buf, format="WEBP", lossless=False, quality=quality, method=6)
        candidate = buf.getvalue()
        if len(candidate) <= max_bytes and detect_magic_ok(".webp", candidate):
            return candidate

    # 3. Progressive gentle downscale fallback if image resolution is extreme.
    work = base
    for _ in range(6):
        nw = max(64, int(round(work.width * 0.88)))
        nh = max(64, int(round(work.height * 0.88)))
        work = work.resize((nw, nh), Image.Resampling.LANCZOS)
        for quality in (88, 82, 76, 70, 64):
            buf = BytesIO()
            work.save(buf, format="WEBP", lossless=False, quality=quality, method=6)
            candidate = buf.getvalue()
            if len(candidate) <= max_bytes and detect_magic_ok(".webp", candidate):
                return candidate

    raise RuntimeError(f"无法将 WebP 压缩至 {max_bytes} bytes 以内（原体积 {len(raw)} bytes）")


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _collect_manifest_targets(manifest: dict[str, Any]) -> list[tuple[str, dict[str, Any], str]]:
    """Return list of (section_name, entry_dict, normalized_rel_path)."""
    targets: list[tuple[str, dict[str, Any], str]] = []
    for section in MANIFEST_SECTIONS:
        items = manifest.get(section)
        if not isinstance(items, list):
            continue
        for entry in items:
            if not isinstance(entry, dict):
                continue
            rel = str(entry.get("path") or "").replace("\\", "/").strip()
            if not rel:
                continue
            parent = Path(rel).parent.as_posix()
            if parent in WHITELIST_DIR_RULES:
                targets.append((section, entry, rel))
    return targets


def _load_source_blobs(source: Path, targets: list[tuple[str, dict[str, Any], str]]) -> dict[str, bytes]:
    """Read matching target assets from a local directory, .zip, or .tar/.tar.gz archive."""
    rel_lookup = {rel: rel for _, _, rel in targets}
    sub_lookup = {}
    name_lookup: dict[str, list[str]] = {}
    for _, _, rel in targets:
        if rel.startswith("assets/brand/avalon/"):
            sub_lookup[rel[len("assets/brand/avalon/"):]] = rel
        name_lookup.setdefault(Path(rel).name, []).append(rel)

    def match_target(candidate_posix: str) -> str | None:
        norm = candidate_posix.replace("\\", "/").lstrip("./")
        if norm in rel_lookup:
            return rel_lookup[norm]
        if norm in sub_lookup:
            return sub_lookup[norm]
        for suffix, rel in sub_lookup.items():
            if norm.endswith("/" + suffix):
                return rel
        base = Path(norm).name
        matches = name_lookup.get(base, [])
        if len(matches) == 1:
            return matches[0]
        return None

    imported: dict[str, bytes] = {}
    if source.is_dir():
        for path in sorted(source.rglob("*")):
            if not path.is_file() or path.is_symlink():
                continue
            rel_cand = path.relative_to(source).as_posix()
            dest_rel = match_target(rel_cand)
            if dest_rel and dest_rel not in imported:
                imported[dest_rel] = path.read_bytes()
        return imported

    if not source.is_file() or source.is_symlink():
        raise FileNotFoundError(f"素材源路径不存在或无效：{source}")

    low_name = source.name.lower()
    if low_name.endswith(".zip"):
        with zipfile.ZipFile(source, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                if ".." in Path(info.filename).parts:
                    continue
                dest_rel = match_target(info.filename)
                if dest_rel and dest_rel not in imported:
                    imported[dest_rel] = zf.read(info.filename)
        return imported

    if low_name.endswith((".tar", ".tar.gz", ".tgz", ".tar.xz", ".tar.bz2")):
        with tarfile.open(source, "r:*") as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                if ".." in Path(member.name).parts:
                    continue
                dest_rel = match_target(member.name)
                if dest_rel and dest_rel not in imported:
                    extracted = tf.extractfile(member)
                    if extracted is not None:
                        imported[dest_rel] = extracted.read()
        return imported

    raise ValueError(f"不支持的素材源格式：{source}（仅支持目录、.zip、.tar/.tar.gz/.tgz）")


def sync_brand_assets(
    root: Path = REPO_ROOT,
    *,
    source: Path | None = None,
    optimize: bool = True,
) -> dict[str, Any]:
    """Import optional source assets, optimize oversized WebPs, and atomically lock asset-manifest.json."""
    root = Path(root).resolve()
    manifest_path = root / MANIFEST_REL
    if not manifest_path.is_file():
        raise FileNotFoundError(f"缺少品牌清单：{manifest_path}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    resolved_source = Path(source).resolve() if source is not None else None
    discovered_mascots = _discover_v35_mascot_candidates(root, resolved_source)
    _register_discovered_v35_mascots(manifest, discovered_mascots)
    targets = _collect_manifest_targets(manifest)

    imported_paths: list[str] = []
    optimized_paths: list[str] = []
    locked_paths: list[str] = []
    missing_optional_paths: list[str] = []

    if resolved_source is not None:
        blobs = _load_source_blobs(resolved_source, targets)
        for rel, raw in sorted(blobs.items()):
            parent_posix = Path(rel).parent.as_posix()
            expected_ext, max_bytes = WHITELIST_DIR_RULES[parent_posix]
            ext = Path(rel).suffix.lower()
            if ext != expected_ext or not detect_magic_ok(ext, raw):
                raise ValueError(f"导入文件 {rel} 魔数或扩展名校验失败（要求 {expected_ext}）")
            if ext == ".webp" and len(raw) > max_bytes:
                if not optimize:
                    raise ValueError(f"导入文件 {rel} 体积 {len(raw)} 超过上限 {max_bytes}")
                raw = optimize_webp_bytes(raw, max_bytes=max_bytes)
                optimized_paths.append(rel)
            elif len(raw) > max_bytes:
                raise ValueError(f"导入文件 {rel} 体积 {len(raw)} 超过上限 {max_bytes}")
            _atomic_write_bytes(root / rel, raw)
            imported_paths.append(rel)

    for section, entry, rel in targets:
        parent_posix = Path(rel).parent.as_posix()
        expected_ext, max_bytes = WHITELIST_DIR_RULES[parent_posix]
        ext = Path(rel).suffix.lower()
        disk = root / rel

        lic = entry.get("license")
        if not isinstance(lic, str) or not lic.strip():
            entry["license"] = DEFAULT_LICENSES[section]

        if disk.is_symlink():
            raise ValueError(f"品牌素材不得为符号链接：{rel}")

        if disk.is_file():
            raw = disk.read_bytes()
            if ext != expected_ext or not detect_magic_ok(ext, raw):
                raise ValueError(f"磁盘素材 {rel} 魔数或扩展名无效（要求 {expected_ext}）")
            if ext == ".webp" and len(raw) > max_bytes:
                if not optimize:
                    raise ValueError(f"磁盘素材 {rel} 体积 {len(raw)} 超过上限 {max_bytes}")
                raw = optimize_webp_bytes(raw, max_bytes=max_bytes)
                _atomic_write_bytes(disk, raw)
                if rel not in optimized_paths:
                    optimized_paths.append(rel)
            elif len(raw) > max_bytes:
                raise ValueError(f"磁盘素材 {rel} 体积 {len(raw)} 超过上限 {max_bytes}")

            entry["sha256"] = hashlib.sha256(raw).hexdigest()
            entry["bytes"] = len(raw)
            entry["optional_local_asset"] = False
            if ext == ".webp":
                dims = parse_webp_dimensions(raw)
                if dims is not None:
                    entry["dimensions"] = f"{dims[0]}x{dims[1]}"
            locked_paths.append(rel)
        else:
            entry["optional_local_asset"] = True
            entry.pop("sha256", None)
            entry.pop("bytes", None)
            missing_optional_paths.append(rel)

    # Preserve optional_local_asset: true on drop-in Live2D/Spine backends.
    pipeline = manifest.get("avatar_pipeline")
    if isinstance(pipeline, dict) and isinstance(pipeline.get("backends"), list):
        for backend in pipeline["backends"]:
            if isinstance(backend, dict) and backend.get("id") in {"live2d-cubism", "spine-skeleton"}:
                backend["optional_local_asset"] = True

    manifest["license_file"] = LICENSE_REL.as_posix()

    serialized = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _atomic_write_bytes(manifest_path, serialized)

    return {
        "ok": True,
        "manifest": MANIFEST_REL.as_posix(),
        "imported": imported_paths,
        "optimized": optimized_paths,
        "locked": locked_paths,
        "missing_optional": missing_optional_paths,
    }


def verify_brand_assets(root: Path = REPO_ROOT) -> dict[str, Any]:
    """Read-only verification for CI: required assets present, SHA-256/magic/size/license valid, no stray files."""
    root = Path(root).resolve()
    issues: list[str] = []

    manifest_path = root / MANIFEST_REL
    if not manifest_path.is_file():
        return {"ok": False, "checked": 0, "required": 0, "issues": [f"缺少品牌清单：{MANIFEST_REL.as_posix()}"]}

    license_path = root / LICENSE_REL
    if not license_path.is_file() or license_path.stat().st_size == 0:
        issues.append(f"缺少品牌许可声明文件：{LICENSE_REL.as_posix()}")

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"ok": False, "checked": 0, "required": 0, "issues": [f"asset-manifest.json 解析失败：{exc}"]}

    # Verify required SVG symbols exist.
    for sym in manifest.get("symbols") or []:
        if not isinstance(sym, dict):
            continue
        rel = str(sym.get("path") or "").replace("\\", "/").strip()
        if rel and not (root / rel).is_file():
            issues.append(f"缺少必需矢量符号：{rel}")

    targets = _collect_manifest_targets(manifest)
    registered_paths = {rel for _, _, rel in targets}
    required_count = 0
    checked_count = 0

    for _, entry, rel in targets:
        parent_posix = Path(rel).parent.as_posix()
        expected_ext, max_bytes = WHITELIST_DIR_RULES[parent_posix]
        disk = root / rel
        is_optional = bool(entry.get("optional_local_asset", True))
        if not is_optional:
            required_count += 1

        if disk.is_symlink():
            issues.append(f"品牌资产不得为符号链接：{rel}")
            continue

        if not disk.is_file():
            if not is_optional:
                issues.append(f"缺少必需品牌资产：{rel}")
            continue

        checked_count += 1
        raw = disk.read_bytes()
        ext = disk.suffix.lower()
        if ext != expected_ext or not detect_magic_ok(ext, raw):
            issues.append(f"魔数或扩展名不匹配：{rel}")
        if len(raw) > max_bytes:
            issues.append(f"体积超限（{len(raw)} > {max_bytes}）：{rel}")
        lic = entry.get("license")
        if not isinstance(lic, str) or not lic.strip():
            issues.append(f"缺少 license 字段：{rel}")
        expected_sha = entry.get("sha256")
        actual_sha = hashlib.sha256(raw).hexdigest()
        if not isinstance(expected_sha, str) or not SHA256_RE.fullmatch(expected_sha.lower()):
            issues.append(f"缺少合法 sha256 字段：{rel}")
        elif actual_sha != expected_sha.lower():
            issues.append(f"SHA-256 不一致：{rel} (expected {expected_sha}, got {actual_sha})")
        if "bytes" in entry and entry["bytes"] != len(raw):
            issues.append(f"bytes 长度不一致：{rel} (expected {entry['bytes']}, got {len(raw)})")

    if required_count == 0:
        issues.append("asset-manifest.json 中未锁定任何必需视觉/字体资产（optional_local_asset == false）")

    # Verify mascot_assets route consistency and v3.4 (9-file) vs v3.5 (25-file) completeness.
    mascot_items = [e for e in (manifest.get("mascot_assets") or []) if isinstance(e, dict)]
    if mascot_items:
        mascot_names: set[str] = set()
        for entry in mascot_items:
            rel = str(entry.get("path") or "").replace("\\", "/").strip()
            fname = Path(rel).name if rel else ""
            if fname:
                mascot_names.add(fname)
                expected_url = f"/brand/mascot/{fname}"
                if entry.get("web_url") and entry.get("web_url") != expected_url:
                    issues.append(f"mascot web_url 与路径不一致：{rel} ({entry.get('web_url')} != {expected_url})")
        if len(mascot_names) > len(V34_BASELINE_MASCOT_FILES) and mascot_names != V35_MASCOT_FILE_SET:
            missing_v35 = sorted(V35_MASCOT_FILE_SET - mascot_names)
            extra_v35 = sorted(mascot_names - V35_MASCOT_FILE_SET)
            if missing_v35:
                issues.append(f"v3.5 Mascot 资产不完整（缺 {len(missing_v35)} 张）：{', '.join(missing_v35[:8])}")
            if extra_v35:
                issues.append(f"存在非标准 Mascot 资产条目：{', '.join(extra_v35[:8])}")

    # Verify no unregistered files sit inside the 4 whitelisted binary directories.
    for dir_rel in WHITELIST_DIR_RULES:
        base = root / dir_rel
        if not base.is_dir():
            continue
        for item in sorted(base.rglob("*")):
            if not item.is_file() and not item.is_symlink():
                continue
            rel_posix = item.relative_to(root).as_posix()
            if rel_posix not in registered_paths:
                issues.append(f"白名单目录存在未在 asset-manifest.json 登记的文件：{rel_posix}")

    return {
        "ok": not issues,
        "required": required_count,
        "checked": checked_count,
        "issues": issues,
    }


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="Avalon 仓库根目录")
    parser.add_argument("--source", type=Path, default=None, help="可选本地素材目录或 .zip/.tar.gz 压缩包路径")
    parser.add_argument("--no-optimize", action="store_true", help="禁用超限 WebP 自动压缩")
    parser.add_argument("--check", action="store_true", help="只读模式：校验必需资产完整性、SHA-256、魔数与体积")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")
    args = parser.parse_args(argv)

    if args.check:
        result = verify_brand_assets(args.root)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            for issue in result["issues"]:
                print(f"[FAIL] {issue}")
            status = "PASS" if result["ok"] else "FAIL"
            print(
                f"[{status}] 核验必需品牌资产 {result['required']} 项（实检磁盘文件 {result['checked']} 项），"
                f"发现 {len(result['issues'])} 项问题。"
            )
        return 0 if result["ok"] else 1

    result = sync_brand_assets(args.root, source=args.source, optimize=not args.no_optimize)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"已更新 {result['manifest']}：锁定 {len(result['locked'])} 项，新导入 {len(result['imported'])} 项，重压优化 {len(result['optimized'])} 项，待同步可选资产 {len(result['missing_optional'])} 项。")
        for rel in result["locked"]:
            print(f"  [LOCKED]   {rel}")
        for rel in result["missing_optional"]:
            print(f"  [OPTIONAL] {rel} (待从源目录/归档同步)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
