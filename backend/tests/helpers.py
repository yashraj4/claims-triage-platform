"""Shared fixtures/helpers for building hand-made test datasets."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.models import Claim, ClaimEvent, Policy


def assert_error(resp, status_code: int, code: str) -> dict:
    """Assert the platform's uniform error envelope."""
    assert resp.status_code == status_code, resp.text
    body = resp.json()
    assert "error" in body, body
    assert body["error"]["code"] == code, body
    assert isinstance(body["error"]["message"], str) and body["error"]["message"]
    assert isinstance(body["error"]["details"], list)
    assert "request_id" in body
    return body

DEFAULT_SUBMITTED = datetime(2026, 3, 5, 10, 0, 0)


def make_policy(session: Session, policy_id: str = "POL-T1", *,
                status: str = "ACTIVE",
                effective_date: date = date(2026, 1, 1),
                expiry_date: date = date(2026, 12, 31),
                coverage_limit: str = "100000.00",
                deductible: str = "0.00",
                filing_window_days: int = 365,
                **overrides: Any) -> Policy:
    policy = Policy(
        policy_id=policy_id,
        policyholder_name=overrides.pop("policyholder_name", "Test Holder"),
        line_of_business=overrides.pop("line_of_business", "MOTOR"),
        coverage_limit=Decimal(coverage_limit),
        deductible=Decimal(deductible),
        status=status,
        effective_date=effective_date,
        expiry_date=expiry_date,
        filing_window_days=filing_window_days,
        **overrides,
    )
    session.add(policy)
    session.commit()
    return policy


def make_claim(session: Session, claim_id: str = "CLM-T1", *,
               policy_id: Optional[str] = "POL-T1",
               amount_claimed: Optional[str] = "10000.00",
               loss_date: Optional[date] = date(2026, 3, 1),
               submitted_at: datetime = DEFAULT_SUBMITTED,
               status: str = "SUBMITTED",
               load_notes: str = "",
               claimant_ref: str = "CUST-TEST0001",
               source: str = "API",
               **overrides: Any) -> Claim:
    claim = Claim(
        claim_id=claim_id,
        policy_id=policy_id,
        claimant_ref=claimant_ref,
        amount_claimed=Decimal(amount_claimed) if amount_claimed is not None else None,
        currency="INR",
        loss_date=loss_date,
        submitted_at=submitted_at,
        status=status,
        source=source,
        load_notes=load_notes,
        **overrides,
    )
    session.add(claim)
    session.commit()
    return claim


def make_event(session: Session, event_id: str, claim_id: str, *,
               from_status: Optional[str], to_status: str,
               occurred_at: datetime = DEFAULT_SUBMITTED,
               valid: bool = True) -> ClaimEvent:
    event = ClaimEvent(
        event_id=event_id, claim_id=claim_id, from_status=from_status,
        to_status=to_status, occurred_at=occurred_at, actor="test",
        note="fixture", valid=valid,
    )
    session.add(event)
    session.commit()
    return event
