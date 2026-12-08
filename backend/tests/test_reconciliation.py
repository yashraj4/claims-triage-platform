"""Reconciliation engine tests: planted anomalies must be found exactly.

Fixture dataset (14 settlement rows, all planted anomalies disjoint):

    CLM-OK        matched                      -> no discrepancy
    CLM-DRIFT     12450.00 -> 12450.05         -> ROUNDING_DRIFT  (at tolerance)
    CLM-EDGE      100.00   -> 100.06           -> AMOUNT_MISMATCH (1 paisa over)
    CLM-BIG       5000.00  -> 4800.00          -> AMOUNT_MISMATCH
    CLM-ZERO      800.00   -> 0.00             -> AMOUNT_MISMATCH
    CLM-LATE      settled 64 days after submit -> LATE_SETTLEMENT
    CLM-INACTIVE  paid on an EXPIRED policy    -> POLICY_INACTIVE
    CLM-DUP       paid twice                   -> DUPLICATE_SETTLEMENT (2nd row)
    CLM-NEG       1000.00  -> -500.00          -> NEGATIVE_AMOUNT only
    CLM-NOPE      orphan settlement            -> MISSING_CLAIM
    (3 rows)      bad amount / bad date / no claim id -> INVALID_RECORD x3
    CLM-MISSING   approved, never paid         -> MISSING_SETTLEMENT
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.services.reconciliation import get_report, run_reconciliation
from app.services.staging import stage_records
from helpers import make_claim, make_policy

BATCH = "SETTLE_TEST_2026_12_07"

SETTLEMENTS = [
    # matched
    {"settlement_id": "STL-OK", "claim_id": "CLM-OK", "batch_id": BATCH,
     "amount_paid": "10000.00", "settled_at": "2026-03-10T10:00:00"},
    # rounding drift exactly at the 0.05 tolerance
    {"settlement_id": "STL-DRIFT", "claim_id": "CLM-DRIFT", "batch_id": BATCH,
     "amount_paid": "12450.05", "settled_at": "2026-03-10T10:00:00"},
    # one paisa beyond tolerance -> material mismatch
    {"settlement_id": "STL-EDGE", "claim_id": "CLM-EDGE", "batch_id": BATCH,
     "amount_paid": "100.06", "settled_at": "2026-03-10T10:00:00"},
    {"settlement_id": "STL-BIG", "claim_id": "CLM-BIG", "batch_id": BATCH,
     "amount_paid": "4800.00", "settled_at": "2026-03-10T10:00:00"},
    {"settlement_id": "STL-ZERO", "claim_id": "CLM-ZERO", "batch_id": BATCH,
     "amount_paid": "0.00", "settled_at": "2026-03-10T10:00:00"},
    # SLA breach (submitted 2026-01-10, settled 2026-03-15 = 64 days)
    {"settlement_id": "STL-LATE", "claim_id": "CLM-LATE", "batch_id": BATCH,
     "amount_paid": "2000.00", "settled_at": "2026-03-15T10:00:00"},
    # paid on an expired policy
    {"settlement_id": "STL-INACTIVE", "claim_id": "CLM-INACTIVE",
     "batch_id": BATCH, "amount_paid": "3000.00",
     "settled_at": "2026-03-10T10:00:00"},
    # duplicate payment (two rows, same claim)
    {"settlement_id": "STL-DUP-1", "claim_id": "CLM-DUP", "batch_id": BATCH,
     "amount_paid": "7000.00", "settled_at": "2026-03-10T10:00:00"},
    {"settlement_id": "STL-DUP-2", "claim_id": "CLM-DUP", "batch_id": BATCH,
     "amount_paid": "7000.00", "settled_at": "2026-03-11T10:00:00"},
    # negative payment (reversal)
    {"settlement_id": "STL-NEG", "claim_id": "CLM-NEG", "batch_id": BATCH,
     "amount_paid": "-500.00", "settled_at": "2026-03-10T10:00:00"},
    # orphan: no such claim
    {"settlement_id": "STL-ORPHAN", "claim_id": "CLM-NOPE", "batch_id": BATCH,
     "amount_paid": "400.00", "settled_at": "2026-03-10T10:00:00"},
    # three staging-invalid rows
    {"settlement_id": "STL-BADAMT", "claim_id": "CLM-OK", "batch_id": BATCH,
     "amount_paid": "abc", "settled_at": "2026-03-10T10:00:00"},
    {"settlement_id": "STL-BADDATE", "claim_id": "CLM-OK", "batch_id": BATCH,
     "amount_paid": "100.00", "settled_at": "31/02/2026"},
    {"settlement_id": "STL-NOCID", "claim_id": "", "batch_id": BATCH,
     "amount_paid": "100.00", "settled_at": "2026-03-10T10:00:00"},
]

EXPECTED_COUNTS = {
    "DUPLICATE_SETTLEMENT": 1,
    "MISSING_CLAIM": 1,
    "MISSING_SETTLEMENT": 1,
    "ROUNDING_DRIFT": 1,
    "AMOUNT_MISMATCH": 3,   # EDGE + BIG + ZERO
    "LATE_SETTLEMENT": 1,
    "POLICY_INACTIVE": 1,
    "NEGATIVE_AMOUNT": 1,
    "INVALID_RECORD": 3,
}
# A batch-scoped run cannot know which claims that batch should have paid,
# so MISSING_SETTLEMENT is only present in unscoped runs.
EXPECTED_SCOPED_COUNTS = {k: v for k, v in EXPECTED_COUNTS.items()
                          if k != "MISSING_SETTLEMENT"}


def build_fixture(db_session) -> None:
    make_policy(db_session, "POL-T1", coverage_limit="100000.00")
    make_policy(db_session, "POL-EXPIRED", status="EXPIRED",
                effective_date=date(2026, 1, 1), expiry_date=date(2026, 12, 31))

    approved = dict(status="APPROVED", load_notes="")
    make_claim(db_session, "CLM-OK", amount_claimed="10000.00", **approved)
    make_claim(db_session, "CLM-DRIFT", amount_claimed="12450.00", **approved)
    make_claim(db_session, "CLM-EDGE", amount_claimed="100.00", **approved)
    make_claim(db_session, "CLM-BIG", amount_claimed="5000.00", **approved)
    make_claim(db_session, "CLM-ZERO", amount_claimed="800.00", **approved)
    make_claim(db_session, "CLM-LATE", amount_claimed="2000.00",
               loss_date=date(2026, 1, 1),
               submitted_at=datetime(2026, 1, 10, 9, 0, 0), **approved)
    make_claim(db_session, "CLM-INACTIVE", amount_claimed="3000.00",
               policy_id="POL-EXPIRED", **approved)
    make_claim(db_session, "CLM-DUP", amount_claimed="7000.00", **approved)
    make_claim(db_session, "CLM-NEG", amount_claimed="1000.00", **approved)
    make_claim(db_session, "CLM-MISSING", amount_claimed="9000.00", **approved)
    # not approved -> no settlement expected (must NOT count as missing)
    make_claim(db_session, "CLM-SUB", amount_claimed="500.00",
               status="SUBMITTED", load_notes="")
    # clean claim with data-quality notes -> excluded from expected set
    make_claim(db_session, "CLM-NOTES", amount_claimed="600.00",
               status="APPROVED", load_notes='["intake issue"]')

    stage_records(db_session, SETTLEMENTS, BATCH)


@pytest.fixture
def fixture_db(db_session):
    build_fixture(db_session)
    return db_session


# --------------------------------------------------------------------- #
# Exact ground-truth assertions
# --------------------------------------------------------------------- #

def test_reconciliation_finds_every_planted_anomaly(fixture_db):
    result = run_reconciliation(fixture_db, chunk_size=3)

    assert result["status"] == "COMPLETED"
    assert result["total_records"] == 14
    assert result["discrepancy_counts"] == EXPECTED_COUNTS
    # distinct mismatched settlement rows; matched = OK + first DUP row
    assert result["mismatched_records"] == 12
    assert result["matched_records"] == 2
    assert result["duplicate_claim_ids"] == 1
    assert result["amount_discrepancies"] == 4  # 1 drift + 3 mismatches


def test_chunked_run_produces_latency_percentiles(fixture_db):
    result = run_reconciliation(fixture_db, chunk_size=3)
    assert result["chunk_count"] == 5          # ceil(14 / 3)
    assert result["chunk_size"] == 3
    assert result["p50_ms"] is not None and result["p50_ms"] >= 1
    assert result["p95_ms"] >= result["p50_ms"]
    assert result["p99_ms"] >= result["p95_ms"]
    assert set(result["phase_timings_ms"]) == {
        "duplicates", "chunked_match", "missing_settlement", "summary", "total"}


def test_run_row_is_persisted_with_metrics(fixture_db):
    result = run_reconciliation(fixture_db, chunk_size=5)
    row = fixture_db.execute(text("""
        SELECT status, total_records, matched_records, mismatched_records,
               duplicate_claim_ids, amount_discrepancies,
               p50_ms, p95_ms, p99_ms, jsonb_array_length(chunk_latencies_ms) AS n
        FROM reconciliation_runs WHERE run_id = :run_id
    """), {"run_id": result["run_id"]}).mappings().one()
    assert row["status"] == "COMPLETED"
    assert row["total_records"] == 14
    assert row["mismatched_records"] == 12
    assert row["duplicate_claim_ids"] == 1
    assert int(row["n"]) == 3                  # ceil(14 / 5)
    assert row["p95_ms"] >= 1


def test_amounts_stay_decimal_end_to_end(fixture_db):
    result = run_reconciliation(fixture_db, chunk_size=100)
    report = get_report(fixture_db, result["run_id"],
                        discrepancy_type="AMOUNT_MISMATCH", limit=10)
    items = {i["settlement_id"]: i for i in report["discrepancies"]["items"]}
    assert items["STL-BIG"]["expected_amount"] == "5000.00"
    assert items["STL-BIG"]["actual_amount"] == "4800.00"
    assert items["STL-BIG"]["delta"] == "-200.00"
    assert items["STL-ZERO"]["delta"] == "-800.00"
    # JSON must contain no raw floats for money
    import json
    assert '"5000.00"' in json.dumps(report)


def test_missing_settlement_only_for_unscoped_runs(fixture_db):
    scoped = run_reconciliation(fixture_db, batch_id=BATCH, chunk_size=100)
    assert "MISSING_SETTLEMENT" not in scoped["discrepancy_counts"]

    unscoped = run_reconciliation(fixture_db, chunk_size=100)
    assert unscoped["discrepancy_counts"]["MISSING_SETTLEMENT"] == 1


def test_report_detail_for_each_discrepancy_type(fixture_db):
    result = run_reconciliation(fixture_db, chunk_size=100)
    report = get_report(fixture_db, result["run_id"])

    counts = report["summary"]["counts_by_type"]
    assert counts == EXPECTED_COUNTS
    assert report["discrepancies"]["total"] == sum(EXPECTED_COUNTS.values())

    # item-level spot checks
    by_type = {}
    for item in report["discrepancies"]["items"]:
        by_type.setdefault(item["discrepancy_type"], []).append(item)

    drift = by_type["ROUNDING_DRIFT"][0]
    assert drift["claim_id"] == "CLM-DRIFT"
    assert drift["delta"] == "0.05"

    dup = by_type["DUPLICATE_SETTLEMENT"][0]
    assert dup["settlement_id"] == "STL-DUP-2"     # second occurrence only
    assert dup["detail"]["occurrence"] == 2

    invalid = {i["settlement_id"] for i in by_type["INVALID_RECORD"]}
    assert invalid == {"STL-BADAMT", "STL-BADDATE", "STL-NOCID"}

    missing = by_type["MISSING_SETTLEMENT"][0]
    assert missing["claim_id"] == "CLM-MISSING"
    assert missing["record_kind"] == "CLAIM"
    assert missing["expected_amount"] is None

    late = by_type["LATE_SETTLEMENT"][0]
    assert late["detail"]["days_after_submission"] == 64


def test_report_filters_and_pagination(fixture_db):
    result = run_reconciliation(fixture_db, chunk_size=100)
    run_id = result["run_id"]

    only_drift = get_report(fixture_db, run_id,
                            discrepancy_type="ROUNDING_DRIFT")
    assert only_drift["discrepancies"]["total"] == 1

    by_claim = get_report(fixture_db, run_id, claim_id="CLM-DUP")
    assert by_claim["discrepancies"]["total"] == 1  # only the flagged row

    big_deltas = get_report(fixture_db, run_id, min_abs_delta=Decimal("100"))
    delta_claims = {i["claim_id"] for i in big_deltas["discrepancies"]["items"]}
    # 200, 800 and the -1500 reversal carry |delta| >= 100 (0.06 does not)
    assert delta_claims == {"CLM-BIG", "CLM-ZERO", "CLM-NEG"}

    page1 = get_report(fixture_db, run_id, limit=5, offset=0)
    page2 = get_report(fixture_db, run_id, limit=5, offset=5)
    assert page1["discrepancies"]["total"] == 13
    assert len(page1["discrepancies"]["items"]) == 5
    assert len(page2["discrepancies"]["items"]) == 5
    ids1 = {i["id"] for i in page1["discrepancies"]["items"]}
    ids2 = {i["id"] for i in page2["discrepancies"]["items"]}
    assert not ids1 & ids2                     # no overlap between pages

    with pytest.raises(KeyError):
        get_report(fixture_db, "RUN-DOES-NOT-EXIST")


# --------------------------------------------------------------------- #
# HTTP surface
# --------------------------------------------------------------------- #

def test_run_via_api_and_fetch_report(client, fixture_db):
    resp = client.post("/api/v1/reconciliations/run",
                       json={"batch_id": BATCH, "triggered_by": "test"})
    assert resp.status_code == 201, resp.text
    run = resp.json()
    assert run["status"] == "COMPLETED"
    assert run["total_records"] == 14
    assert run["discrepancy_counts"]["ROUNDING_DRIFT"] == 1
    assert run["p95_ms"] >= 1
    # batch-scoped run: no claim-level expectation, no warnings
    assert "MISSING_SETTLEMENT" not in run["discrepancy_counts"]
    assert run["warnings"] == []

    report = client.get(
        f"/api/v1/reconciliations/{run['run_id']}/report",
        params={"discrepancy_type": "AMOUNT_MISMATCH"}).json()
    assert report["run"]["run_id"] == run["run_id"]
    assert report["discrepancies"]["total"] == 3
    assert report["summary"]["counts_by_type"] == EXPECTED_SCOPED_COUNTS


def test_upload_csv_then_run(client, fixture_db):
    import csv
    import io

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=[
        "settlement_id", "claim_id", "batch_id", "amount_paid",
        "settled_at", "payment_ref"])
    writer.writeheader()
    for row in SETTLEMENTS:
        writer.writerow(row)
    csv_bytes = buf.getvalue().encode("utf-8")

    resp = client.post(
        "/api/v1/reconciliations/upload",
        files={"file": ("batch.csv", csv_bytes, "text/csv")},
        params={"batch_id": "UPLOAD-BATCH-1", "run": "true"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["batch_id"] == "UPLOAD-BATCH-1"
    assert body["total"] == 14
    assert body["valid"] == 11
    assert body["invalid"] == 3
    assert body["run"]["status"] == "COMPLETED"
    assert body["run"]["discrepancy_counts"]["INVALID_RECORD"] == 3
    assert body["run"]["total_records"] == 14


def test_summary_endpoint_is_deterministic_without_ai_key(client, fixture_db,
                                                          monkeypatch):
    from app.config import Settings
    from app.services import ai_summary
    # pin settings so the test never depends on the host environment
    monkeypatch.setattr(ai_summary, "settings", Settings(ai_api_key=""))

    run = client.post("/api/v1/reconciliations/run",
                      json={"batch_id": BATCH}).json()

    resp = client.post(f"/api/v1/reconciliations/{run['run_id']}/summary")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["source"] == "deterministic"
    assert body["model"] is None
    assert body["run_id"] == run["run_id"]
    assert any("AI_API_KEY" in w for w in body["warnings"])
    assert body["summary_text"]
    assert body["word_count"] > 5
    # the summary quotes real run numbers
    assert "14" in body["summary_text"]
    assert "AMOUNT_MISMATCH" in body["summary_text"]

    # the summarizer payload must be PII-free (no claimant refs / names)
    payload = body["input_payload"]
    flat = str(payload)
    assert "claimant_ref" not in flat
    assert "CUST-" not in flat
    assert "Test Holder" not in flat
    assert payload["counts_by_type"]["AMOUNT_MISMATCH"] == 3
    assert len(payload["sample_rows"]) <= 8


def test_summary_falls_back_when_llm_is_unreachable(client, fixture_db,
                                                    monkeypatch):
    """Provider errors must degrade to the deterministic summarizer, not 500."""
    from app.config import Settings
    from app.services import ai_summary
    monkeypatch.setattr(ai_summary, "settings", Settings(
        ai_api_key="test-key",
        ai_base_url="http://127.0.0.1:9",   # nothing listens here
        ai_timeout_seconds=0.5,
    ))

    run = client.post("/api/v1/reconciliations/run",
                      json={"batch_id": BATCH}).json()
    resp = client.post(f"/api/v1/reconciliations/{run['run_id']}/summary")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["source"] == "deterministic"
    assert any("llm_unavailable" in w for w in body["warnings"])
    assert body["summary_text"]


def test_runs_list_endpoint(client, fixture_db):
    run = client.post("/api/v1/reconciliations/run",
                      json={"batch_id": BATCH}).json()
    resp = client.get("/api/v1/reconciliations/runs")
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert items[0]["run_id"] == run["run_id"]
    assert items[0]["total_records"] == 14
