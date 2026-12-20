"""CLI inventory validator and summary tool for Avalon 4-tier E2E suite."""
from __future__ import annotations

import argparse
from collections import Counter
import importlib
import json
import sys
import unittest

from tests_e2e.catalog import CATALOG, TestSpec


def validate_catalog() -> tuple[list[str], dict]:
    errors: list[str] = []
    seen_ids: set[str] = set()
    loader = unittest.TestLoader()
    by_tier: Counter[int] = Counter()
    by_req: dict[str, Counter[int]] = {}

    for spec in CATALOG:
        if spec.test_id in seen_ids:
            errors.append(f"Duplicate test_id: {spec.test_id}")
        seen_ids.add(spec.test_id)

        parts = spec.target.rsplit(".", 2)
        if len(parts) != 3:
            errors.append(f"Invalid target format for {spec.test_id}: {spec.target}")
            continue
        mod_name, cls_name, meth_name = parts
        try:
            mod = importlib.import_module(mod_name)
            cls = getattr(mod, cls_name)
            meth = getattr(cls, meth_name)
        except Exception as exc:
            errors.append(f"Missing target for {spec.test_id} ({spec.target}): {exc}")
            continue

        if not issubclass(cls, unittest.TestCase):
            errors.append(f"{spec.test_id} target class {cls_name} is not a unittest.TestCase")
        if not callable(meth):
            errors.append(f"{spec.test_id} target method {meth_name} is not callable")
        if getattr(cls, "__unittest_skip__", False) or getattr(meth, "__unittest_skip__", False):
            errors.append(f"{spec.test_id} MUST NOT use @unittest.skip")

        suite = loader.loadTestsFromName(spec.target)
        if suite.countTestCases() != 1:
            errors.append(f"{spec.test_id} loaded {suite.countTestCases()} test cases (expected 1)")

        by_tier[spec.tier] += 1
        by_req.setdefault(spec.requirement, Counter())[spec.tier] += 1

    # Enforce coverage thresholds for active requirements (R3 team_collab retired in v3.6)
    for req in ("R1", "R2", "R4", "R5"):
        t1 = by_req.get(req, Counter())[1]
        t2 = by_req.get(req, Counter())[2]
        if t1 < 5:
            errors.append(f"Requirement {req} Tier 1 count {t1} < 5")
        if t2 < 4:
            errors.append(f"Requirement {req} Tier 2 count {t2} < 4")
    if by_tier[3] < 7:
        errors.append(f"Tier 3 count {by_tier[3]} < 7")
    if by_tier[4] < 3:
        errors.append(f"Tier 4 count {by_tier[4]} < 3")

    tier1_4_total = sum(by_tier[t] for t in (1, 2, 3, 4))
    summary = {
        "total_cataloged": len(CATALOG),
        "tier0_count": by_tier[0],
        "tier1_to_4_count": tier1_4_total,
        "by_tier": {f"tier_{t}": by_tier[t] for t in sorted(by_tier)},
        "by_requirement": {
            req: {"tier_1": by_req[req][1], "tier_2": by_req[req][2], "tier_3": by_req[req][3], "tier_4": by_req[req][4]}
            for req in sorted(by_req)
        },
        "errors": errors,
    }
    return errors, summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect", action="store_true", help="Validate and print E2E test catalog coverage")
    parser.add_argument("--json", action="store_true", help="Output JSON summary")
    args = parser.parse_args(argv)

    errors, summary = validate_catalog()
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(
            f"Avalon E2E Catalog: {summary['tier1_to_4_count']} Tier 1-4 tests "
            f"+ {summary['tier0_count']} Tier 0 self-tests (total {summary['total_cataloged']})"
        )
        for tier_key, count in summary["by_tier"].items():
            print(f"  {tier_key}: {count}")
        print("  Per-requirement Tier 1 / Tier 2 coverage:")
        for req, counts in summary["by_requirement"].items():
            print(f"    {req}: T1={counts['tier_1']}, T2={counts['tier_2']}, T3={counts['tier_3']}, T4={counts['tier_4']}")
        if errors:
            print("Catalog validation errors:", file=sys.stderr)
            for err in errors:
                print(f"  - {err}", file=sys.stderr)
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
