"""One-off verification: run reconciliation against the loaded production data
and assert the discrepancy counts match anomalies_manifest.json exactly.

Usage (from repo root):
    python backend/tests/verify_ground_truth.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from sqlalchemy import text  # noqa: E402

from app.db import session_scope  # noqa: E402
from app.services.reconciliation import get_report, run_reconciliation  # noqa: E402

manifest = json.loads((ROOT / "data" / "anomalies_manifest.json").read_text("utf-8"))
expected = manifest["settlement_anomalies"]["expected_discrepancy_counts"]

with session_scope() as session:
    counts = session.execute(text("""
        SELECT 'policies' t, count(*) n FROM policies
        UNION ALL SELECT 'claims', count(*) FROM claims
        UNION ALL SELECT 'claim_events', count(*) FROM claim_events
        UNION ALL SELECT 'settlement_records', count(*) FROM settlement_records
    """)).all()
    print("row counts:")
    for t, n in counts:
        print(f"  {t:<20} {n:>9,}")
    print()

    print("running unscoped reconciliation over 52,519 settlement rows ...")
    result = run_reconciliation(session, triggered_by="verify")
    print(f"  run_id={result['run_id']} duration={result['duration_ms']} ms "
          f"chunks={result['chunk_count']} p50/p95/p99="
          f"{result['p50_ms']}/{result['p95_ms']}/{result['p99_ms']} ms")
    print(f"  phase timings: {result['phase_timings_ms']}")
    print()

    actual = result["discrepancy_counts"]
    print(f"{'type':<24} {'expected':>9} {'actual':>9}  ok")
    print("-" * 50)
    ok = True
    for dtype in sorted(set(expected) | set(actual)):
        e, a = expected.get(dtype, 0), actual.get(dtype, 0)
        match = e == a
        ok = ok and match
        print(f"{dtype:<24} {e:>9} {a:>9}  {'YES' if match else 'NO'}")
    print()

    exp_total = manifest["settlement_anomalies"]["expected_total_settlements"]
    exp_matched = manifest["settlement_anomalies"]["expected_matched_records"]
    exp_mismatched = manifest["settlement_anomalies"]["expected_mismatched_records"]
    print(f"total      expected {exp_total:>6}  actual {result['total_records']:>6}  "
          f"{'YES' if exp_total == result['total_records'] else 'NO'}")
    print(f"matched    expected {exp_matched:>6}  actual {result['matched_records']:>6}  "
          f"{'YES' if exp_matched == result['matched_records'] else 'NO'}")
    print(f"mismatched expected {exp_mismatched:>6}  actual "
          f"{result['mismatched_records']:>6}  "
          f"{'YES' if exp_mismatched == result['mismatched_records'] else 'NO'}")
    print()

    report = get_report(session, result["run_id"], limit=3)
    print("top 3 discrepancies by |delta|:")
    for item in report["discrepancies"]["items"]:
        print(f"  {item['discrepancy_type']:<20} claim={item['claim_id']} "
              f"settlement={item['settlement_id']} "
              f"expected={item['expected_amount']} actual={item['actual_amount']} "
              f"delta={item['delta']}")

    if not ok:
        print("\nGROUND TRUTH MISMATCH")
        sys.exit(1)
    print("\nGROUND TRUTH VERIFIED: every planted anomaly found, no extras.")
