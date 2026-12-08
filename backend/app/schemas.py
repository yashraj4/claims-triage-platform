"""Pydantic request/response schemas.

Money fields accept either a JSON string ("12450.05") or a JSON number; both
are normalized through Decimal and then strictly checked (max 18 digits,
exactly <= 2 decimal places) - values are never silently rounded.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal, Optional, Union

from pydantic import BaseModel, Field, field_validator

ClaimStatus = Literal["SUBMITTED", "VALIDATED", "UNDER_REVIEW", "APPROVED", "REJECTED"]
CheckOutcome = Literal["PASS", "FLAG", "FAIL", "SKIP"]

MONEY_KWARGS = dict(max_digits=18, decimal_places=2)


def _to_decimal(value: Any) -> Any:
    """Normalize JSON numbers/strings to Decimal without float artifacts."""
    if value is None or value == "":
        return None
    if isinstance(value, str):
        return Decimal(value.strip())
    if isinstance(value, bool):
        raise ValueError("boolean is not a valid amount")
    if isinstance(value, (int, float)):
        # str(float) is the shortest round-trip repr - safe for JSON numbers.
        return Decimal(str(value))
    return value


class MoneyMixin:
    @classmethod
    def _money(cls, value: Any) -> Any:
        return _to_decimal(value)


# --------------------------------------------------------------------------- #
# Claims
# --------------------------------------------------------------------------- #

class ClaimCreate(BaseModel):
    claim_id: Optional[str] = Field(
        default=None, min_length=4, max_length=40, pattern=r"^CLM-[A-Z0-9-]+$")
    policy_id: Optional[str] = Field(default=None, max_length=64)
    claimant_ref: Optional[str] = Field(default=None, max_length=64)
    amount_claimed: Optional[Decimal] = Field(default=None, ge=0, **MONEY_KWARGS)
    currency: Literal["INR"] = "INR"
    loss_date: Optional[date] = None
    submitted_at: Optional[datetime] = None
    status: ClaimStatus = "SUBMITTED"
    source: str = Field(default="API", max_length=32)
    idempotency_key: Optional[str] = Field(default=None, min_length=8, max_length=128)

    @field_validator("amount_claimed", mode="before")
    @classmethod
    def _amount(cls, v: Any) -> Any:
        return _to_decimal(v)


class ClaimOut(BaseModel):
    claim_id: str
    policy_id: Optional[str] = None
    claimant_ref: str
    amount_claimed: Optional[Decimal] = None
    currency: str = "INR"
    loss_date: Optional[date] = None
    submitted_at: datetime
    status: str
    source: str
    load_notes: str = ""
    last_triage: Optional[dict[str, Any]] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class ClaimCreatedOut(ClaimOut):
    idempotent_replay: bool = False


class ClaimEventOut(BaseModel):
    event_id: str
    claim_id: str
    from_status: Optional[str] = None
    to_status: str
    occurred_at: datetime
    actor: str
    note: str
    valid: bool = True


class ClaimDetailOut(ClaimOut):
    events: list[ClaimEventOut] = Field(default_factory=list)


class ClaimListOut(BaseModel):
    items: list[ClaimOut]
    total: int
    page: int
    limit: int
    statuses: list[str] = Field(default_factory=list)


class CheckOut(BaseModel):
    code: str
    outcome: CheckOutcome
    message: str
    evidence: dict[str, Any] = Field(default_factory=dict)


class TriageOut(BaseModel):
    claim_id: str
    status_before: str
    status_after: str
    changed: bool
    decision: str
    estimated_payable: Optional[str] = None
    executed_at: str
    checks: list[CheckOut]


# --------------------------------------------------------------------------- #
# Reconciliation
# --------------------------------------------------------------------------- #

class SettlementRecordIn(BaseModel):
    settlement_id: str = Field(min_length=1, max_length=128)
    claim_id: str = Field(min_length=1, max_length=128)
    batch_id: Optional[str] = Field(default=None, max_length=128)
    amount_paid: Decimal = Field(**MONEY_KWARGS)
    settled_at: datetime
    payment_ref: Optional[str] = Field(default=None, max_length=128)

    @field_validator("amount_paid", mode="before")
    @classmethod
    def _amount(cls, v: Any) -> Any:
        normalized = _to_decimal(v)
        if normalized is None:
            raise ValueError("amount_paid is required")
        return normalized


class ReconciliationRunIn(BaseModel):
    batch_id: Optional[str] = Field(default=None, max_length=128)
    triggered_by: str = Field(default="api", max_length=64)
    records: Optional[list[SettlementRecordIn]] = None


class ReconciliationRunOut(BaseModel):
    run_id: str
    batch_id: Optional[str] = None
    status: str
    duration_ms: Optional[int] = None
    total_records: int = 0
    matched_records: int = 0
    mismatched_records: int = 0
    duplicate_claim_ids: int = 0
    amount_discrepancies: int = 0
    discrepancy_counts: dict[str, int] = Field(default_factory=dict)
    p50_ms: Optional[int] = None
    p95_ms: Optional[int] = None
    p99_ms: Optional[int] = None
    chunk_count: int = 0
    chunk_size: int = 0
    phase_timings_ms: Optional[dict[str, Any]] = None
    warnings: list[str] = Field(default_factory=list)


class UploadOut(BaseModel):
    batch_id: str
    total: int
    inserted: int
    updated: int
    valid: int
    invalid: int
    run: Optional[ReconciliationRunOut] = None


class DiscrepancyOut(BaseModel):
    id: int
    record_kind: str
    settlement_id: Optional[str] = None
    claim_id: Optional[str] = None
    batch_id: Optional[str] = None
    discrepancy_type: str
    expected_amount: Optional[str] = None
    actual_amount: Optional[str] = None
    delta: Optional[str] = None
    detail: dict[str, Any] = Field(default_factory=dict)
    created_at: Optional[str] = None


class ReportOut(BaseModel):
    run: dict[str, Any]
    summary: dict[str, Any]
    discrepancies: dict[str, Any]


class SummaryOut(BaseModel):
    run_id: str
    source: str
    model: Optional[str] = None
    summary_text: str
    word_count: int
    generated_at: str
    warnings: list[str] = Field(default_factory=list)
    input_payload: Optional[dict[str, Any]] = None
