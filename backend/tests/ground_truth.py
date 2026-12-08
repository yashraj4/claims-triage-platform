"""Shared ground-truth check: compare a reconciliation run against the
generator's manifest.

Used by two entry points:
  * `python backend/tests/verify_ground_truth.py`  (one-off CLI, production DB)
  * `pytest -m slow` / `RUN_SLOW_TESTS=1`          (opt-in test, production DB)

The check is deliberately independent of the pytest fixtures - it needs the
*loaded production dataset*, not a truncated test database.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
MANIFEST_PATH = ROOT / "data" / "anomalies_manifest.json"

# Production DB the loaded dataset lives in. Tests never touch it unless the
# slow suite is explicitly enabled.
PRODUCTION_DATABASE_URL = (
    "postgresql+psycopg2://postgres@127.0.0.1:5432/claims_qa"
)


def load_manifest(path: Path = MANIFEST_PATH) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(
            f"manifest not found: {path} - run scripts/generate_claims.py first"
        )
    return json.loads(path.read_text("utf-8"))


def compare_counts(
    expected: dict[str, int], actual: dict[str, int]
) -> list[dict[str, Any]]:
    """Row-by-row comparison of expected vs actual discrepancy counts."""
    rows: list[dict[str, Any]] = []
    for dtype in sorted(set(expected) | set(actual)):
        e, a = expected.get(dtype, 0), actual.get(dtype, 0)
        rows.append({"type": dtype, "expected": e, "actual": a, "ok": e == a})
    return rows


def run_check(session) -> dict[str, Any]:
    """Run an unscoped reconciliation and validate it against the manifest.

    Returns a report dict; `report["ok"]` is False when anything mismatches.
    Raises only for environment problems (missing manifest/tables).
    """
    from app.services.reconciliation import get_report, run_reconciliation

    manifest = load_manifest()
    sa = manifest["settlement_anomalies"]

    result = run_reconciliation(session, triggered_by="ground_truth")
    rows = compare_counts(sa["expected_discrepancy_counts"], result["discrepancy_counts"])

    totals = [
        {
            "name": "total",
            "expected": sa["expected_total_settlements"],
            "actual": result["total_records"],
        },
        {
            "name": "matched",
            "expected": sa["expected_matched_records"],
            "actual": result["matched_records"],
        },
        {
            "name": "mismatched",
            "expected": sa["expected_mismatched_records"],
            "actual": result["mismatched_records"],
        },
    ]
    for t in totals:
        t["ok"] = t["expected"] == t["actual"]

    report = get_report(session, result["run_id"], limit=3)
    ok = all(r["ok"] for r in rows) and all(t["ok"] for t in totals)

    return {
        "ok": ok,
        "run": result,
        "type_rows": rows,
        "totals": totals,
        "top_discrepancies": report["discrepancies"]["items"],
    }


def format_report(report: dict[str, Any]) -> str:
    run = report["run"]
    lines = [
        f"run_id={run['run_id']} duration={run['duration_ms']} ms "
        f"chunks={run['chunk_count']} p50/p95/p99="
        f"{run['p50_ms']}/{run['p95_ms']}/{run['p99_ms']} ms",
        f"phase timings: {run['phase_timings_ms']}",
        "",
        f"{'type':<24} {'expected':>9} {'actual':>9}  ok",
        "-" * 50,
    ]
    for r in report["type_rows"]:
        lines.append(
            f"{r['type']:<24} {r['expected']:>9} {r['actual']:>9}  "
            f"{'YES' if r['ok'] else 'NO'}"
        )
    lines.append("")
    for t in report["totals"]:
        lines.append(
            f"{t['name']:<10} expected {t['expected']:>6}  actual "
            f"{t['actual']:>6}  {'YES' if t['ok'] else 'NO'}"
        )
    lines.append("")
    lines.append("top discrepancies by |delta|:")
    for item in report["top_discrepancies"]:
        lines.append(
            f"  {item['discrepancy_type']:<20} claim={item['claim_id']} "
            f"settlement={item['settlement_id']} "
            f"expected={item['expected_amount']} actual={item['actual_amount']} "
            f"delta={item['delta']}"
        )
    return "\n".join(lines)
