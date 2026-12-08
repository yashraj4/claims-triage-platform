"""Opt-in ground-truth test against the LOADED PRODUCTION dataset.

Skipped by default because it sweeps the full settlement table (~2.3 s) and
reads `claims_qa`, which the normal suite never touches.

Enable with:

    RUN_SLOW_TESTS=1 python -m pytest tests/test_ground_truth_slow.py -v

The comparison logic is shared with `verify_ground_truth.py` via
`tests/ground_truth.py`, so the CLI check and this test cannot drift apart.
"""

from __future__ import annotations

import os

import pytest

from ground_truth import PRODUCTION_DATABASE_URL, format_report, run_check

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_SLOW_TESTS") != "1",
    reason="set RUN_SLOW_TESTS=1 to sweep the loaded production dataset",
)


@pytest.fixture(scope="module")
def ground_truth_report():
    from app.db import session_scope

    with session_scope(PRODUCTION_DATABASE_URL) as session:
        yield run_check(session)


def test_every_planted_anomaly_is_found(ground_truth_report):
    bad = [r for r in ground_truth_report["type_rows"] if not r["ok"]]
    detail = "\n".join(
        f"  {r['type']}: expected {r['expected']}, got {r['actual']}" for r in bad
    )
    assert not bad, f"discrepancy counts diverged from the manifest:\n{detail}"


def test_totals_match_manifest(ground_truth_report):
    bad = [t for t in ground_truth_report["totals"] if not t["ok"]]
    detail = "\n".join(
        f"  {t['name']}: expected {t['expected']}, got {t['actual']}" for t in bad
    )
    assert not bad, f"record totals diverged from the manifest:\n{detail}"


def test_run_report_is_readable(ground_truth_report):
    """The report endpoint must return rows for a full-scope run."""
    items = ground_truth_report["top_discrepancies"]
    assert items, "full-scope run produced no discrepancies"
    assert ground_truth_report["run"]["total_records"] > 0


def test_full_report_formatting(ground_truth_report):
    """Smoke-check the shared formatter so CLI output never crashes."""
    text = format_report(ground_truth_report)
    assert "run_id=" in text
    assert "expected" in text and "actual" in text
    assert "YES" in text  # every count matched, so no NO line should appear
    assert "  NO" not in text
