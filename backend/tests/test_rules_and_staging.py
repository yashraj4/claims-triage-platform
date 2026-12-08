"""Pure unit tests: transition rules, row classification, percentiles,
staging validation. No database required."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from app.services.reconciliation import (
    AMOUNT_MISMATCH,
    DUPLICATE_SETTLEMENT,
    INVALID_RECORD,
    LATE_SETTLEMENT,
    MISSING_CLAIM,
    NEGATIVE_AMOUNT,
    POLICY_INACTIVE,
    ROUNDING_DRIFT,
    classify_settlement_row,
    percentile,
)
from app.services.rules import can_transition, validate_transition
from app.services.staging import parse_amount, parse_timestamp, validate_record

SLA_DAYS = 30
TOLERANCE = Decimal("0.05")


def classify(row):
    return classify_settlement_row(row, sla_days=SLA_DAYS, tolerance=TOLERANCE)


def base_row(**overrides):
    row = {
        "id": 1,
        "settlement_id": "STL-1",
        "claim_id": "CLM-1",
        "batch_id": "B1",
        "amount_paid": Decimal("1000.00"),
        "settled_at": datetime(2026, 3, 10, 10, 0, 0),
        "load_status": "VALID",
        "load_error": None,
        "raw_amount": "1000.00",
        "raw_settled_at": "2026-03-10T10:00:00",
        "existing_claim_id": "CLM-1",
        "amount_claimed": Decimal("1000.00"),
        "submitted_at": datetime(2026, 3, 5, 10, 0, 0),
        "loss_date": date(2026, 3, 1),
        "policy_id": "POL-1",
        "policy_status": "ACTIVE",
        "effective_date": date(2026, 1, 1),
        "expiry_date": date(2026, 12, 31),
        "delta": Decimal("0.00"),
    }
    row.update(overrides)
    return row


# --------------------------------------------------------------------- #
# Status transitions
# --------------------------------------------------------------------- #

@pytest.mark.parametrize("frm,to,ok", [
    (None, "SUBMITTED", True),
    (None, "VALIDATED", False),
    ("SUBMITTED", "VALIDATED", True),
    ("SUBMITTED", "APPROVED", False),      # must not skip validation
    ("VALIDATED", "APPROVED", True),
    ("VALIDATED", "SUBMITTED", False),     # no back transition
    ("UNDER_REVIEW", "VALIDATED", False),  # no back transition
    ("UNDER_REVIEW", "REJECTED", True),
    ("APPROVED", "REJECTED", False),       # terminal
    ("REJECTED", "APPROVED", False),       # terminal
    ("WHATEVER", "SUBMITTED", False),      # unknown source status
])
def test_can_transition(frm, to, ok):
    assert can_transition(frm, to) is ok


def test_validate_transition_raises_with_allowed_set():
    with pytest.raises(ValueError) as exc:
        validate_transition("SUBMITTED", "APPROVED")
    msg = str(exc.value)
    assert "SUBMITTED -> APPROVED" in msg
    assert "UNDER_REVIEW" in msg  # tells you what IS allowed


# --------------------------------------------------------------------- #
# Row classification
# --------------------------------------------------------------------- #

def test_clean_row_produces_no_discrepancies():
    assert classify(base_row()) == []


def test_invalid_record_is_flagged_and_excluded_from_money_checks():
    row = base_row(load_status="INVALID",
                   load_error="amount_paid is not a valid decimal amount: 'abc'",
                   amount_paid=None, delta=None,
                   raw_amount="abc", settled_at=None)
    out = classify(row)
    assert [d["discrepancy_type"] for d in out] == [INVALID_RECORD]
    assert "abc" in out[0]["detail"]["error"]
    # even with other defects present, only INVALID_RECORD is emitted
    row["existing_claim_id"] = None
    assert [d["discrepancy_type"] for d in classify(row)] == [INVALID_RECORD]


def test_orphan_settlement_flags_missing_claim_only():
    row = base_row(existing_claim_id=None, delta=Decimal("25.00"))
    out = classify(row)
    assert [d["discrepancy_type"] for d in out] == [MISSING_CLAIM]


def test_rounding_drift_boundary():
    # exactly at tolerance -> drift
    out = classify(base_row(amount_paid=Decimal("1000.05"),
                            delta=Decimal("0.05")))
    assert [d["discrepancy_type"] for d in out] == [ROUNDING_DRIFT]
    out = classify(base_row(amount_paid=Decimal("999.95"),
                            delta=Decimal("-0.05")))
    assert [d["discrepancy_type"] for d in out] == [ROUNDING_DRIFT]
    # one paisa beyond tolerance -> material mismatch
    out = classify(base_row(amount_paid=Decimal("1000.06"),
                            delta=Decimal("0.06")))
    assert [d["discrepancy_type"] for d in out] == [AMOUNT_MISMATCH]


def test_amount_mismatch_carries_exact_decimal_delta():
    out = classify(base_row(amount_paid=Decimal("4800.00"),
                            amount_claimed=Decimal("5000.00"),
                            delta=Decimal("-200.00")))
    assert out[0]["discrepancy_type"] == AMOUNT_MISMATCH
    assert out[0]["expected_amount"] == Decimal("5000.00")
    assert out[0]["actual_amount"] == Decimal("4800.00")
    assert out[0]["delta"] == Decimal("-200.00")


def test_negative_payment_flagged_but_excluded_from_amount_math():
    out = classify(base_row(amount_paid=Decimal("-500.00"),
                            amount_claimed=Decimal("1000.00"),
                            delta=Decimal("-1500.00")))
    types = [d["discrepancy_type"] for d in out]
    assert types == [NEGATIVE_AMOUNT]  # no AMOUNT_MISMATCH alongside


def test_late_settlement_sla_boundary():
    submitted = datetime(2026, 1, 10, 9, 0, 0)
    # exactly SLA days -> on time
    on_time = base_row(submitted_at=submitted,
                       settled_at=submitted + timedelta(days=SLA_DAYS))
    assert classify(on_time) == []
    # one second past SLA -> late
    late = base_row(submitted_at=submitted,
                    settled_at=submitted + timedelta(days=SLA_DAYS,
                                                     seconds=1))
    types = [d["discrepancy_type"] for d in classify(late)]
    assert types == [LATE_SETTLEMENT]
    assert classify(late)[0]["detail"]["days_after_submission"] == 30


def test_policy_inactive_when_status_not_active():
    out = classify(base_row(policy_status="EXPIRED"))
    assert [d["discrepancy_type"] for d in out] == [POLICY_INACTIVE]
    assert "EXPIRED" in out[0]["detail"]["reason"]


def test_policy_inactive_when_loss_outside_window():
    out = classify(base_row(loss_date=date(2025, 6, 1)))  # window starts 2026
    assert [d["discrepancy_type"] for d in out] == [POLICY_INACTIVE]


def test_policy_check_skipped_when_unresolvable():
    # no loss date or no policy reference -> no policy discrepancy, no crash
    assert classify(base_row(loss_date=None)) == []
    assert classify(base_row(policy_id=None)) == []


def test_missing_amount_on_valid_row_skips_amount_math():
    out = classify(base_row(amount_claimed=None, delta=None, amount_paid=None))
    assert out == []


def test_late_and_policy_can_combine():
    out = classify(base_row(policy_status="CANCELLED",
                            submitted_at=datetime(2026, 1, 1),
                            settled_at=datetime(2026, 6, 1)))
    types = sorted(d["discrepancy_type"] for d in out)
    assert types == [LATE_SETTLEMENT, POLICY_INACTIVE]


# --------------------------------------------------------------------- #
# Percentiles (nearest-rank)
# --------------------------------------------------------------------- #

def test_percentiles_nearest_rank():
    samples = list(range(1, 101))  # 1..100
    assert percentile(samples, 50) == 50
    assert percentile(samples, 95) == 95
    assert percentile(samples, 99) == 99
    assert percentile([7], 95) == 7
    assert percentile([], 95) is None
    assert percentile([3, 1, 2], 50) == 2  # sorted internally


# --------------------------------------------------------------------- #
# Staging validation (strict ingestion path)
# --------------------------------------------------------------------- #

def test_valid_record_parses_to_decimal_and_datetime():
    rec = validate_record({
        "settlement_id": "STL-1", "claim_id": "CLM-1",
        "amount_paid": "12450.05", "settled_at": "2026-12-07T10:30:00",
    }, "B1")
    assert rec.is_valid
    assert rec.amount_paid == Decimal("12450.05")
    assert isinstance(rec.amount_paid, Decimal)
    assert rec.settled_at == datetime(2026, 12, 7, 10, 30, 0)
    assert rec.batch_id == "B1"


def test_missing_required_fields_are_invalid_not_dropped():
    rec = validate_record({"settlement_id": "", "amount_paid": "",
                           "settled_at": ""}, "B1")
    assert not rec.is_valid
    assert "settlement_id is required" in rec.load_error
    assert "claim_id is required" in rec.load_error
    assert "amount_paid is required" in rec.load_error
    assert "settled_at is required" in rec.load_error


@pytest.mark.parametrize("bad_amount", ["abc", "12,450.05", "12450.055",
                                        "NaN", "1e5", ""])
def test_malformed_amounts_rejected(bad_amount):
    rec = validate_record({
        "settlement_id": "S", "claim_id": "C",
        "amount_paid": bad_amount, "settled_at": "2026-12-07T10:00:00",
    }, "B")
    assert not rec.is_valid


@pytest.mark.parametrize("bad_date", ["31/02/2026", "not-a-date",
                                      "2026-13-45", "07-12-2026", ""])
def test_malformed_dates_rejected(bad_date):
    rec = validate_record({
        "settlement_id": "S", "claim_id": "C",
        "amount_paid": "100.00", "settled_at": bad_date,
    }, "B")
    assert not rec.is_valid


def test_negative_amount_is_valid_at_staging():
    # reversals flow through to NEGATIVE_AMOUNT classification
    rec = validate_record({
        "settlement_id": "S", "claim_id": "C",
        "amount_paid": "-500.00", "settled_at": "2026-12-07T10:00:00",
    }, "B")
    assert rec.is_valid
    assert rec.amount_paid == Decimal("-500.00")


def test_date_only_timestamp_accepted_as_midnight():
    value, err = parse_timestamp("2026-12-07")
    assert err is None
    assert value == datetime(2026, 12, 7, 0, 0, 0)


def test_parse_amount_never_returns_float():
    value, err = parse_amount("0.10")
    assert err is None
    assert isinstance(value, Decimal)
    assert value == Decimal("0.10")
    assert repr(value) == "Decimal('0.10')"
