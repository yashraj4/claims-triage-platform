"""Deterministic triage rule tests (service layer, real database)."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.models import ClaimEvent
from app.services.triage import run_triage
from helpers import make_claim, make_policy


def codes(result):
    return {c.code: c.outcome for c in result.checks}


def test_clean_claim_validates_with_payable_math(db_session):
    make_policy(db_session, coverage_limit="100000.00", deductible="5000.00")
    claim = make_claim(db_session, amount_claimed="30000.00", status="SUBMITTED")

    result = run_triage(db_session, claim)

    assert result.decision == "VALIDATED"
    assert result.status_after == "VALIDATED"
    assert result.changed is True
    # min(30000, 100000) - 5000 deductible
    assert result.estimated_payable == Decimal("25000.00")
    assert all(c.outcome in ("PASS", "SKIP") for c in result.checks)


def test_amount_equal_to_limit_passes_exactly(db_session):
    make_policy(db_session, coverage_limit="100000.00")
    claim = make_claim(db_session, amount_claimed="100000.00")
    result = run_triage(db_session, claim)
    assert codes(result)["COVERAGE_LIMIT"] == "PASS"
    assert result.decision == "VALIDATED"


def test_amount_one_paisa_over_limit_is_flagged(db_session):
    make_policy(db_session, coverage_limit="100000.00")
    claim = make_claim(db_session, amount_claimed="100000.01")
    result = run_triage(db_session, claim)
    assert codes(result)["COVERAGE_LIMIT"] == "FLAG"
    assert result.decision == "UNDER_REVIEW"
    assert result.status_after == "UNDER_REVIEW"
    # payout capped at the limit even when flagged
    assert result.estimated_payable == Decimal("100000.00")


def test_expired_policy_rejects_claim(db_session):
    make_policy(db_session, status="EXPIRED",
                effective_date=date(2026, 1, 1), expiry_date=date(2026, 12, 31))
    claim = make_claim(db_session, loss_date=date(2026, 6, 1))
    result = run_triage(db_session, claim)
    assert codes(result)["POLICY_ACTIVE_AT_LOSS"] == "FAIL"
    assert result.decision == "REJECTED"
    assert result.status_after == "REJECTED"


def test_loss_before_coverage_window_rejects(db_session):
    make_policy(db_session, effective_date=date(2026, 6, 1),
                expiry_date=date(2027, 5, 31))
    claim = make_claim(db_session, loss_date=date(2026, 3, 1))
    result = run_triage(db_session, claim)
    assert codes(result)["POLICY_ACTIVE_AT_LOSS"] == "FAIL"
    assert result.decision == "REJECTED"


def test_zero_amount_rejects(db_session):
    make_policy(db_session)
    claim = make_claim(db_session, amount_claimed="0.00")
    result = run_triage(db_session, claim)
    assert codes(result)["AMOUNT_VALID"] == "FAIL"
    assert result.decision == "REJECTED"
    assert result.estimated_payable is None


def test_negative_amount_rejects(db_session):
    make_policy(db_session)
    claim = make_claim(db_session, amount_claimed="-10.00")
    result = run_triage(db_session, claim)
    assert codes(result)["AMOUNT_VALID"] == "FAIL"
    assert result.decision == "REJECTED"


def test_missing_amount_holds_for_review(db_session):
    make_policy(db_session)
    claim = make_claim(db_session, amount_claimed=None)
    result = run_triage(db_session, claim)
    assert codes(result)["AMOUNT_VALID"] == "FLAG"
    assert codes(result)["COVERAGE_LIMIT"] == "SKIP"
    assert result.decision == "UNDER_REVIEW"


def test_absurd_amount_flagged_by_sanity_cap(db_session):
    make_policy(db_session, coverage_limit="10000000.00")
    claim = make_claim(db_session, amount_claimed="999999999.99")
    result = run_triage(db_session, claim)
    assert codes(result)["AMOUNT_VALID"] == "FLAG"
    assert codes(result)["COVERAGE_LIMIT"] == "FLAG"
    assert result.decision == "UNDER_REVIEW"


def test_duplicate_claim_detected(db_session):
    make_policy(db_session)
    make_claim(db_session, claim_id="CLM-ORIG", amount_claimed="5000.00",
               loss_date=date(2026, 3, 1))
    twin = make_claim(db_session, claim_id="CLM-TWIN", amount_claimed="5000.00",
                      loss_date=date(2026, 3, 1))
    result = run_triage(db_session, twin)
    assert codes(result)["DUPLICATE_CLAIM"] == "FLAG"
    dup = next(c for c in result.checks if c.code == "DUPLICATE_CLAIM")
    assert dup.evidence["matching_claim_ids"] == ["CLM-ORIG"]
    assert result.decision == "UNDER_REVIEW"


def test_duplicate_within_one_paisa_detected(db_session):
    make_policy(db_session)
    make_claim(db_session, claim_id="CLM-A1", amount_claimed="5000.00",
               loss_date=date(2026, 3, 1))
    other = make_claim(db_session, claim_id="CLM-A2", amount_claimed="5000.01",
                       loss_date=date(2026, 3, 1))
    result = run_triage(db_session, other)
    assert codes(result)["DUPLICATE_CLAIM"] == "FLAG"


def test_late_filing_flagged(db_session):
    make_policy(db_session, filing_window_days=365,
                effective_date=date(2024, 1, 1), expiry_date=date(2026, 12, 31))
    claim = make_claim(db_session,
                       loss_date=date(2025, 1, 1),
                       submitted_at=datetime(2026, 6, 1, 9, 0, 0))
    result = run_triage(db_session, claim)
    assert codes(result)["FILING_WINDOW"] == "FLAG"
    assert codes(result)["POLICY_ACTIVE_AT_LOSS"] == "PASS"
    assert result.decision == "UNDER_REVIEW"


def test_future_loss_date_flagged(db_session):
    make_policy(db_session)
    claim = make_claim(db_session,
                       loss_date=date(2026, 11, 1),
                       submitted_at=datetime(2026, 3, 5, 10, 0, 0))
    result = run_triage(db_session, claim)
    assert codes(result)["LOSS_DATE_VALID"] == "FLAG"
    assert result.decision == "UNDER_REVIEW"


def test_missing_policy_id_rejects(db_session):
    # policy_id is NULL (legacy feed row) -> eligibility cannot be verified
    claim = make_claim(db_session, policy_id=None)
    result = run_triage(db_session, claim)
    assert codes(result)["POLICY_MISSING"] == "FAIL"
    assert result.decision == "REJECTED"


def test_load_notes_flag_data_quality(db_session):
    make_policy(db_session)
    claim = make_claim(db_session,
                       load_notes='["loss_date malformed in source feed"]')
    result = run_triage(db_session, claim)
    assert codes(result)["INTAKE_DATA_QUALITY"] == "FLAG"
    assert result.decision == "UNDER_REVIEW"


def test_under_review_claim_is_never_downgraded(db_session):
    make_policy(db_session)
    claim = make_claim(db_session, status="UNDER_REVIEW")
    result = run_triage(db_session, claim)
    assert result.decision == "VALIDATED"
    assert result.status_after == "UNDER_REVIEW"  # no back transition
    assert result.changed is False


def test_triage_result_is_json_serializable(db_session):
    import json

    make_policy(db_session, coverage_limit="100000.00", deductible="250.00")
    claim = make_claim(db_session, amount_claimed="50000.00")
    result = run_triage(db_session, claim)
    payload = result.to_json()
    json.dumps(payload)  # must not raise (Decimals -> strings)
    assert payload["estimated_payable"] == "49750.00"
    assert isinstance(payload["checks"], list)
    assert payload["checks"][0]["outcome"] in ("PASS", "FLAG", "FAIL", "SKIP")


def test_all_checks_run_even_after_failure(db_session):
    # never short-circuit: a FAIL must not hide later FLAG evidence
    make_policy(db_session, status="CANCELLED")
    claim = make_claim(db_session, amount_claimed=None, policy_id="POL-T1")
    result = run_triage(db_session, claim)
    seen = codes(result)
    assert seen["POLICY_ACTIVE_AT_LOSS"] == "FAIL"
    assert seen["AMOUNT_VALID"] == "FLAG"          # still evaluated
    assert seen["DUPLICATE_CLAIM"] == "SKIP"
    assert seen["INTAKE_DATA_QUALITY"] == "PASS"
    assert result.decision == "REJECTED"
