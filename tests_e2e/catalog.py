"""Declarative 4-tier E2E traceability catalog mapping R1-R5 and F1-F16 to unittest targets."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class TestSpec:
    test_id: str
    tier: int
    requirement: str
    features: tuple[str, ...]
    target: str
    title: str


CATALOG: tuple[TestSpec, ...] = (
    # Tier 0: Harness Self-Test (Active on baseline)
    TestSpec("T0-HARNESS-01", 0, "R5", ("F15",), "tests_e2e.test_harness_selftest.TestHarnessSelftest.test_t0_harness_01_tmpdir_isolation_and_state_init", "TMPDIR=/dev/shm isolation and admin state initialization"),
    TestSpec("T0-HARNESS-02", 0, "R5", ("F15",), "tests_e2e.test_harness_selftest.TestHarnessSelftest.test_t0_harness_02_relay_auth_login_logout_and_sse_hello", "Ephemeral Relay login/logout, CSP headers, and SSE hello"),
    TestSpec("T0-HARNESS-03", 0, "R5", ("F15",), "tests_e2e.test_harness_selftest.TestHarnessSelftest.test_t0_harness_03_temp_git_repo_and_synthetic_codex_stub", "Temp git repo builder and synthetic codex stub execution"),
    TestSpec("T0-HARNESS-04", 0, "R1", ("F15",), "tests_e2e.test_harness_selftest.TestHarnessSelftest.test_t0_harness_04_cdp_baseline_desktop_and_mobile", "Headless Chrome CDP baseline probe on 1440x900 and 390x844"),
    TestSpec("T0-HARNESS-05", 0, "R5", ("F15",), "tests_e2e.test_harness_selftest.TestHarnessSelftest.test_t0_harness_05_catalog_completeness_and_no_skips", "Catalog completeness (>=5 per R1-R5 Tier1/2, Tier3 matrix, >=5 Tier4)"),
    TestSpec("T0-HARNESS-06", 0, "R5", ("F15",), "tests_e2e.test_harness_selftest.TestHarnessSelftest.test_t0_harness_06_protected_paths_untouched", "Publication check and protected repository paths guard"),

    # Tier 1: R1 Visual Comfort, CSS Consolidation & Typography (5)
    TestSpec("T1-R1-02", 1, "R1", ("F11",), "tests_e2e.test_tier1_r1_visual.TestTier1R1Visual.test_t1_r1_02_consolidated_css_tokens_and_surface_ladder", "Consolidated CSS token layer, 4-step surface ladder, 14px/1.6 CJK reading & 68ch measure"),
    TestSpec("T1-R1-03", 1, "R1", ("F11", "F12"), "tests_e2e.test_tier1_r1_visual.TestTier1R1Visual.test_t1_r1_03_static_csp_and_zero_slop_dom_hygiene", "Static scan of web/ confirms zero .style., style=, innerHTML, CDN, banned fonts, or chrome emojis"),
    TestSpec("T1-R1-04", 1, "R1", ("F11", "F12"), "tests_e2e.test_tier1_r1_visual.TestTier1R1Visual.test_t1_r1_04_http_csp_and_security_headers", "HTTP CSP default-src 'self' and nosniff headers across SPA and static assets"),
    TestSpec("T1-R1-05", 1, "R1", ("F11",), "tests_e2e.test_tier1_r1_visual.TestTier1R1Visual.test_t1_r1_05_dark_and_light_wcag_aa_contrast", "Computed WCAG AA >= 4.5:1 contrast in dark and light color schemes including --faint"),
    TestSpec("T1-R1-06", 1, "R1", ("F11", "F14"), "tests_e2e.test_tier1_r1_visual.TestTier1R1Visual.test_t1_r1_06_system_ui_completeness_preserved", "All 8 workspace views, 14 dialogs, popover, sanctuary stage, and island reachable"),

    # Tier 1: R2 Custom Avalon Members, Raised Ceilings & Windows Bundle (6)
    TestSpec("T1-R2-01", 1, "R2", ("F4", "F5"), "tests_e2e.test_tier1_r2_members.TestTier1R2Members.test_t1_r2_01_create_and_persist_custom_member", "Create and persist custom Avalon member with Unicode/CJK name & token auth"),
    TestSpec("T1-R2-02", 1, "R2", ("F4", "F5"), "tests_e2e.test_tier1_r2_members.TestTier1R2Members.test_t1_r2_02_edit_mutable_member_fields", "Edit mutable fields of custom member via PATCH /api/members/<id>"),
    TestSpec("T1-R2-03", 1, "R2", ("F4", "F5"), "tests_e2e.test_tier1_r2_members.TestTier1R2Members.test_t1_r2_03_archive_and_restore_preserving_history", "Archive and restore custom member while preserving historical thread messages"),
    TestSpec("T1-R2-04", 1, "R2", ("F6",), "tests_e2e.test_tier1_r2_members.TestTier1R2Members.test_t1_r2_04_break_five_form_and_five_node_ceilings", "Register >10 federated nodes with custom form_id slugs breaking 5-node ceiling"),
    TestSpec("T1-R2-05", 1, "R2", ("F7",), "tests_e2e.test_tier1_r2_members.TestTier1R2Members.test_t1_r2_05_windows_bundle_custom_personas_and_slug_ps1", "Windows portable bundle includes avalon-personas.json and slug-validated PS1 scripts"),
    TestSpec("T1-R2-06", 1, "R2", ("F6", "F7"), "tests_e2e.test_tier1_r2_members.TestTier1R2Members.test_t1_r2_06_saber_agent_custom_form_and_persona_profile", "saber_agent loads custom form_id slug and persona profile with preset fallback"),

    # Tier 1: R4 High-Star MIT OSS Offline Vendoring & License Manifest (5)
    TestSpec("T1-R4-01", 1, "R4", ("F1", "F12"), "tests_e2e.test_tier1_r4_oss.TestTier1R4OSS.test_t1_r4_01_vendored_assets_exist_and_served_locally", "Vendored offline MIT OSS assets exist in web/vendor/ and serve 200 with strict CSP"),
    TestSpec("T1-R4-02", 1, "R4", ("F1",), "tests_e2e.test_tier1_r4_oss.TestTier1R4OSS.test_t1_r4_02_oss_licenses_manifest_mit_completeness", "docs/oss-licenses-manifest.md documents repo URLs, versions, MIT license, and roles"),
    TestSpec("T1-R4-03", 1, "R4", ("F1", "F12"), "tests_e2e.test_tier1_r4_oss.TestTier1R4OSS.test_t1_r4_03_marked_lexer_pure_dom_gfm_rendering", "marked.lexer() renders GFM tables, checklists, del, and code via pure DOM"),
    TestSpec("T1-R4-04", 1, "R4", ("F1", "F12"), "tests_e2e.test_tier1_r4_oss.TestTier1R4OSS.test_t1_r4_04_prism_tokenize_offline_syntax_highlighting", "Prism.tokenize() highlights fenced code blocks without inline styles"),
    TestSpec("T1-R4-06", 1, "R4", ("F1", "F3"), "tests_e2e.test_tier1_r4_oss.TestTier1R4OSS.test_t1_r4_06_tauri_recursive_glob_and_csp", "tauri.conf.json globs web/vendor/** recursively with strict CSP"),

    # Tier 1: R5 Repository Safety & Engineering Invariants (5)
    TestSpec("T1-R5-01", 1, "R5", ("F4", "F8"), "tests_e2e.test_tier1_r5_safety.TestTier1R5Safety.test_t1_r5_01_ntfs3_delete_journal_across_new_tables", "ntfs3 PRAGMA journal_mode=DELETE enforced for avalon_members"),
    TestSpec("T1-R5-02", 1, "R5", ("F15", "F16"), "tests_e2e.test_tier1_r5_safety.TestTier1R5Safety.test_t1_r5_02_publication_check_clean_on_full_repo", "probes.publication_check exits 0 across entire repository"),
    TestSpec("T1-R5-03", 1, "R5", ("F15",), "tests_e2e.test_tier1_r5_safety.TestTier1R5Safety.test_t1_r5_03_tmpdir_dev_shm_ephemeral_isolation", "Ephemeral operations stay under TMPDIR=/dev/shm with zero live state mutation"),
    TestSpec("T1-R5-04", 1, "R5", ("F4", "F8"), "tests_e2e.test_tier1_r5_safety.TestTier1R5Safety.test_t1_r5_04_clean_payloads_accepted_on_new_write_surfaces", "Clean non-secret payloads accepted cleanly on R2 write endpoints"),
    TestSpec("T1-R5-05", 1, "R5", ("F16",), "tests_e2e.test_tier1_r5_safety.TestTier1R5Safety.test_t1_r5_05_protected_branches_docs_and_configs_untouched", "Protected master, docs/备注-*, project-overview-cto.md, and .relay/ untouched"),

    # Tier 2: R1 Boundaries & Negatives (5)
    TestSpec("T2-R1-01", 2, "R1", ("F11",), "tests_e2e.test_tier2_boundaries.TestTier2Boundaries.test_t2_r1_01_faint_and_muted_contrast_boundary", "All 5 ink tiers including --faint pass >=4.5:1 on --bg, --card, --card-2 in dark & light"),
    TestSpec("T2-R1-02", 2, "R1", ("F11",), "tests_e2e.test_tier2_boundaries.TestTier2Boundaries.test_t2_r1_02_font_size_floor_and_cjk_measure", "Zero <12px font-size sprawl and reading measure enforced"),
    TestSpec("T2-R1-03", 2, "R1", ("F12",), "tests_e2e.test_tier2_boundaries.TestTier2Boundaries.test_t2_r1_03_malformed_markdown_and_xss_neutralization", "XSS payloads and malformed markdown neutralized with 0 alerts or javascript: links"),
    TestSpec("T2-R1-04", 2, "R1", ("F11",), "tests_e2e.test_tier2_boundaries.TestTier2Boundaries.test_t2_r1_04_appearance_curtain_and_scheme_persistence", "Appearance scheme and curtain policy persist cleanly across page reload"),
    TestSpec("T2-R1-06", 2, "R1", ("F11",), "tests_e2e.test_tier2_boundaries.TestTier2Boundaries.test_t2_r1_06_narrow_and_min_desktop_zero_overflow", "Zero horizontal overflow at 390x844 mobile and 960x640 min-desktop viewports"),

    # Tier 2: R2 Boundaries & Negatives (6)
    TestSpec("T2-R2-01", 2, "R2", ("F4", "F5"), "tests_e2e.test_tier2_boundaries.TestTier2Boundaries.test_t2_r2_01_invalid_member_and_form_slugs_rejected", "Invalid member id and form_id slugs rejected with HTTP 400"),
    TestSpec("T2-R2-02", 2, "R2", ("F5",), "tests_e2e.test_tier2_boundaries.TestTier2Boundaries.test_t2_r2_02_duplicate_member_and_non_owner_rejected", "Duplicate member returns 409; non-owner creation returns 403"),
    TestSpec("T2-R2-03", 2, "R2", ("F4", "F5"), "tests_e2e.test_tier2_boundaries.TestTier2Boundaries.test_t2_r2_03_oversized_fields_and_invalid_visual_preset", "Empty/oversized display_name, persona_prompt, and invalid visual_preset return 400"),
    TestSpec("T2-R2-04", 2, "R2", ("F6",), "tests_e2e.test_tier2_boundaries.TestTier2Boundaries.test_t2_r2_04_federated_node_cap_boundary_and_hijack", "Federated node cap N succeeds, N+1 returns 409, cross-actor hijack returns 403"),
    TestSpec("T2-R2-05", 2, "R2", ("F4", "F5"), "tests_e2e.test_tier2_boundaries.TestTier2Boundaries.test_t2_r2_05_archived_member_auth_and_dispatch_rejected", "Archived member token rejected 401/403 and task dispatch rejected 400/403"),
    TestSpec("T2-R2-06", 2, "R2", ("F7",), "tests_e2e.test_tier2_boundaries.TestTier2Boundaries.test_t2_r2_06_windows_bundle_invalid_slug_and_secret_rejection", "Windows bundle rejects invalid form slug and flags secret material in verify_bundle_zip"),

    # Tier 2: R4 Boundaries & Negatives (4)
    TestSpec("T2-R4-01", 2, "R4", ("F1", "F12"), "tests_e2e.test_tier2_boundaries.TestTier2Boundaries.test_t2_r4_01_zero_external_network_calls_in_cdp", "Headless Chrome makes zero external non-loopback network requests across views"),
    TestSpec("T2-R4-02", 2, "R4", ("F1", "F12"), "tests_e2e.test_tier2_boundaries.TestTier2Boundaries.test_t2_r4_02_zero_csp_unsafe_patterns_in_vendor", "Zero eval, new Function, .style., style=, or innerHTML inside web/vendor/*"),
    TestSpec("T2-R4-03", 2, "R4", ("F12",), "tests_e2e.test_tier2_boundaries.TestTier2Boundaries.test_t2_r4_03_adversarial_markdown_resilience", "Long lines, wide tables, deep lists, and control chars render quickly without crash"),
    TestSpec("T2-R4-05", 2, "R4", ("F1", "F3"), "tests_e2e.test_tier2_boundaries.TestTier2Boundaries.test_t2_r4_05_publication_check_clean_on_vendored_oss", "probes.publication_check reports zero issues with vendored OSS assets present"),

    # Tier 2: R5 Boundaries & Negatives (5)
    TestSpec("T2-R5-01", 2, "R5", ("F4", "F8"), "tests_e2e.test_tier2_boundaries.TestTier2Boundaries.test_t2_r5_01_wal_ioerr_runtime_fallback_to_delete", "OperationalError on PRAGMA journal_mode=WAL falls back to DELETE automatically"),
    TestSpec("T2-R5-02", 2, "R5", ("F4", "F8"), "tests_e2e.test_tier2_boundaries.TestTier2Boundaries.test_t2_r5_02_private_material_rejected_on_new_endpoints", "PRIVATE_MATERIAL (keys, paths, synthetic secrets, synthetic UUIDs) rejected 400 on R2"),
    TestSpec("T2-R5-03", 2, "R5", ("F5", "F9"), "tests_e2e.test_tier2_boundaries.TestTier2Boundaries.test_t2_r5_03_max_body_content_type_and_origin_guards", "65 KiB body returns 413, text/plain returns 415, mismatched Origin returns 403"),
    TestSpec("T2-R5-04", 2, "R5", ("F5", "F9"), "tests_e2e.test_tier2_boundaries.TestTier2Boundaries.test_t2_r5_04_unauthenticated_and_worker_only_boundaries", "Unauthenticated requests return 401; worker_only restricts owner endpoints"),
    TestSpec("T2-R5-05", 2, "R5", ("F12",), "tests_e2e.test_tier2_boundaries.TestTier2Boundaries.test_t2_r5_05_path_traversal_and_non_allowlisted_static_blocked", "Non-allowlisted paths and traversal attempts return 404 without leaking state"),

    # Tier 3: Pairwise Cross-Feature & Headless Chrome CDP Matrix (7)
    TestSpec("T3-PW-01", 3, "R2", ("F4", "F7", "F9", "F10"), "tests_e2e.test_tier3_pairwise_cdp.TestTier3PairwiseAndCDP.test_t3_pw_01_custom_member_windows_bundle_and_federation", "R2 custom member + Windows bundle + paired node sync"),
    TestSpec("T3-PW-02", 3, "R1", ("F1", "F2", "F3", "F11", "F12"), "tests_e2e.test_tier3_pairwise_cdp.TestTier3PairwiseAndCDP.test_t3_pw_02_static_vendor_tauri_and_publication", "R1 + R4 vendored HTTP CSP + Tauri recursive glob + publication_check"),
    TestSpec("T3-PW-04", 3, "R2", ("F4", "F5", "F6", "F13"), "tests_e2e.test_tier3_pairwise_cdp.TestTier3PairwiseAndCDP.test_t3_pw_04_seven_custom_members_in_sanctuary_stage_ui", "7 custom members break 5-node UI truncation in #sanctuary-stage via CDP"),
    TestSpec("T3-CDP-01", 3, "R1", ("F11", "F12", "F13", "F14"), "tests_e2e.test_tier3_pairwise_cdp.TestTier3PairwiseAndCDP.test_t3_cdp_01_desktop_1440x900_dark", "CDP matrix 1440x900 dark: CSP, contrast, views, dialogs, zero overflow/overlap"),
    TestSpec("T3-CDP-02", 3, "R1", ("F11", "F12", "F13", "F14"), "tests_e2e.test_tier3_pairwise_cdp.TestTier3PairwiseAndCDP.test_t3_cdp_02_desktop_1440x900_light", "CDP matrix 1440x900 light: CSP, contrast, views, dialogs, zero overflow/overlap"),
    TestSpec("T3-CDP-03", 3, "R1", ("F11", "F12", "F13", "F14"), "tests_e2e.test_tier3_pairwise_cdp.TestTier3PairwiseAndCDP.test_t3_cdp_03_mobile_390x844_dark", "CDP matrix 390x844 mobile dark: CSP, contrast, views, zero overflow/overlap"),
    TestSpec("T3-CDP-04", 3, "R1", ("F11", "F12", "F13", "F14"), "tests_e2e.test_tier3_pairwise_cdp.TestTier3PairwiseAndCDP.test_t3_cdp_04_mobile_390x844_light", "CDP matrix 390x844 mobile light: CSP, contrast, views, zero overflow/overlap"),

    # Tier 4: Real-World Application Scenarios (3)
    TestSpec("T4-SCEN-02", 4, "R2", ("F4", "F6", "F7", "F9", "F10"), "tests_e2e.test_tier4_scenarios.TestTier4Scenarios.test_t4_scen_02_hub_windows_custom_persona_collaboration", "Hub + Windows custom persona bundle + TLS sync + CDP UI verification"),
    TestSpec("T4-SCEN-04", 4, "R4", ("F1", "F11", "F12", "F14"), "tests_e2e.test_tier4_scenarios.TestTier4Scenarios.test_t4_scen_04_offline_oss_markdown_and_code_rendering", "Offline MIT OSS marked/Prism/tabler rendering in desktop & mobile dark/light CDP"),
    TestSpec("T4-SCEN-05", 4, "R5", ("F2", "F4", "F8", "F15", "F16"), "tests_e2e.test_tier4_scenarios.TestTier4Scenarios.test_t4_scen_05_full_regression_ntfs3_and_repo_safety_audit", "publication_check, node --check, ntfs3 DELETE, TMPDIR=/dev/shm, R5 git guard"),
)
