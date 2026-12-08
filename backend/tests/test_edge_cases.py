"""Edge cases: empty scopes, double runs, inline batches, bad uploads,
unknown resources."""

from __future__ import annotations

from helpers import assert_error, make_claim, make_policy


def test_run_on_empty_database_returns_zeros_not_error(client, db_session):
    resp = client.post("/api/v1/reconciliations/run", json={})
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["status"] == "COMPLETED"
    assert body["total_records"] == 0
    assert body["matched_records"] == 0
    assert body["mismatched_records"] == 0
    assert body["discrepancy_counts"] == {}
    assert body["chunk_count"] == 0
    assert body["p95_ms"] is None
    assert any("no settlement records" in w for w in body["warnings"])

    # report for an empty run must render, not 500
    report = client.get(
        f"/api/v1/reconciliations/{body['run_id']}/report").json()
    assert report["discrepancies"]["items"] == []
    assert report["discrepancies"]["total"] == 0
    assert report["summary"]["counts_by_type"] == {}


def test_unknown_batch_rejected(client):
    resp = client.post("/api/v1/reconciliations/run",
                       json={"batch_id": "NO-SUCH-BATCH"})
    assert_error(resp, 404, "BATCH_NOT_FOUND")


def test_inline_records_require_batch_id(client):
    resp = client.post("/api/v1/reconciliations/run", json={
        "records": [{"settlement_id": "S1", "claim_id": "C1",
                     "amount_paid": "10.00",
                     "settled_at": "2026-12-07T10:00:00"}]})
    assert_error(resp, 422, "BATCH_ID_REQUIRED")


def test_inline_records_run(client, db_session):
    make_policy(db_session)
    make_claim(db_session, claim_id="CLM-INLINE", amount_claimed="500.00",
               status="APPROVED", load_notes="")
    make_claim(db_session, claim_id="CLM-INLINE2", amount_claimed="800.00",
               status="APPROVED", load_notes="")
    make_claim(db_session, claim_id="CLM-INLINE-MISSING",
               amount_claimed="600.00", status="APPROVED", load_notes="")

    resp = client.post("/api/v1/reconciliations/run", json={
        "batch_id": "INLINE-1",
        "triggered_by": "unit-test",
        "records": [
            {"settlement_id": "S-OK", "claim_id": "CLM-INLINE",
             "amount_paid": 500.00,          # JSON number stays exact
             "settled_at": "2026-03-10T10:00:00"},
            {"settlement_id": "S-DRIFT", "claim_id": "CLM-INLINE2",
             "amount_paid": "800.03",        # 3 paisa drift -> ROUNDING_DRIFT
             "settled_at": "2026-03-11T10:00:00"},
        ],
    })
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["total_records"] == 2
    assert body["discrepancy_counts"] == {"ROUNDING_DRIFT": 1}
    assert body["matched_records"] == 1, body["discrepancy_counts"]
    assert body["mismatched_records"] == 1, body["discrepancy_counts"]


def test_inline_record_with_three_decimals_rejected(client):
    resp = client.post("/api/v1/reconciliations/run", json={
        "batch_id": "INLINE-BAD",
        "records": [{"settlement_id": "S1", "claim_id": "C1",
                     "amount_paid": "10.005",
                     "settled_at": "2026-12-07T10:00:00"}],
    })
    assert_error(resp, 422, "VALIDATION_ERROR")


def test_invalid_discrepancy_type_filter_rejected(client, db_session):
    run = client.post("/api/v1/reconciliations/run", json={}).json()
    resp = client.get(
        f"/api/v1/reconciliations/{run['run_id']}/report",
        params={"discrepancy_type": "MADE_UP_TYPE"})
    assert_error(resp, 422, "INVALID_DISCREPANCY_TYPE")


def test_unknown_run_report_404(client):
    assert_error(client.get("/api/v1/reconciliations/RUN-NOPE/report"), 404,
                 "RUN_NOT_FOUND")


def test_unknown_run_summary_404(client):
    assert_error(client.post("/api/v1/reconciliations/RUN-NOPE/summary"), 404,
                 "RUN_NOT_FOUND")


def test_csv_upload_with_wrong_header_rejected(client):
    resp = client.post(
        "/api/v1/reconciliations/upload",
        files={"file": ("bad.csv", b"foo,bar\n1,2\n", "text/csv")},
    )
    assert_error(resp, 422, "INVALID_CSV")


def test_csv_upload_with_empty_header_rejected(client):
    resp = client.post(
        "/api/v1/reconciliations/upload",
        files={"file": ("empty.csv", b"", "text/csv")},
    )
    assert_error(resp, 422, "INVALID_CSV")


def test_double_run_is_independent(client, db_session):
    """Two runs over the same batch each get their own discrepancy rows."""
    from app.services.staging import stage_records

    make_policy(db_session)
    make_claim(db_session, claim_id="CLM-2X", amount_claimed="1000.00",
               status="APPROVED", load_notes="")
    stage_records(db_session, [
        {"settlement_id": "S-2X-1", "claim_id": "CLM-2X", "batch_id": "B2X",
         "amount_paid": "900.00", "settled_at": "2026-03-10T10:00:00"},
    ], "B2X")

    first = client.post("/api/v1/reconciliations/run",
                        json={"batch_id": "B2X"}).json()
    second = client.post("/api/v1/reconciliations/run",
                         json={"batch_id": "B2X"}).json()

    assert first["run_id"] != second["run_id"]
    assert first["discrepancy_counts"] == second["discrepancy_counts"]
    assert first["discrepancy_counts"]["AMOUNT_MISMATCH"] == 1

    # rows are per-run, not shared
    from sqlalchemy import func, select
    from app.models import ReconciliationDiscrepancy
    total = db_session.execute(
        select(func.count()).select_from(ReconciliationDiscrepancy)
    ).scalar_one()
    assert total == 2  # one discrepancy row per run


def test_health_endpoint(client):
    resp = client.get("/api/v1/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"
    assert resp.headers.get("X-Request-ID")
