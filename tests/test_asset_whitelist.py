"""Tests for brand asset whitelist gate, sync_brand_assets tool, and portable bundle asset checks."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile

from desk import server as relay_server, windows_avalon_bundle
from probes import publication_check
from scripts import sync_brand_assets

REPO_ROOT = Path(__file__).resolve().parents[1]
V34_BASELINE_MASCOT_FILES = (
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
V35_MASCOT_FORMS = ("knight", "scholar", "traveler", "explorer", "poet")
V35_MASCOT_EXPRESSIONS = ("", "-blink", "-happy", "-thinking")
V35_EXPECTED_MASCOT_FILES = tuple(
    [
        f"saber-mascot-{form}{expr}.webp"
        for form in V35_MASCOT_FORMS
        for expr in V35_MASCOT_EXPRESSIONS
    ]
    + [
        "saber-mascot-paws.webp",
        "saber-mascot-paws-scholar.webp",
        "saber-mascot-paws-traveler.webp",
        "saber-mascot-paws-explorer.webp",
        "saber-mascot-paws-poet.webp",
    ]
)
EXPECTED_MASCOT_FILES = V34_BASELINE_MASCOT_FILES


def expected_mascot_files_for_manifest(manifest: dict) -> tuple[str, ...]:
    """Return the expected mascot filename set for either Wave A (9 baseline) or Wave B (25 v3.5) manifests."""
    entries = manifest.get("mascot_assets") or []
    if len(entries) >= len(V35_EXPECTED_MASCOT_FILES):
        return V35_EXPECTED_MASCOT_FILES
    return V34_BASELINE_MASCOT_FILES


def _make_valid_vp8l_webp(width: int = 16, height: int = 16, extra_pad: int = 0) -> bytes:
    """Build a minimal syntactically valid VP8L WebP byte payload with exact dimensions."""
    bits = ((width - 1) & 0x3FFF) | (((height - 1) & 0x3FFF) << 14)
    chunk_data = b"\x2f" + struct.pack("<I", bits) + (b"\x00" * (16 + extra_pad))
    if len(chunk_data) % 2:
        chunk_data += b"\x00"
    vp8l = b"VP8L" + struct.pack("<I", len(chunk_data)) + chunk_data
    riff_size = 4 + len(vp8l)
    return b"RIFF" + struct.pack("<I", riff_size) + b"WEBP" + vp8l


def _make_valid_woff2(extra_pad: int = 64) -> bytes:
    """Build a minimal binary payload with valid 48-byte wOF2 header signature and exact length."""
    total_len = max(48, extra_pad)
    header = struct.pack(">4sII", b"wOF2", 0x00010000, total_len) + (b"\x00" * 36)
    body = (b"\x00\x01\x02\x03" * ((total_len - 48) // 4 + 1))[: total_len - 48]
    return header + body


def _init_temp_git_repo(root: Path, manifest: dict) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

    git("init", "--quiet")
    git("config", "user.email", "test@avalon.local")
    git("config", "user.name", "Avalon Test")

    (root / ".gitignore").write_text(
        "*.png\n"
        "*.webp\n"
        "*.woff2\n"
        "!assets/brand/avalon/fonts/*.woff2\n"
        "!assets/brand/avalon/characters/saber/*.webp\n"
        "!assets/brand/avalon/scenes/*.webp\n"
        "!assets/brand/avalon/mascot/*.webp\n",
        encoding="utf-8",
    )
    brand_dir = root / "assets" / "brand" / "avalon"
    brand_dir.mkdir(parents=True, exist_ok=True)
    (brand_dir / "ASSETS_LICENSE.md").write_text("# Test License\n", encoding="utf-8")
    (brand_dir / "asset-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    git("add", ".gitignore", "assets/brand/avalon/ASSETS_LICENSE.md", "assets/brand/avalon/asset-manifest.json")


class BrandAssetWhitelistRepoTests(unittest.TestCase):
    def test_repo_fonts_license_gitignore_and_ci_gates(self) -> None:
        license_file = REPO_ROOT / "assets" / "brand" / "avalon" / "ASSETS_LICENSE.md"
        self.assertTrue(license_file.is_file())
        lic_text = license_file.read_text(encoding="utf-8")
        self.assertIn("GNU AGPL-3.0", lic_text)
        self.assertIn("SIL Open Font License", lic_text)
        self.assertIn("InterVariable.woff2", lic_text)
        self.assertIn("JetBrainsMono-Variable.woff2", lic_text)
        self.assertIn("Avalon Brand IP License", lic_text)
        self.assertIn("mascot/*.webp", lic_text)

        gitignore_text = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("*.webp", gitignore_text)
        self.assertIn("*.woff2", gitignore_text)
        self.assertIn("!assets/brand/avalon/fonts/*.woff2", gitignore_text)
        self.assertIn("!assets/brand/avalon/characters/saber/*.webp", gitignore_text)
        self.assertIn("!assets/brand/avalon/scenes/*.webp", gitignore_text)
        self.assertIn("!assets/brand/avalon/mascot/*.webp", gitignore_text)

        manifest = json.loads(
            (REPO_ROOT / "assets" / "brand" / "avalon" / "asset-manifest.json").read_text(encoding="utf-8")
        )
        typo = {e["id"]: e for e in manifest["typography_assets"]}
        for font_id in ("inter-variable", "jetbrains-mono-variable"):
            entry = typo[font_id]
            self.assertFalse(entry["optional_local_asset"])
            font_path = REPO_ROOT / entry["path"]
            self.assertTrue(font_path.is_file(), f"Missing font {entry['path']}")
            raw = font_path.read_bytes()
            self.assertEqual(raw[:4], b"wOF2")
            self.assertLessEqual(len(raw), 500 * 1024)
            self.assertEqual(hashlib.sha256(raw).hexdigest(), entry["sha256"])
            self.assertEqual(len(raw), entry["bytes"])
            self.assertTrue(entry.get("license"))

        backends = {b["id"]: b for b in manifest["avatar_pipeline"]["backends"]}
        self.assertTrue(backends["live2d-cubism"]["optional_local_asset"])
        self.assertTrue(backends["spine-skeleton"]["optional_local_asset"])

        mascot_entries = {e["web_url"]: e for e in manifest.get("mascot_assets", [])}
        expected_mascots = expected_mascot_files_for_manifest(manifest)
        self.assertEqual(len(mascot_entries), len(expected_mascots))
        self.assertEqual(len(V35_EXPECTED_MASCOT_FILES), 25)
        self.assertTrue(set(V34_BASELINE_MASCOT_FILES).issubset(set(V35_EXPECTED_MASCOT_FILES)))
        for fname in expected_mascots:
            web_url = f"/brand/mascot/{fname}"
            self.assertIn(web_url, mascot_entries)
            self.assertEqual(mascot_entries[web_url]["path"], f"assets/brand/avalon/mascot/{fname}")
            self.assertTrue(mascot_entries[web_url].get("license"))
            self.assertEqual(relay_server.BRAND_ASSETS.get(web_url), (f"mascot/{fname}", "image/webp"))
        # BRAND_ASSETS must always expose all 25 v3.5 mascot routes regardless of 9-file vs 25-file manifest state.
        for fname in V35_EXPECTED_MASCOT_FILES:
            web_url = f"/brand/mascot/{fname}"
            self.assertEqual(relay_server.BRAND_ASSETS.get(web_url), (f"mascot/{fname}", "image/webp"))
        # STATIC allowlist must include v3.5 split CSS and pure-JS QR module.
        self.assertEqual(relay_server.STATIC.get("/v35-ui.css"), "v35-ui.css")
        self.assertEqual(relay_server.STATIC.get("/v35-mascot.css"), "v35-mascot.css")
        self.assertEqual(relay_server.STATIC.get("/qr-svg.js"), "qr-svg.js")
        self.assertIn("mascot_assets", windows_avalon_bundle._BRAND_SECTIONS)

        check_res = sync_brand_assets.verify_brand_assets(REPO_ROOT)
        self.assertTrue(check_res["ok"], check_res["issues"])
        self.assertGreaterEqual(check_res["required"], 2)

        cli_proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "sync_brand_assets.py"), "--check"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(cli_proc.returncode, 0, cli_proc.stdout + cli_proc.stderr)
        self.assertIn("[PASS]", cli_proc.stdout)

        ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        win_rel_text = (REPO_ROOT / ".github" / "workflows" / "windows-release.yml").read_text(encoding="utf-8")
        self.assertIn("probes.publication_check", ci_text)
        self.assertIn("probes.publication_check", win_rel_text)

    def test_repo_publication_check_passes_with_whitelisted_fonts(self) -> None:
        checked, problems = publication_check.check(REPO_ROOT)
        self.assertIn(Path("assets/brand/avalon/fonts/InterVariable.woff2"), checked)
        self.assertIn(Path("assets/brand/avalon/fonts/JetBrainsMono-Variable.woff2"), checked)
        self.assertEqual(problems, set(), f"Unexpected publication issues: {problems}")

    def test_rendered_manifest_available_entries_are_routable_without_404(self) -> None:
        rendered = json.loads(relay_server.render_brand_asset_manifest().decode("utf-8"))
        brand_root = REPO_ROOT / "assets" / "brand" / "avalon"
        checked_routes = 0
        for section in ("typography_assets", "character_assets", "scene_assets", "mascot_assets"):
            for entry in rendered.get(section, []):
                if not entry.get("available"):
                    continue
                web_url = entry.get("web_url")
                if not web_url:
                    continue
                self.assertIn(
                    web_url,
                    relay_server.BRAND_ASSETS,
                    f"Manifest reports available=True for {web_url}, but BRAND_ASSETS has no route",
                )
                rel, _media = relay_server.BRAND_ASSETS[web_url]
                disk_file = brand_root / rel
                if entry.get("minimal_fallback"):
                    self.assertFalse(disk_file.exists(), f"Unexpected original {disk_file}")
                    svg, mime = relay_server.minimal_brand_fallback(web_url)
                    self.assertEqual(mime, "image/svg+xml")
                    self.assertIn(b"<svg", svg)
                else:
                    self.assertTrue(disk_file.is_file() and not disk_file.is_symlink(), f"Missing disk file {disk_file}")
                checked_routes += 1
        self.assertGreaterEqual(checked_routes, len(V34_BASELINE_MASCOT_FILES) + 2)

    def test_v35_25_mascot_sync_lock_verify_and_route_parity(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avalon-v35-25mascots-") as tmp:
            root = Path(tmp)
            # Start from a 9-file v3.4 baseline manifest and import all 25 v3.5 mascot sprites.
            baseline_entries = [
                {
                    "id": fname[:-5],
                    "path": f"assets/brand/avalon/mascot/{fname}",
                    "web_url": f"/brand/mascot/{fname}",
                    "license": "Avalon Brand IP License",
                    "optional_local_asset": True,
                }
                for fname in V34_BASELINE_MASCOT_FILES
            ]
            manifest = {
                "symbols": [],
                "typography_assets": [],
                "character_assets": [],
                "scene_assets": [],
                "mascot_assets": baseline_entries,
            }
            _init_temp_git_repo(root, manifest)

            incoming = root / "v35-25-pack"
            incoming.mkdir(parents=True, exist_ok=True)
            for idx, fname in enumerate(V35_EXPECTED_MASCOT_FILES):
                blob = _make_valid_vp8l_webp(512, 384, extra_pad=128 + idx * 8)
                self.assertLessEqual(len(blob), 250 * 1024)
                (incoming / fname).write_bytes(blob)

            sync_res = sync_brand_assets.sync_brand_assets(root, source=incoming, optimize=False)
            self.assertTrue(sync_res["ok"])
            self.assertEqual(len(sync_res["locked"]), 25)
            self.assertEqual(sync_res["missing_optional"], [])

            chk = sync_brand_assets.verify_brand_assets(root)
            self.assertTrue(chk["ok"], chk["issues"])
            self.assertEqual(chk["required"], 25)
            self.assertEqual(chk["checked"], 25)

            brand_root = root / "assets" / "brand" / "avalon"
            rendered = json.loads(relay_server.render_brand_asset_manifest(brand_root=brand_root).decode("utf-8"))
            self.assertEqual(len(rendered["mascot_assets"]), 25)
            self.assertEqual(expected_mascot_files_for_manifest(rendered), V35_EXPECTED_MASCOT_FILES)
            for entry in rendered["mascot_assets"]:
                self.assertTrue(entry["available"], f"Expected available=True for {entry['web_url']}")
                self.assertIn(entry["web_url"], relay_server.BRAND_ASSETS)
                rel, media = relay_server.BRAND_ASSETS[entry["web_url"]]
                self.assertEqual(media, "image/webp")
                self.assertTrue((brand_root / rel).is_file())

            # Partial expansion (e.g., 12 of 25 files registered) must fail verify_brand_assets.
            partial_manifest = json.loads((brand_root / "asset-manifest.json").read_text(encoding="utf-8"))
            removed = partial_manifest["mascot_assets"].pop()
            (root / removed["path"]).unlink()
            (brand_root / "asset-manifest.json").write_text(
                json.dumps(partial_manifest, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            bad_partial = sync_brand_assets.verify_brand_assets(root)
            self.assertFalse(bad_partial["ok"])
            self.assertTrue(any("不完整" in issue for issue in bad_partial["issues"]), bad_partial["issues"])


class PublicationCheckWhitelistEnforcementTests(unittest.TestCase):
    def test_valid_whitelisted_woff2_and_webp_pass_worktree_and_staged(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avalon-wl-pass-") as tmp:
            root = Path(tmp)
            font_raw = _make_valid_woff2(1024)
            char_raw = _make_valid_vp8l_webp(384, 384)
            scene_raw = _make_valid_vp8l_webp(1376, 768)
            manifest = {
                "typography_assets": [{
                    "id": "inter-variable",
                    "path": "assets/brand/avalon/fonts/InterVariable.woff2",
                    "license": "SIL Open Font License 1.1",
                    "sha256": hashlib.sha256(font_raw).hexdigest(),
                    "bytes": len(font_raw),
                    "optional_local_asset": False,
                }],
                "character_assets": [{
                    "id": "saber-knight-avatar",
                    "path": "assets/brand/avalon/characters/saber/saber-knight-avatar.webp",
                    "license": "Avalon Brand IP License",
                    "sha256": hashlib.sha256(char_raw).hexdigest(),
                    "bytes": len(char_raw),
                    "optional_local_asset": False,
                }],
                "scene_assets": [{
                    "id": "sanctuary-backdrop-knight",
                    "path": "assets/brand/avalon/scenes/sanctuary-backdrop-knight.webp",
                    "license": "Avalon Brand IP License",
                    "sha256": hashlib.sha256(scene_raw).hexdigest(),
                    "bytes": len(scene_raw),
                    "optional_local_asset": False,
                }],
            }
            _init_temp_git_repo(root, manifest)

            for rel, blob in (
                ("assets/brand/avalon/fonts/InterVariable.woff2", font_raw),
                ("assets/brand/avalon/characters/saber/saber-knight-avatar.webp", char_raw),
                ("assets/brand/avalon/scenes/sanctuary-backdrop-knight.webp", scene_raw),
            ):
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(blob)

            # Untracked worktree check passes
            _, issues_wt = publication_check.check(root)
            self.assertEqual(issues_wt, set(), f"Worktree should pass: {issues_wt}")

            # Staged index check also passes
            subprocess.run(
                [
                    "git", "-C", str(root), "add",
                    "assets/brand/avalon/fonts/InterVariable.woff2",
                    "assets/brand/avalon/characters/saber/saber-knight-avatar.webp",
                    "assets/brand/avalon/scenes/sanctuary-backdrop-knight.webp",
                ],
                check=True,
                capture_output=True,
            )
            _, issues_staged = publication_check.check(root)
            self.assertEqual(issues_staged, set(), f"Staged should pass: {issues_staged}")

    def test_violation_1_non_whitelist_binary_and_wrong_dir_blocked(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avalon-wl-v1-") as tmp:
            root = Path(tmp)
            _init_temp_git_repo(root, {"typography_assets": [], "character_assets": [], "scene_assets": []})

            # Non-whitelisted binary anywhere in repo (e.g. .bin or forced .png / stray .webp)
            (root / "mystery.bin").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR")
            stray_webp = root / "assets" / "brand" / "avalon" / "stray.webp"
            stray_webp.write_bytes(_make_valid_vp8l_webp())
            subprocess.run(["git", "-C", str(root), "add", "-f", "assets/brand/avalon/stray.webp"], check=True, capture_output=True)

            # Wrong extension (.webp inside fonts/)
            wrong_ext = root / "assets" / "brand" / "avalon" / "fonts" / "bad.webp"
            wrong_ext.parent.mkdir(parents=True, exist_ok=True)
            wrong_ext.write_bytes(_make_valid_vp8l_webp())
            subprocess.run(["git", "-C", str(root), "add", "-f", "assets/brand/avalon/fonts/bad.webp"], check=True, capture_output=True)

            _, issues = publication_check.check(root)
            issue_paths = {p.as_posix() for p, _ in issues}
            self.assertIn("mystery.bin", issue_paths)
            self.assertIn("assets/brand/avalon/stray.webp", issue_paths)
            self.assertIn("assets/brand/avalon/fonts/bad.webp", issue_paths)
            self.assertIn((Path("mystery.bin"), "二进制或超大文件，需单独审阅"), issues)

            # Direct helper check rejects nested paths or wrong dir
            nested_reasons = publication_check.check_whitelisted_brand_asset(
                Path("assets/brand/avalon/characters/saber/nested/x.webp"),
                _make_valid_vp8l_webp(),
                {},
            )
            self.assertTrue(nested_reasons)

    def test_violation_2_unregistered_webp_in_whitelist_dir_blocked(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avalon-wl-v2-") as tmp:
            root = Path(tmp)
            _init_temp_git_repo(root, {"typography_assets": [], "character_assets": [], "scene_assets": []})
            p = root / "assets" / "brand" / "avalon" / "scenes" / "unregistered.webp"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(_make_valid_vp8l_webp())

            _, issues = publication_check.check(root)
            self.assertTrue(
                any(path.as_posix() == "assets/brand/avalon/scenes/unregistered.webp" and "未在 asset-manifest.json 登记" in msg for path, msg in issues),
                issues,
            )

    def test_violation_3_forged_magic_blocked_even_with_matching_sha256(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avalon-wl-v3-") as tmp:
            root = Path(tmp)
            fake_webp = b"\x89PNG\r\n\x1a\nFAKE_PNG_PRETENED_WEBP"
            fake_woff2 = b"OTTO\x00\x01\x00\x00NOT_WOFF2_PAYLOAD"
            manifest = {
                "typography_assets": [{
                    "id": "inter-variable",
                    "path": "assets/brand/avalon/fonts/InterVariable.woff2",
                    "license": "SIL Open Font License 1.1",
                    "sha256": hashlib.sha256(fake_woff2).hexdigest(),
                    "bytes": len(fake_woff2),
                }],
                "character_assets": [{
                    "id": "saber-knight-avatar",
                    "path": "assets/brand/avalon/characters/saber/saber-knight-avatar.webp",
                    "license": "Avalon Brand IP License",
                    "sha256": hashlib.sha256(fake_webp).hexdigest(),
                    "bytes": len(fake_webp),
                }],
                "scene_assets": [],
            }
            _init_temp_git_repo(root, manifest)
            (root / "assets/brand/avalon/fonts").mkdir(parents=True, exist_ok=True)
            (root / "assets/brand/avalon/characters/saber").mkdir(parents=True, exist_ok=True)
            (root / "assets/brand/avalon/fonts/InterVariable.woff2").write_bytes(fake_woff2)
            (root / "assets/brand/avalon/characters/saber/saber-knight-avatar.webp").write_bytes(fake_webp)

            _, issues = publication_check.check(root)
            self.assertTrue(
                any(p.name == "InterVariable.woff2" and "魔数" in msg for p, msg in issues),
                issues,
            )
            self.assertTrue(
                any(p.name == "saber-knight-avatar.webp" and "魔数" in msg for p, msg in issues),
                issues,
            )

    def test_violation_4_oversized_webp_and_woff2_blocked(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avalon-wl-v4-") as tmp:
            root = Path(tmp)
            big_webp = _make_valid_vp8l_webp(32, 32, extra_pad=600 * 1024 + 32)
            big_woff2 = _make_valid_woff2(500 * 1024 + 64)
            self.assertGreater(len(big_webp), 600 * 1024)
            self.assertGreater(len(big_woff2), 500 * 1024)
            manifest = {
                "typography_assets": [{
                    "id": "inter-variable",
                    "path": "assets/brand/avalon/fonts/InterVariable.woff2",
                    "license": "SIL Open Font License 1.1",
                    "sha256": hashlib.sha256(big_woff2).hexdigest(),
                    "bytes": len(big_woff2),
                }],
                "character_assets": [],
                "scene_assets": [{
                    "id": "sanctuary-backdrop-knight",
                    "path": "assets/brand/avalon/scenes/sanctuary-backdrop-knight.webp",
                    "license": "Avalon Brand IP License",
                    "sha256": hashlib.sha256(big_webp).hexdigest(),
                    "bytes": len(big_webp),
                }],
            }
            _init_temp_git_repo(root, manifest)
            (root / "assets/brand/avalon/fonts").mkdir(parents=True, exist_ok=True)
            (root / "assets/brand/avalon/scenes").mkdir(parents=True, exist_ok=True)
            (root / "assets/brand/avalon/fonts/InterVariable.woff2").write_bytes(big_woff2)
            (root / "assets/brand/avalon/scenes/sanctuary-backdrop-knight.webp").write_bytes(big_webp)

            _, issues = publication_check.check(root)
            self.assertTrue(any(p.name == "InterVariable.woff2" and "体积超出上限" in msg for p, msg in issues), issues)
            self.assertTrue(any(p.name == "sanctuary-backdrop-knight.webp" and "体积超出上限" in msg for p, msg in issues), issues)

    def test_violation_5_sha256_tampering_caught_in_worktree_and_staged_index(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avalon-wl-v5-") as tmp:
            root = Path(tmp)
            orig_webp = _make_valid_vp8l_webp(64, 64)
            tampered_webp = orig_webp[:-1] + bytes([orig_webp[-1] ^ 0xFF])
            manifest = {
                "typography_assets": [],
                "character_assets": [{
                    "id": "saber-knight-avatar",
                    "path": "assets/brand/avalon/characters/saber/saber-knight-avatar.webp",
                    "license": "Avalon Brand IP License",
                    "sha256": hashlib.sha256(orig_webp).hexdigest(),
                    "bytes": len(orig_webp),
                }],
                "scene_assets": [],
            }
            _init_temp_git_repo(root, manifest)
            target = root / "assets/brand/avalon/characters/saber/saber-knight-avatar.webp"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(tampered_webp)

            _, issues_wt = publication_check.check(root)
            self.assertTrue(any("SHA-256" in msg for _, msg in issues_wt), issues_wt)

            # Stage tampered file while manifest still holds original hash -> staged check also flags it
            subprocess.run(["git", "-C", str(root), "add", str(target)], check=True, capture_output=True)
            target.write_bytes(orig_webp)  # worktree restored, staged blob still tampered!
            _, issues_staged = publication_check.check(root)
            self.assertTrue(any(msg.startswith("暂存区：") and "SHA-256" in msg for _, msg in issues_staged), issues_staged)

    def test_violation_6_missing_license_blocked(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avalon-wl-v6-") as tmp:
            root = Path(tmp)
            webp = _make_valid_vp8l_webp(64, 64)
            manifest = {
                "typography_assets": [],
                "character_assets": [{
                    "id": "saber-knight-avatar",
                    "path": "assets/brand/avalon/characters/saber/saber-knight-avatar.webp",
                    "license": "   ",
                    "sha256": hashlib.sha256(webp).hexdigest(),
                    "bytes": len(webp),
                }],
                "scene_assets": [],
            }
            _init_temp_git_repo(root, manifest)
            target = root / "assets/brand/avalon/characters/saber/saber-knight-avatar.webp"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(webp)

            _, issues = publication_check.check(root)
            self.assertTrue(any("缺少 license 声明" in msg for _, msg in issues), issues)

    def test_mascot_whitelist_250kib_budget_unregistered_and_dynamic_available(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avalon-wl-mascot-") as tmp:
            root = Path(tmp)
            ok_mascot = _make_valid_vp8l_webp(512, 512, extra_pad=4096)
            ok_paws = _make_valid_vp8l_webp(512, 160, extra_pad=2048)
            manifest = {
                "symbols": [],
                "typography_assets": [],
                "character_assets": [],
                "scene_assets": [],
                "mascot_assets": [
                    {
                        "id": "saber-mascot-knight",
                        "path": "assets/brand/avalon/mascot/saber-mascot-knight.webp",
                        "web_url": "/brand/mascot/saber-mascot-knight.webp",
                        "license": "Avalon Brand IP License",
                        "sha256": hashlib.sha256(ok_mascot).hexdigest(),
                        "bytes": len(ok_mascot),
                        "optional_local_asset": False,
                    },
                    {
                        "id": "saber-mascot-paws",
                        "path": "assets/brand/avalon/mascot/saber-mascot-paws.webp",
                        "web_url": "/brand/mascot/saber-mascot-paws.webp",
                        "license": "Avalon Brand IP License",
                        "optional_local_asset": True,
                    },
                ],
            }
            _init_temp_git_repo(root, manifest)

            brand_root = root / "assets" / "brand" / "avalon"
            mascot_dir = brand_root / "mascot"
            mascot_dir.mkdir(parents=True, exist_ok=True)
            knight_path = mascot_dir / "saber-mascot-knight.webp"
            paws_path = mascot_dir / "saber-mascot-paws.webp"

            # Before file exists on disk: render_brand_asset_manifest injects available=False.
            before = json.loads(relay_server.render_brand_asset_manifest(brand_root=brand_root).decode("utf-8"))
            before_by_id = {m["id"]: m for m in before["mascot_assets"]}
            self.assertFalse(before_by_id["saber-mascot-knight"]["available"])
            self.assertFalse(before_by_id["saber-mascot-paws"]["available"])

            # Valid <= 250 KiB mascot passes worktree & staged publication_check and flips available=True.
            knight_path.write_bytes(ok_mascot)
            subprocess.run(
                ["git", "-C", str(root), "add", "assets/brand/avalon/mascot/saber-mascot-knight.webp"],
                check=True,
                capture_output=True,
            )
            checked, issues = publication_check.check(root)
            self.assertIn(Path("assets/brand/avalon/mascot/saber-mascot-knight.webp"), checked)
            self.assertEqual(issues, set(), issues)

            after = json.loads(relay_server.render_brand_asset_manifest(brand_root=brand_root).decode("utf-8"))
            after_by_id = {m["id"]: m for m in after["mascot_assets"]}
            self.assertTrue(after_by_id["saber-mascot-knight"]["available"])
            self.assertFalse(after_by_id["saber-mascot-paws"]["available"])

            # Unregistered WebP in mascot/ is blocked.
            stray_path = mascot_dir / "stray-mascot.webp"
            stray_path.write_bytes(ok_paws)
            _, stray_issues = publication_check.check(root)
            self.assertTrue(
                any(
                    p.as_posix() == "assets/brand/avalon/mascot/stray-mascot.webp"
                    and "未在 asset-manifest.json 登记" in msg
                    for p, msg in stray_issues
                ),
                stray_issues,
            )
            stray_path.unlink()

            # Oversized mascot (> 250 KiB, even though < 600 KiB) is strictly blocked!
            big_mascot = _make_valid_vp8l_webp(512, 512, extra_pad=260 * 1024)
            self.assertGreater(len(big_mascot), 250 * 1024)
            self.assertLess(len(big_mascot), 600 * 1024)
            manifest["mascot_assets"][0]["sha256"] = hashlib.sha256(big_mascot).hexdigest()
            manifest["mascot_assets"][0]["bytes"] = len(big_mascot)
            (brand_root / "asset-manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            knight_path.write_bytes(big_mascot)
            _, big_issues = publication_check.check(root)
            self.assertTrue(
                any(
                    p.as_posix() == "assets/brand/avalon/mascot/saber-mascot-knight.webp"
                    and ">250 KiB" in msg
                    for p, msg in big_issues
                ),
                big_issues,
            )

            # sync_brand_assets imports mascot WebPs from a directory, locks SHA-256 & passes verify_brand_assets.
            knight_path.unlink()
            src_dir = root / "incoming-mascot"
            src_dir.mkdir(parents=True, exist_ok=True)
            (src_dir / "saber-mascot-knight.webp").write_bytes(ok_mascot)
            (src_dir / "saber-mascot-paws.webp").write_bytes(ok_paws)
            sync_res = sync_brand_assets.sync_brand_assets(root, source=src_dir, optimize=False)
            self.assertTrue(sync_res["ok"])
            self.assertIn("assets/brand/avalon/mascot/saber-mascot-knight.webp", sync_res["locked"])
            self.assertIn("assets/brand/avalon/mascot/saber-mascot-paws.webp", sync_res["locked"])
            chk = sync_brand_assets.verify_brand_assets(root)
            self.assertTrue(chk["ok"], chk["issues"])
            self.assertEqual(chk["required"], 2)


class SyncScriptAndPortableBundleTests(unittest.TestCase):
    def test_sync_brand_assets_imports_zip_locks_sha256_and_passes_gate(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avalon-sync-test-") as tmp:
            root = Path(tmp)
            font_raw = _make_valid_woff2(512)
            char_raw = _make_valid_vp8l_webp(384, 384)
            manifest = {
                "symbols": [],
                "typography_assets": [{
                    "id": "inter-variable",
                    "path": "assets/brand/avalon/fonts/InterVariable.woff2",
                    "optional_local_asset": True,
                }],
                "character_assets": [
                    {
                        "id": "saber-knight-avatar",
                        "path": "assets/brand/avalon/characters/saber/saber-knight-avatar.webp",
                        "optional_local_asset": True,
                    },
                    {
                        "id": "saber-poet",
                        "path": "assets/brand/avalon/characters/saber/saber-poet.webp",
                        "optional_local_asset": True,
                    },
                ],
                "scene_assets": [],
                "avatar_pipeline": {
                    "backends": [
                        {"id": "live2d-cubism", "status": "ready-drop-in"},
                        {"id": "spine-skeleton", "status": "ready-drop-in"},
                    ]
                },
            }
            _init_temp_git_repo(root, manifest)

            src_zip = root / "incoming-pack.zip"
            with zipfile.ZipFile(src_zip, "w") as zf:
                zf.writestr("fonts/InterVariable.woff2", font_raw)
                zf.writestr("saber-knight-avatar.webp", char_raw)
                zf.writestr("ignored-random.png", b"\x89PNG\r\n\x1a\n")

            res = sync_brand_assets.sync_brand_assets(root, source=src_zip)
            self.assertTrue(res["ok"])
            self.assertEqual(len(res["imported"]), 2)
            self.assertIn("assets/brand/avalon/fonts/InterVariable.woff2", res["locked"])
            self.assertIn("assets/brand/avalon/characters/saber/saber-knight-avatar.webp", res["locked"])
            self.assertIn("assets/brand/avalon/characters/saber/saber-poet.webp", res["missing_optional"])

            updated = json.loads((root / "assets/brand/avalon/asset-manifest.json").read_text(encoding="utf-8"))
            char_by_id = {c["id"]: c for c in updated["character_assets"]}
            self.assertFalse(char_by_id["saber-knight-avatar"]["optional_local_asset"])
            self.assertEqual(char_by_id["saber-knight-avatar"]["dimensions"], "384x384")
            self.assertEqual(char_by_id["saber-knight-avatar"]["sha256"], hashlib.sha256(char_raw).hexdigest())
            self.assertTrue(char_by_id["saber-poet"]["optional_local_asset"])
            self.assertNotIn("sha256", char_by_id["saber-poet"])
            for b in updated["avatar_pipeline"]["backends"]:
                self.assertTrue(b["optional_local_asset"])

            chk = sync_brand_assets.verify_brand_assets(root)
            self.assertTrue(chk["ok"], chk["issues"])

            # Remove src_zip before running publication_check (zip files are ignored/sensitive)
            src_zip.unlink()
            _, pub_issues = publication_check.check(root)
            self.assertEqual(pub_issues, set(), pub_issues)

    def test_portable_bundle_includes_avalon_ico_and_verifies_required_brand_sha256(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avalon-bundle-ico-") as tmp:
            out_zip = Path(tmp) / "Avalon-Windows-Portable-v3.5.1.zip"
            meta = windows_avalon_bundle.build_portable_bundle(out_zip, root=REPO_ROOT, default_form="traveler")
            self.assertTrue(meta["ok"])
            self.assertEqual(meta["version"], "3.5.1")

            verified = windows_avalon_bundle.verify_bundle_zip(out_zip)
            self.assertTrue(verified["ok"], verified["issues"])
            self.assertGreaterEqual(verified["verified_brand_assets"], 2)

            with zipfile.ZipFile(out_zip, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("avalon.ico", names)
                self.assertIn("assets/brand/avalon/ASSETS_LICENSE.md", names)
                self.assertIn("assets/brand/avalon/fonts/InterVariable.woff2", names)
                self.assertIn("assets/brand/avalon/fonts/JetBrainsMono-Variable.woff2", names)
                ico_bytes = zf.read("avalon.ico")
                self.assertEqual(ico_bytes[:4], b"\x00\x00\x01\x00")
                ps1 = zf.read("Install-Avalon.ps1").decode("utf-8-sig")
                self.assertIn("$Sc.IconLocation = \"$AvalonIcon,0\"", ps1)

            # Tampering a required font inside the zip must fail verify_bundle_zip()
            tampered_zip = Path(tmp) / "tampered.zip"
            with zipfile.ZipFile(out_zip, "r") as src, zipfile.ZipFile(tampered_zip, "w") as dst:
                for info in src.infolist():
                    data = src.read(info.filename)
                    if info.filename == "assets/brand/avalon/fonts/InterVariable.woff2":
                        data = data[:-1] + bytes([data[-1] ^ 0xFF])
                    dst.writestr(info, data)
            bad_hash = windows_avalon_bundle.verify_bundle_zip(tampered_zip)
            self.assertFalse(bad_hash["ok"])
            self.assertTrue(any("SHA-256" in i for i in bad_hash["issues"]), bad_hash["issues"])

            # Removing a required font from the zip must fail verify_bundle_zip()
            missing_zip = Path(tmp) / "missing.zip"
            with zipfile.ZipFile(out_zip, "r") as src, zipfile.ZipFile(missing_zip, "w") as dst:
                for info in src.infolist():
                    if info.filename == "assets/brand/avalon/fonts/JetBrainsMono-Variable.woff2":
                        continue
                    dst.writestr(info, src.read(info.filename))
            bad_missing = windows_avalon_bundle.verify_bundle_zip(missing_zip)
            self.assertFalse(bad_missing["ok"])
            self.assertTrue(any("JetBrainsMono-Variable.woff2" in i for i in bad_missing["issues"]), bad_missing["issues"])


if __name__ == "__main__":
    unittest.main()
