"""SQLAlchemy ORM models.

Money columns map to Python Decimal (NUMERIC -> Decimal via psycopg2).
The reconciliation hot path uses explicit SQL instead of these models; the
models cover intake/queue reads and writes.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

MONEY = Numeric(18, 2)


class Base(DeclarativeBase):
    pass


class Policy(Base):
    __tablename__ = "policies"

    policy_id: Mapped[str] = mapped_column(Text, primary_key=True)
    policyholder_name: Mapped[str] = mapped_column(Text, nullable=False)
    line_of_business: Mapped[str] = mapped_column(Text, nullable=False)
    coverage_limit: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    deductible: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=0)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    effective_date: Mapped[date] = mapped_column(Date, nullable=False)
    expiry_date: Mapped[date] = mapped_column(Date, nullable=False)
    filing_window_days: Mapped[int] = mapped_column(Integer, nullable=False, default=365)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"))


class Claim(Base):
    __tablename__ = "claims"

    claim_id: Mapped[str] = mapped_column(Text, primary_key=True)
    policy_id: Mapped[Optional[str]] = mapped_column(Text, ForeignKey("policies.policy_id"))
    claimant_ref: Mapped[str] = mapped_column(Text, nullable=False)
    amount_claimed: Mapped[Optional[Decimal]] = mapped_column(MONEY)
    currency: Mapped[str] = mapped_column(Text, nullable=False, default="INR")
    loss_date: Mapped[Optional[date]] = mapped_column(Date)
    submitted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="SUBMITTED")
    source: Mapped[str] = mapped_column(Text, nullable=False, default="API")
    idempotency_key: Mapped[Optional[str]] = mapped_column(Text)
    request_hash: Mapped[Optional[str]] = mapped_column(Text)
    load_notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    last_triage: Mapped[Optional[dict[str, Any]]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"))


class ClaimEvent(Base):
    __tablename__ = "claim_events"

    event_id: Mapped[str] = mapped_column(Text, primary_key=True)
    claim_id: Mapped[str] = mapped_column(Text, ForeignKey("claims.claim_id", ondelete="CASCADE"))
    from_status: Mapped[Optional[str]] = mapped_column(Text)
    to_status: Mapped[str] = mapped_column(Text, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    actor: Mapped[str] = mapped_column(Text, nullable=False, default="system")
    note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    valid: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"))


class SettlementRecord(Base):
    __tablename__ = "settlement_records"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    settlement_id: Mapped[str] = mapped_column(Text, nullable=False)
    claim_id: Mapped[Optional[str]] = mapped_column(Text)
    batch_id: Mapped[str] = mapped_column(Text, nullable=False)
    amount_paid: Mapped[Optional[Decimal]] = mapped_column(MONEY)
    settled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    payment_ref: Mapped[Optional[str]] = mapped_column(Text)
    raw_amount: Mapped[Optional[str]] = mapped_column(Text)
    raw_settled_at: Mapped[Optional[str]] = mapped_column(Text)
    load_status: Mapped[str] = mapped_column(Text, nullable=False, default="VALID")
    load_error: Mapped[Optional[str]] = mapped_column(Text)
    loaded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"))


class ReconciliationRun(Base):
    __tablename__ = "reconciliation_runs"

    run_id: Mapped[str] = mapped_column(Text, primary_key=True)
    batch_id: Mapped[Optional[str]] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="RUNNING")
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"))
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    duration_ms: Mapped[Optional[int]] = mapped_column(Integer)
    total_records: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    matched_records: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    mismatched_records: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    duplicate_claim_ids: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    amount_discrepancies: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    chunk_latencies_ms: Mapped[Optional[list[Any]]] = mapped_column(JSONB)
    p50_ms: Mapped[Optional[int]] = mapped_column(Integer)
    p95_ms: Mapped[Optional[int]] = mapped_column(Integer)
    p99_ms: Mapped[Optional[int]] = mapped_column(Integer)
    phase_timings_ms: Mapped[Optional[dict[str, Any]]] = mapped_column(JSONB)
    triggered_by: Mapped[str] = mapped_column(Text, nullable=False, default="api")
    error: Mapped[Optional[str]] = mapped_column(Text)


class ReconciliationDiscrepancy(Base):
    __tablename__ = "reconciliation_discrepancies"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(
        Text, ForeignKey("reconciliation_runs.run_id", ondelete="CASCADE"))
    record_kind: Mapped[str] = mapped_column(Text, nullable=False, default="SETTLEMENT")
    settlement_id: Mapped[Optional[str]] = mapped_column(Text)
    claim_id: Mapped[Optional[str]] = mapped_column(Text)
    batch_id: Mapped[Optional[str]] = mapped_column(Text)
    discrepancy_type: Mapped[str] = mapped_column(Text, nullable=False)
    expected_amount: Mapped[Optional[Decimal]] = mapped_column(MONEY)
    actual_amount: Mapped[Optional[Decimal]] = mapped_column(MONEY)
    delta: Mapped[Optional[Decimal]] = mapped_column(MONEY)
    detail: Mapped[Optional[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"))
