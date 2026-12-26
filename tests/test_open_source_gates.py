"""Comprehensive unit tests for Avalon public-repo security gates, license boundaries, Pure FOSS, and CI supply-chain configs.

Note: AI Ops scripts (sanitize_input, policy_gate, ledger_client, triage_batch, rfc_draft, sandbox_harness)
and external AI workflows have been decoupled into a separate operations repository.
"""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile
import unittest

from probes import publication_check
from scripts import build_foss_bundle, verify_clean_genesis
from scripts.ci import check_license_boundary


REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_webp(chunks: list[tuple[bytes, bytes]], *, trailing: bytes = b"") -> bytes:
    body_parts = [b"WEBP"]
    for fourcc, payload in chunks:
        chunk = fourcc + struct.pack("<I", len(payload)) + payload
        if len(payload) & 1:
            chunk += b"\x00"
        body_parts.append(chunk)
    body = b"".join(body_parts)
    return b"RIFF" + struct.pack("<I", len(body)) + body + trailing


def _make_woff2(total_len: int = 128, *, declared_len: int | None = None) -> bytes:
    actual_len = max(48, total_len)
    hdr_len = actual_len if declared_len is None else declared_len
    header = struct.pack(">4sII", b"wOF2", 0x00010000, hdr_len) + (b"\x00" * 36)
    return header + (b"\x11" * (actual_len - 48))


def _init_git(root: Path, *, author_name: str = "RelayDesk Release", author_email: str = "release@users.noreply.github.com") -> None:
    def _git(*args: str) -> None:
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

    _git("init", "--quiet")
    _git("config", "user.name", author_name)
    _git("config", "user.email", author_email)


class PublicationCheckUpgradeTests(unittest.TestCase):
    def test_2026_credentials_and_user_paths_with_spaces(self) -> None:
        # Construct test payloads dynamically so this test file itself stays 100% DLP-clean
        cred_samples = [
            "ghp_" + "A" * 36,
            "github_pat_" + "B" * 40,
            "AKIA" + "1234567890ABCDEF",
            "AIza" + "SyC1234567890abcdefghijklmnopqrstuv",
            "tskey-" + "auth-" + "k1234567890abcdef",
            "sk_live_" + "1234567890abcdefghij",
            "pdl_live_" + "1234567890abcdefghij",
            "creem_live_" + "1234567890abcdef",
            "sk-or-v1-" + "a" * 32,
            "gsk_" + "b" * 32,
            "pplx-" + "c" * 32,
            ("eyJ" + "hbGciOiJIUzI1NiJ9.") + ("eyJ" + "zdWIiOiJ0ZXN0In0.") + "signaturePayload12345",
        ]
        for token in cred_samples:
            reasons = publication_check.check_text(token.encode("utf-8"), set())
            self.assertIn("服务凭据格式", reasons, f"Failed to detect credential pattern: {token[:10]}...")

        # Forward & backslash Windows user paths with spaces (anti-prefix-bypass!)
        for bad_path in (
            '"C:\\' + 'Users\\' + 'alice realname\\docs\\secret.txt"',
            "C:/" + "Users/" + "alice realname/project/a.py",
            "C:\\" + "Users\\" + "realuser_dev\\notes.md",
        ):
            reasons = publication_check.check_text(bad_path.encode("utf-8"), set())
            self.assertIn("本机用户目录路径", reasons, f"Must block real user path: {bad_path}")

        # Synthetic user path still allowed
        self.assertEqual(
            publication_check.check_text(("C:\\" + "Users\\" + "alice\\demo.txt").encode("utf-8"), set()),
            set(),
        )

    def test_ipv6_ula_link_local_internal_hosts_non_users_drives_and_dot0_removal(self) -> None:
        # IPv6 ULA & Link-Local blocked; RFC 3849 2001:db8::/32 allowed
        ts_v6 = "fd" + "7a:115c:a1e0::1234:5678"
        ula_v6 = "fd" + "99:abcd:1234::5"
        ll_v6 = "fe" + "80::20c:29ff:fe12:3456"
        self.assertIn("私网或 Tailscale IPv6 地址", publication_check.check_text(ts_v6.encode(), set(), allow_test_ips=True))
        self.assertIn("私网或 Tailscale IPv6 地址", publication_check.check_text(ula_v6.encode(), set(), allow_test_ips=False))
        self.assertIn("私网或 Tailscale IPv6 地址", publication_check.check_text(ll_v6.encode(), set(), allow_test_ips=False))
        self.assertEqual(publication_check.check_text(b"2001:db8::42", set(), allow_test_ips=False), set())
        self.assertEqual(publication_check.check_text(b"fc00::/7 and fe80::/10", set(), allow_test_ips=False), set())

        # Internal hostnames, non-whitelisted tailnet, DESKTOP-*, non-Users drive path
        self.assertIn("内网或本地主机域名", publication_check.check_text(("host=my-nas." + "local").encode(), set()))
        self.assertIn("内网或本地主机域名", publication_check.check_text(("db=prod-db." + "internal").encode(), set()))
        self.assertIn("内网或本地主机域名", publication_check.check_text(("gw=router." + "lan").encode(), set()))
        self.assertIn("私有 Tailnet 域名", publication_check.check_text(("node.tail" + "1a2b3c.ts.net").encode(), set()))
        self.assertIn("本机 Windows 主机名标识", publication_check.check_text(("DESKTOP-" + "9Z8Y7X6").encode(), set()))
        self.assertIn("非 Users 本机盘符路径", publication_check.check_text(("E:\\" + "MyPrivateRepo\\secret-app").encode(), set()))

        # Bare .0 private IPv4 exemption removed, CIDR base still allowed
        self.assertIn("私网或 Tailscale IP 地址", publication_check.check_text(("192.168." + "42.0").encode(), set()))
        self.assertEqual(publication_check.check_text(b"192.168.0.0/16", set()), set())

        # docs/handoffs/ and new SENSITIVE_FILES blocked in path_issue
        self.assertIsNotNone(publication_check.path_issue(Path("docs/handoffs/internal-brief.md")))
        for fname in ("gateway-prefs.json", "gateway-revocations.json", "keys.json"):
            self.assertIsNotNone(publication_check.path_issue(Path(fname)))

    def test_strict_webp_chunk_whitelist_and_woff2_length(self) -> None:
        rel_webp = "assets/brand/avalon/mascot/sample.webp"
        good_webp = _make_webp([(b"VP8L", b"\x2f\x00\x00\x00\x00\x00\x00\x00")])
        wl_good = {rel_webp: {"path": rel_webp, "sha256": hashlib.sha256(good_webp).hexdigest(), "bytes": len(good_webp), "license": "MIT"}}
        self.assertEqual(publication_check.check_whitelisted_brand_asset(Path(rel_webp), good_webp, wl_good), set())

        # EXIF, XMP, ICCP, unknown chunk, and trailing bytes are ALL rejected
        for bad_webp in (
            _make_webp([(b"VP8 ", b"\x00\x00\x00\x00"), (b"EXIF", b"\xff\xfe\x41\x00")]),
            _make_webp([(b"VP8 ", b"\x00\x00\x00\x00"), (b"XMP ", b"<xmp/>")]),
            _make_webp([(b"VP8 ", b"\x00\x00\x00\x00"), (b"ICCP", b"iccdata!")]),
            _make_webp([(b"VP8 ", b"\x00\x00\x00\x00"), (b"JUNK", b"hidden!!")]),
            _make_webp([(b"VP8L", b"\x2f\x00\x00\x00\x00\x00\x00\x00")], trailing=b"stego"),
        ):
            wl = {rel_webp: {"path": rel_webp, "sha256": hashlib.sha256(bad_webp).hexdigest(), "bytes": len(bad_webp), "license": "MIT"}}
            issues = publication_check.check_whitelisted_brand_asset(Path(rel_webp), bad_webp, wl)
            self.assertTrue(issues, "Strict WebP validator must reject non-whitelisted chunk or trailing bytes")

        # WOFF2 exact header length check
        rel_font = "assets/brand/avalon/fonts/Test.woff2"
        good_woff2 = _make_woff2(128)
        wl_font = {rel_font: {"path": rel_font, "sha256": hashlib.sha256(good_woff2).hexdigest(), "bytes": len(good_woff2), "license": "SIL OFL 1.1"}}
        self.assertEqual(publication_check.check_whitelisted_brand_asset(Path(rel_font), good_woff2, wl_font), set())

        bad_woff2 = _make_woff2(128, declared_len=96)
        wl_bad_font = {rel_font: {"path": rel_font, "sha256": hashlib.sha256(bad_woff2).hexdigest(), "bytes": len(bad_woff2), "license": "SIL OFL 1.1"}}
        issues_woff2 = publication_check.check_whitelisted_brand_asset(Path(rel_font), bad_woff2, wl_bad_font)
        self.assertTrue(any("WOFF2" in i for i in issues_woff2), issues_woff2)

    def test_blind_deny_hashes_deobfuscation_and_unicode_stego(self) -> None:
        salt = bytes.fromhex("0011223344556677")
        secret_alias = "privhandle99"
        secret_cjk = "内部暗语"
        h1 = hashlib.sha256(salt + secret_alias.encode("utf-8")).hexdigest()
        h2 = hashlib.sha256(salt + secret_cjk.encode("utf-8")).hexdigest()
        deny = publication_check.parse_deny_hashes(f"0011223344556677;{h1},{h2}")

        self.assertIn("与盲化私有黑名单匹配", publication_check.check_text(f"author: {secret_alias}".encode(), set(), deny_hashes=deny))
        self.assertIn("与盲化私有黑名单匹配", publication_check.check_text(f"包含{secret_cjk}记录".encode(), set(), deny_hashes=deny))
        self.assertEqual(publication_check.check_text(b"completely clean text", set(), deny_hashes=deny), set())

        # De-obfuscation: Base64, Hex, double-URL, \uXXXX
        raw_secret = "ghp_" + "Z" * 36
        b64_payload = base64.b64encode(raw_secret.encode()).decode()
        hex_payload = raw_secret.encode().hex()
        url_payload = raw_secret.replace("g", "%2567").replace("_", "%255f")
        uesc_payload = "\\u0067\\u0068\\u0070\\u005f" + "Z" * 36
        for obfuscated in (b64_payload, hex_payload, url_payload, uesc_payload):
            reasons = publication_check.check_text(f"blob={obfuscated}".encode(), set())
            self.assertIn("混淆编码中的敏感凭据或标记", reasons, f"Failed de-obfuscation for {obfuscated[:16]}")

        # Unicode Bidi & Tag stego
        self.assertIn("包含 Unicode Bidi 或 Tag 隐写控制字符", publication_check.check_text("safe\u202etext".encode("utf-8"), set()))
        self.assertIn("包含 Unicode Bidi 或 Tag 隐写控制字符", publication_check.check_text("safe\U000e0041text".encode("utf-8"), set()))

    def test_cli_scan_stdin_trusted_manifest_foss_mode_and_commit_range(self) -> None:
        probe = REPO_ROOT / "probes" / "publication_check.py"

        # 1. --scan-stdin in isolated python -I mode
        clean_proc = subprocess.run(
            [sys.executable, "-I", str(probe), "--scan-stdin"],
            input=b"Hello RelayDesk public release!\n",
            capture_output=True,
        )
        self.assertEqual(clean_proc.returncode, 0, clean_proc.stdout.decode("utf-8", "replace"))

        dirty_proc = subprocess.run(
            [sys.executable, "-I", str(probe), "--scan-stdin"],
            input=("leaked " + "ghp_" + "Q" * 36).encode("utf-8"),
            capture_output=True,
        )
        self.assertEqual(dirty_proc.returncode, 1)

        # 2. --repo-root, --trusted-manifest, --foss-mode, --commit-range
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            _init_git(root)
            webp = _make_webp([(b"VP8L", b"\x2f\x00\x00\x00\x00\x00\x00\x00")])
            rel_webp = "assets/brand/avalon/mascot/demo.webp"
            manifest = {
                "mascot_assets": [{
                    "id": "demo",
                    "path": rel_webp,
                    "license": "Avalon Brand IP License",
                    "sha256": hashlib.sha256(webp).hexdigest(),
                    "bytes": len(webp),
                    "optional_local_asset": True,
                }]
            }
            manifest_file = root / "assets/brand/avalon/asset-manifest.json"
            manifest_file.parent.mkdir(parents=True, exist_ok=True)
            manifest_file.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
            trusted_copy = Path(tmp) / "trusted-manifest.json"
            trusted_copy.write_bytes(manifest_file.read_bytes())

            (root / rel_webp).parent.mkdir(parents=True, exist_ok=True)
            (root / rel_webp).write_bytes(webp)
            subprocess.run(["git", "-C", str(root), "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(root), "commit", "-m", "initial"], check=True, capture_output=True)

            # Matching trusted manifest passes standard mode
            ok_proc = subprocess.run(
                [sys.executable, "-I", str(probe), "--repo-root", str(root), "--trusted-manifest", str(trusted_copy)],
                capture_output=True,
            )
            self.assertEqual(ok_proc.returncode, 0, ok_proc.stdout.decode("utf-8", "replace"))

            # --foss-mode rejects proprietary WebP asset
            foss_proc = subprocess.run(
                [sys.executable, "-I", str(probe), "--repo-root", str(root), "--foss-mode"],
                capture_output=True,
            )
            self.assertEqual(foss_proc.returncode, 1)

            # Mutating asset-manifest.json is blocked by --trusted-manifest
            manifest_file.write_text(json.dumps({"mascot_assets": []}, indent=2) + "\n", encoding="utf-8")
            tamper_proc = subprocess.run(
                [sys.executable, "-I", str(probe), "--repo-root", str(root), "--trusted-manifest", str(trusted_copy)],
                capture_output=True,
            )
            self.assertEqual(tamper_proc.returncode, 1)
            self.assertIn("brand-manifest-mutation-requires-owner", tamper_proc.stdout.decode("utf-8", "replace"))

            # --commit-range catches secret added in second commit
            manifest_file.write_bytes(trusted_copy.read_bytes())
            (root / "leak.txt").write_text("token=" + "AKIA" + "9999888877776666\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "leak.txt"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(root), "commit", "-m", "add leak"], check=True, capture_output=True)
            range_proc = subprocess.run(
                [sys.executable, "-I", str(probe), "--repo-root", str(root), "--commit-range", "HEAD~1..HEAD"],
                capture_output=True,
            )
            self.assertEqual(range_proc.returncode, 1)


class LicenseBoundaryFossAndGenesisTests(unittest.TestCase):
    def test_check_license_boundary_ast_passes_clean_and_blocks_agpl_import(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for pkg in ("avalon-protocol", "avalon-plugin-sdk"):
                pdir = root / "packages" / pkg
                src = pdir / pkg.replace("-", "_")
                src.mkdir(parents=True)
                (pdir / "pyproject.toml").write_text(f'[project]\nname = "{pkg}"\nlicense = {{text = "Apache-2.0"}}\n', encoding="utf-8")
                (pdir / "LICENSE").write_text("Apache License\nVersion 2.0, January 2004\n", encoding="utf-8")
                (src / "__init__.py").write_text("import json\n", encoding="utf-8")

            ok_res = check_license_boundary.check_license_boundaries(root)
            self.assertTrue(ok_res["ok"], ok_res["violations"])

            # Inject forbidden AGPL import & dynamic import
            (root / "packages/avalon-protocol/avalon_protocol/bad.py").write_text(
                "import importlib\nfrom desk import store\nimportlib.import_module('desk.model_gateway')\n",
                encoding="utf-8",
            )
            bad_res = check_license_boundary.check_license_boundaries(root)
            self.assertFalse(bad_res["ok"])
            self.assertGreaterEqual(len(bad_res["violations"]), 2)

    def test_build_foss_bundle_excludes_proprietary_webps_and_verifies_zero_leak(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            (root / "LICENSE").write_text("GNU AGPL-3.0\n", encoding="utf-8")
            (root / "desk").mkdir()
            (root / "desk/__init__.py").write_text("", encoding="utf-8")
            (root / "web").mkdir()
            (root / "web/mark.svg").write_text("<svg></svg>", encoding="utf-8")
            (root / "assets/brand/avalon/identity/logo").mkdir(parents=True)
            (root / "assets/brand/avalon/identity/logo/avalon-star.svg").write_text("<svg></svg>", encoding="utf-8")
            (root / "assets/brand/avalon/fonts").mkdir(parents=True)
            (root / "assets/brand/avalon/fonts/Inter.woff2").write_bytes(_make_woff2(64))
            (root / "assets/brand/avalon/mascot").mkdir(parents=True)
            (root / "assets/brand/avalon/mascot/prop.webp").write_bytes(_make_webp([(b"VP8L", b"\x2f\x00\x00\x00\x00\x00\x00\x00")]))
            manifest = {
                "typography_assets": [{"path": "assets/brand/avalon/fonts/Inter.woff2", "license": "SIL Open Font License 1.1"}],
                "mascot_assets": [{"path": "assets/brand/avalon/mascot/prop.webp", "optional_local_asset": True}],
            }
            (root / "assets/brand/avalon/asset-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

            out_zip = Path(tmp) / "foss.zip"
            res = build_foss_bundle.build_foss_bundle(root, out_zip)
            self.assertTrue(res["ok"], res)
            self.assertTrue(build_foss_bundle.verify_foss_bundle(out_zip)["ok"])

            # Non-optional proprietary asset fails readiness
            manifest["mascot_assets"][0]["optional_local_asset"] = False
            (root / "assets/brand/avalon/asset-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            self.assertFalse(build_foss_bundle.check_foss_readiness(root)["ok"])

    def test_verify_clean_genesis_passes_clean_orphan_and_rejects_legacy_history(self) -> None:
        self.assertEqual(verify_clean_genesis.DEFAULT_FORBIDDEN_HISTORY_MARKERS, ())
        probe = REPO_ROOT / "probes" / "publication_check.py"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "clean-genesis"
            root.mkdir()
            _init_git(root, author_name="Synthetic Operator", author_email="private-handle@corp.example.test")
            (root / "README.md").write_text("# RelayDesk\nClean release.\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(root), "commit", "-m", "chore: initial clean genesis"], check=True, capture_output=True)

            ok_res = verify_clean_genesis.verify_clean_genesis(root, probe_script=probe)
            self.assertTrue(ok_res["ok"], ok_res)

            # Explicit forbidden marker & salted blind deny hash MUST catch history identity
            explicit_bad = verify_clean_genesis.verify_clean_genesis(
                root,
                forbidden_markers=["private-handle"],
                probe_script=probe,
            )
            self.assertFalse(explicit_bad["ok"])
            self.assertFalse(explicit_bad["checks"]["3_clean_git_identity"]["ok"])

            salt = bytes.fromhex("aabbccdd00112233")
            blind_h = hashlib.sha256(salt + b"private-handle").hexdigest()
            blind_bad = verify_clean_genesis.verify_clean_genesis(
                root,
                deny_hashes_spec=f"aabbccdd00112233;{blind_h}",
                probe_script=probe,
            )
            self.assertFalse(blind_bad["ok"])
            self.assertTrue(blind_bad["checks"]["3_clean_git_identity"]["blind_hash_hit"])

            # Adding a second commit or legacy tag must fail
            (root / "second.txt").write_text("two\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "second.txt"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(root), "commit", "-m", "second"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(root), "tag", "v3.5.0-rc1"], check=True, capture_output=True)
            bad_res = verify_clean_genesis.verify_clean_genesis(root, probe_script=probe)
            self.assertFalse(bad_res["ok"])
            self.assertFalse(bad_res["checks"]["1_single_orphan_commit"]["ok"])
            self.assertFalse(bad_res["checks"]["2_clean_tags"]["ok"])


class WorkflowSupplyChainAndContainerTests(unittest.TestCase):
    def test_all_workflows_have_40_char_shas_minimal_perms_no_run_injection_and_zero_checkout_gates(self) -> None:
        wf_dir = REPO_ROOT / ".github" / "workflows"
        wf_files = sorted(wf_dir.glob("*.yml"))
        expected = {
            "ci.yml",
            "cla-gate.yml",
            "codeql.yml",
            "scorecard.yml",
            "windows-precheck.yml",
            "windows-release.yml",
            "macos-release.yml",
        }
        self.assertEqual({p.name for p in wf_files}, expected)
        self.assertFalse((REPO_ROOT / "scripts" / "ai_ops").exists(), "AI Ops scripts belong in a separate operations repository")

        uses_re = re.compile(r"^\s*(?:-\s+)?uses:\s*([^\s#]+)", re.M)
        sha_pin_re = re.compile(r"^[^@]+@[0-9a-f]{40}$")
        untrusted_expr_re = re.compile(
            r"\$\{\{\s*(?:github\.event\.|inputs\.|github\.head_ref\b|needs\.[^}]+\.outputs\.)",
        )

        for wf in wf_files:
            text = wf.read_text(encoding="utf-8")
            self.assertNotIn("\t", text, f"Tabs forbidden in YAML: {wf.name}")
            self.assertRegex(text, r"(?m)^permissions:\s*\n\s+contents:\s*read\b", f"Top-level read-only permissions missing: {wf.name}")

            # 1. Every `uses:` MUST be pinned to a 40-char commit SHA
            uses_matches = uses_re.findall(text)
            self.assertTrue(uses_matches, f"No uses: found in {wf.name}")
            for ref in uses_matches:
                self.assertRegex(ref, sha_pin_re, f"Unpinned Action in {wf.name}: {ref}")

            # 2. Every actions/checkout step must set `persist-credentials: false`
            lines = text.splitlines()
            for idx, line in enumerate(lines):
                if "uses: actions/checkout@" in line:
                    window = "\n".join(lines[idx : idx + 10])
                    self.assertIn("persist-credentials: false", window, f"Missing persist-credentials: false in {wf.name}:{idx+1}")

            # 3. ZERO untrusted ${{ ... }} interpolation inside any `run:` block
            i = 0
            while i < len(lines):
                m_run = re.match(r"^(\s*)(?:-\s+)?run:\s*(.*)$", lines[i])
                if m_run:
                    base_indent = len(m_run.group(1))
                    inline_rest = m_run.group(2).strip()
                    if inline_rest and inline_rest not in {"|", "|-", ">", ">-"}:
                        self.assertIsNone(
                            untrusted_expr_re.search(inline_rest),
                            f"Untrusted interpolation in run: in {wf.name}:{i+1}: {inline_rest}",
                        )
                    else:
                        j = i + 1
                        while j < len(lines):
                            if lines[j].strip() == "":
                                j += 1
                                continue
                            cur_indent = len(lines[j]) - len(lines[j].lstrip(" "))
                            if cur_indent <= base_indent:
                                break
                            self.assertIsNone(
                                untrusted_expr_re.search(lines[j]),
                                f"Untrusted interpolation in run: block in {wf.name}:{j+1}: {lines[j]}",
                            )
                            j += 1
                        i = j - 1
                i += 1

        # 4. A disabled job still triggers event policy before its condition is evaluated.
        workflows = [wf.read_text(encoding="utf-8") for wf in wf_dir.glob("*.y*ml")]
        for text in workflows:
            self.assertNotIn("pull_request_target", text)
            self.assertNotIn("AVALON_INTAKE_ACTIVE", text)
        self.assertEqual(sum(text.count("name: Avalon contribution scope") for text in workflows), 1)

        # 5. Windows release Firewall Default-Deny & zero v3.3 hardcoding
        win_rel = (wf_dir / "windows-release.yml").read_text(encoding="utf-8")
        self.assertIn("DefaultOutboundAction Block", win_rel)
        self.assertIn("Runner.Worker", win_rel)
        self.assertIn("cargo-tauri.exe", win_rel)
        self.assertNotIn("npx ", win_rel)
        self.assertNotIn("v3.3", win_rel)

        # Draft agreements cannot be accepted through comments, fallback credentials or PR code.
        cla_gate = (wf_dir / "cla-gate.yml").read_text(encoding="utf-8")
        self.assertIn("core.setFailed(", cla_gate)
        self.assertIn("docs/CCLA.md", cla_gate)
        for unsafe in ("issue_comment:", "pull_request_target:", "secrets.", "checks: write",
                       "issues: write", "I hereby sign", "createOrUpdateFileContents", "actions/checkout"):
            self.assertNotIn(unsafe, cla_gate)
        for name in ("windows-release.yml", "macos-release.yml"):
            release = (wf_dir / name).read_text(encoding="utf-8")
            self.assertIn("vars.AVALON_RELEASE_ACTIVE == 'true'", release)
            self.assertIn("draft: true", release)
            self.assertIn("environment: release-", release)

    def test_dockerfile_compose_and_codeowners_hardening(self) -> None:
        df = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertRegex(df, r"FROM\s+python:3\.12-slim@sha256:[0-9a-f]{64}")
        self.assertIn("PYTHONDONTWRITEBYTECODE=1", df)
        self.assertRegex(df, r"(?m)^USER\s+(?:10001|avalon)")

        dc = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn("avalon-rendezvous-relay:3.5", dc)
        self.assertIn("read_only: true", dc)
        self.assertIn("no-new-privileges:true", dc)
        self.assertIn("- ALL", dc)
        self.assertIn("tmpfs:", dc)
        self.assertIn("mem_limit:", dc)
        self.assertIn("pids_limit:", dc)

        # CODEOWNERS real-path sanity check (verify directories and existing core files)
        co = (REPO_ROOT / ".github" / "CODEOWNERS").read_text(encoding="utf-8")
        for core_path in ("/.github/", "/probes/", "/scripts/", "/desk/server*.py", "/saber_agent/", "/desktop/"):
            self.assertIn(core_path, co)


if __name__ == "__main__":
    unittest.main()
