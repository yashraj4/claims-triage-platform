"""One-off verification: run reconciliation against the loaded production data
and assert the discrepancy counts match anomalies_manifest.json exactly.

Usage (from repo root):
    python backend/tests/verify_ground_truth.py

The comparison logic lives in tests/ground_truth.py so the opt-in pytest
(RUN_SLOW_TESTS=1) and this script cannot drift apart.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from sqlalchemy import text  # noqa: E402

from app.db import session_scope  # noqa: E402
from ground_truth import (  # noqa: E402
    PRODUCTION_DATABASE_URL,
    format_report,
    run_check,
)

with session_scope(PRODUCTION_DATABASE_URL) as session:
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
    print("running unscoped reconciliation over the settlement table ...")

    report = run_check(session)

    print(format_report(report))

    if not report["ok"]:
        print("\nGROUND TRUTH MISMATCH")
        sys.exit(1)
    print("\nGROUND TRUTH VERIFIED: every planted anomaly found, no extras.")
