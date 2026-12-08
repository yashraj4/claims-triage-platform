"""Claims API contract tests: intake, idempotency, filters, triage endpoint."""

from __future__ import annotations

from datetime import date

from helpers import assert_error, make_claim, make_policy


# --------------------------------------------------------------------- #
# POST /api/v1/claims
# --------------------------------------------------------------------- #

def test_create_claim_returns_201_with_exact_money(client, db_session):
    make_policy(db_session)
    resp = client.post("/api/v1/claims", json={
        "policy_id": "POL-T1",
        "amount_claimed": 12450.05,      # JSON number, must stay exact
        "loss_date": "2026-03-01",
        "status": "SUBMITTED",
        "source": "WEB",
    })
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["amount_claimed"] == "12450.05"   # serialized as a string
    assert body["status"] == "SUBMITTED"
    assert body["claim_id"].startswith("CLM-")
    assert body["idempotent_replay"] is False
    assert body["currency"] == "INR"


def test_create_claim_accepts_money_as_string(client, db_session):
    make_policy(db_session)
    resp = client.post("/api/v1/claims", json={
        "policy_id": "POL-T1", "amount_claimed": "99.10",
        "loss_date": "2026-03-01",
    })
    assert resp.status_code == 201, resp.text
    assert resp.json()["amount_claimed"] == "99.10"


def test_idempotent_replay_returns_same_claim(client, db_session):
    make_policy(db_session)
    payload = {"policy_id": "POL-T1", "amount_claimed": "1000.00",
               "loss_date": "2026-03-01"}
    headers = {"Idempotency-Key": "key-abcdef-123456"}

    first = client.post("/api/v1/claims", json=payload, headers=headers)
    second = client.post("/api/v1/claims", json=payload, headers=headers)

    assert first.status_code == 201
    assert second.status_code == 200
    assert second.json()["claim_id"] == first.json()["claim_id"]
    assert second.json()["idempotent_replay"] is True
    # exactly one row in the database
    from sqlalchemy import func, select
    from app.models import Claim
    count = db_session.execute(
        select(func.count()).select_from(Claim)).scalar_one()
    assert count == 1


def test_idempotency_key_reuse_with_different_payload_conflicts(client, db_session):
    make_policy(db_session)
    headers = {"Idempotency-Key": "key-conflict-0001"}
    first = client.post("/api/v1/claims", json={
        "policy_id": "POL-T1", "amount_claimed": "1000.00"}, headers=headers)
    assert first.status_code == 201

    second = client.post("/api/v1/claims", json={
        "policy_id": "POL-T1", "amount_claimed": "9999.99"}, headers=headers)
    assert_error(second, 409, "IDEMPOTENCY_KEY_CONFLICT")


def test_short_idempotency_key_rejected(client):
    resp = client.post("/api/v1/claims", json={"amount_claimed": "10.00"},
                       headers={"Idempotency-Key": "short"})
    assert_error(resp, 422, "IDEMPOTENCY_KEY_INVALID")


def test_negative_amount_rejected(client):
    resp = client.post("/api/v1/claims", json={"amount_claimed": "-1.00"})
    assert_error(resp, 422, "VALIDATION_ERROR")


def test_three_decimal_places_rejected(client):
    resp = client.post("/api/v1/claims", json={"amount_claimed": "10.005"})
    assert_error(resp, 422, "VALIDATION_ERROR")


def test_unknown_policy_rejected(client):
    resp = client.post("/api/v1/claims", json={"policy_id": "POL-NOPE"})
    assert_error(resp, 422, "POLICY_NOT_FOUND")


def test_duplicate_claim_id_rejected(client, db_session):
    make_policy(db_session)
    make_claim(db_session, claim_id="CLM-DUP-1")
    resp = client.post("/api/v1/claims", json={"claim_id": "CLM-DUP-1"})
    assert_error(resp, 409, "CLAIM_ID_CONFLICT")


def test_invalid_status_literal_rejected(client):
    resp = client.post("/api/v1/claims", json={"status": "PENDING_APPROVAL"})
    assert_error(resp, 422, "VALIDATION_ERROR")


# --------------------------------------------------------------------- #
# GET /api/v1/claims
# --------------------------------------------------------------------- #

def test_list_filters_by_single_status(client, db_session):
    make_policy(db_session)
    make_claim(db_session, claim_id="CLM-S1", status="SUBMITTED")
    make_claim(db_session, claim_id="CLM-S2", status="SUBMITTED")
    make_claim(db_session, claim_id="CLM-A1", status="APPROVED")

    resp = client.get("/api/v1/claims", params={"status": "SUBMITTED"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 2
    assert {i["claim_id"] for i in body["items"]} == {"CLM-S1", "CLM-S2"}
    assert body["statuses"] == ["SUBMITTED"]


def test_list_filters_by_multiple_statuses(client, db_session):
    make_policy(db_session)
    make_claim(db_session, claim_id="CLM-M1", status="SUBMITTED")
    make_claim(db_session, claim_id="CLM-M2", status="REJECTED")
    make_claim(db_session, claim_id="CLM-M3", status="APPROVED")

    resp = client.get("/api/v1/claims", params={"status": "submitted,rejected"})
    body = resp.json()
    assert body["total"] == 2
    assert {i["claim_id"] for i in body["items"]} == {"CLM-M1", "CLM-M2"}


def test_list_rejects_unknown_status_filter(client):
    resp = client.get("/api/v1/claims", params={"status": "BOGUS"})
    assert_error(resp, 422, "INVALID_STATUS_FILTER")


def test_list_search_by_claim_and_policy(client, db_session):
    make_policy(db_session, policy_id="POL-SEARCH")
    make_claim(db_session, claim_id="CLM-SEARCH-1", policy_id="POL-SEARCH")
    make_claim(db_session, claim_id="CLM-OTHER-1", policy_id=None)

    by_claim = client.get("/api/v1/claims", params={"q": "SEARCH"}).json()
    assert by_claim["total"] == 1
    by_policy = client.get("/api/v1/claims", params={"q": "POL-SEARCH"}).json()
    assert by_policy["total"] == 1


def test_pagination_bounds(client):
    assert_error(client.get("/api/v1/claims", params={"limit": 500}), 422,
                 "VALIDATION_ERROR")
    assert_error(client.get("/api/v1/claims", params={"page": 0}), 422,
                 "VALIDATION_ERROR")


def test_empty_list_returns_zero_total_not_error(client):
    body = client.get("/api/v1/claims").json()
    assert body == {"items": [], "total": 0, "page": 1, "limit": 50,
                    "statuses": []}


# --------------------------------------------------------------------- #
# GET /api/v1/claims/{id}
# --------------------------------------------------------------------- #

def test_get_claim_includes_events_and_triage(client, db_session):
    make_policy(db_session)
    make_claim(db_session, claim_id="CLM-DETAIL", status="SUBMITTED")

    created = client.post("/api/v1/claims/CLM-DETAIL/triage")
    assert created.status_code == 200

    resp = client.get("/api/v1/claims/CLM-DETAIL")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "VALIDATED"
    assert body["last_triage"]["decision"] == "VALIDATED"
    check_codes = [c["code"] for c in body["last_triage"]["checks"]]
    assert "COVERAGE_LIMIT" in check_codes and "DUPLICATE_CLAIM" in check_codes
    assert len(body["events"]) >= 1
    assert body["events"][0]["to_status"] == "VALIDATED"


def test_get_missing_claim_404_shape(client):
    assert_error(client.get("/api/v1/claims/CLM-NOPE"), 404, "CLAIM_NOT_FOUND")


# --------------------------------------------------------------------- #
# POST /api/v1/claims/{id}/triage
# --------------------------------------------------------------------- #

def test_triage_transitions_submitted_to_validated(client, db_session):
    make_policy(db_session)
    make_claim(db_session, claim_id="CLM-T-OK", status="SUBMITTED")

    resp = client.post("/api/v1/claims/CLM-T-OK/triage")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status_before"] == "SUBMITTED"
    assert body["status_after"] == "VALIDATED"
    assert body["changed"] is True
    assert body["decision"] == "VALIDATED"
    assert isinstance(body["estimated_payable"], str)


def test_triage_rejects_ineligible_claim(client, db_session):
    make_policy(db_session, status="EXPIRED")
    make_claim(db_session, claim_id="CLM-T-BAD", status="SUBMITTED")

    body = client.post("/api/v1/claims/CLM-T-BAD/triage").json()
    assert body["decision"] == "REJECTED"
    assert body["status_after"] == "REJECTED"


def test_triage_is_repeatable_without_duplicate_events(client, db_session):
    make_policy(db_session)
    make_claim(db_session, claim_id="CLM-T-REP", status="SUBMITTED")

    first = client.post("/api/v1/claims/CLM-T-REP/triage").json()
    second = client.post("/api/v1/claims/CLM-T-REP/triage").json()

    assert first["changed"] is True
    assert second["changed"] is False          # already VALIDATED
    assert second["status_after"] == "VALIDATED"
    detail = client.get("/api/v1/claims/CLM-T-REP").json()
    triage_events = [e for e in detail["events"]
                     if e["actor"] == "triage.engine"]
    assert len(triage_events) == 1             # no duplicate audit rows


def test_triage_on_terminal_claim_conflicts(client, db_session):
    make_policy(db_session)
    make_claim(db_session, claim_id="CLM-T-TERM", status="APPROVED")
    assert_error(client.post("/api/v1/claims/CLM-T-TERM/triage"), 409,
                 "INVALID_STATUS_TRANSITION")

    db_session.rollback()
    make_claim(db_session, claim_id="CLM-T-TERM2", status="REJECTED")
    assert_error(client.post("/api/v1/claims/CLM-T-TERM2/triage"), 409,
                 "INVALID_STATUS_TRANSITION")


def test_triage_missing_claim_404(client):
    assert_error(client.post("/api/v1/claims/CLM-NOPE/triage"), 404,
                 "CLAIM_NOT_FOUND")


def test_get_last_triage_before_run_404(client, db_session):
    make_policy(db_session)
    make_claim(db_session, claim_id="CLM-NO-TRIAGE")
    assert_error(client.get("/api/v1/claims/CLM-NO-TRIAGE/triage"), 404,
                 "TRIAGE_NOT_RUN")
