"""Strict validation + staging for incoming settlement records.

This is the platform's OWN ingestion path (API upload / CSV loader), so it is
deliberately strict, unlike the legacy claims ETL:

  * amounts must be plain decimals with at most 2 dp - never silently rounded,
    never float-parsed;
  * dates must be real ISO dates - "31/02/2026" is rejected, not coerced;
  * required fields missing  -> row is staged as INVALID with the reason.

Invalid rows stay in settlement_records (raw columns preserved) and become
INVALID_RECORD discrepancies at reconciliation time instead of poisoning the
money math.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Mapping, Optional

from sqlalchemy import text
from sqlalchemy.orm import Session

# Plain decimal: optional sign, up to 16 integer digits, 0-2 decimal places.
AMOUNT_RE = re.compile(r"^-?\d{1,16}(\.\d{1,2})?$")
MAX_TEXT_LEN = 128

ISO_DATE_FORMATS = ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d")


@dataclass
class StagedRecord:
    settlement_id: str = ""
    claim_id: Optional[str] = None
    batch_id: str = ""
    amount_paid: Optional[Decimal] = None
    settled_at: Optional[datetime] = None
    payment_ref: Optional[str] = None
    raw_amount: Optional[str] = None
    raw_settled_at: Optional[str] = None
    load_status: str = "VALID"
    load_error: Optional[str] = None
    errors: list[str] = field(default_factory=list)

    @property
    def is_valid(self) -> bool:
        return self.load_status == "VALID"


def _clean(value: Any) -> Optional[str]:
    if value is None:
        return None
    text_value = str(value).strip()
    return text_value or None


def parse_amount(raw: Any) -> tuple[Optional[Decimal], Optional[str]]:
    """Strict amount parse. Returns (value, error)."""
    s = _clean(raw)
    if s is None:
        return None, "amount_paid is required"
    if not AMOUNT_RE.match(s):
        return None, f"amount_paid is not a valid decimal amount: {s!r}"
    try:
        return Decimal(s), None
    except InvalidOperation:  # pragma: no cover - regex already guards this
        return None, f"amount_paid could not be parsed: {s!r}"


def parse_timestamp(raw: Any) -> tuple[Optional[datetime], Optional[str]]:
    """Strict timestamp parse. Returns (value, error)."""
    s = _clean(raw)
    if s is None:
        return None, "settled_at is required"
    candidate = s[:-1] + "+00:00" if s.endswith("Z") else s
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        parsed = None
    if parsed is None:
        for fmt in ISO_DATE_FORMATS:
            try:
                parsed = datetime.strptime(s, fmt)
                break
            except ValueError:
                continue
    if parsed is None:
        return None, f"settled_at is not a valid ISO timestamp: {s!r}"
    if parsed.year < 1900 or parsed.year > 2100:
        return None, f"settled_at out of range: {s!r}"
    if parsed.time() == datetime.min.time() and len(s) == 10:
        return parsed, None  # plain date, midnight
    return parsed, None


def validate_record(raw: Mapping[str, Any], default_batch_id: str) -> StagedRecord:
    """Validate one raw settlement row (dict from JSON or CSV)."""
    record = StagedRecord()
    errors: list[str] = []

    record.settlement_id = _clean(raw.get("settlement_id")) or ""
    if not record.settlement_id:
        errors.append("settlement_id is required")
    elif len(record.settlement_id) > MAX_TEXT_LEN:
        errors.append("settlement_id too long")

    record.claim_id = _clean(raw.get("claim_id"))
    if not record.claim_id:
        errors.append("claim_id is required")

    record.batch_id = _clean(raw.get("batch_id")) or default_batch_id
    if not record.batch_id:
        errors.append("batch_id is required")

    record.payment_ref = _clean(raw.get("payment_ref"))
    if record.payment_ref and len(record.payment_ref) > MAX_TEXT_LEN:
        record.payment_ref = record.payment_ref[:MAX_TEXT_LEN]

    record.raw_amount = _clean(raw.get("amount_paid"))
    amount, amount_err = parse_amount(record.raw_amount)
    record.amount_paid = amount
    if amount_err:
        errors.append(amount_err)

    record.raw_settled_at = _clean(raw.get("settled_at"))
    settled_at, date_err = parse_timestamp(record.raw_settled_at)
    record.settled_at = settled_at
    if date_err:
        errors.append(date_err)

    if errors:
        record.load_status = "INVALID"
        record.load_error = "; ".join(errors)
        record.errors = errors
    return record


def stage_records(session: Session, records: Iterable[Mapping[str, Any]],
                  batch_id: str, chunk_size: int = 1000) -> dict[str, Any]:
    """Validate raw records and upsert them into settlement_records.

    Re-uploading the same (batch_id, settlement_id) replaces the previous row,
    so staging is idempotent.
    """
    staged = [validate_record(r, batch_id) for r in records]

    insert_sql = text("""
        INSERT INTO settlement_records
            (settlement_id, claim_id, batch_id, amount_paid, settled_at,
             payment_ref, raw_amount, raw_settled_at, load_status, load_error)
        VALUES
            (:settlement_id, :claim_id, :batch_id, :amount_paid, :settled_at,
             :payment_ref, :raw_amount, :raw_settled_at, :load_status, :load_error)
        ON CONFLICT (batch_id, settlement_id) DO UPDATE SET
            claim_id       = EXCLUDED.claim_id,
            amount_paid    = EXCLUDED.amount_paid,
            settled_at     = EXCLUDED.settled_at,
            payment_ref    = EXCLUDED.payment_ref,
            raw_amount     = EXCLUDED.raw_amount,
            raw_settled_at = EXCLUDED.raw_settled_at,
            load_status    = EXCLUDED.load_status,
            load_error     = EXCLUDED.load_error,
            loaded_at      = now()
    """)

    params: list[dict[str, Any]] = []
    for i, r in enumerate(staged):
        settlement_id = r.settlement_id or f"__INVALID_ROW_{i}"
        params.append({
            "settlement_id": settlement_id,
            "claim_id": r.claim_id,
            "batch_id": r.batch_id,
            "amount_paid": r.amount_paid,
            "settled_at": r.settled_at,
            "payment_ref": r.payment_ref,
            "raw_amount": r.raw_amount,
            "raw_settled_at": r.raw_settled_at,
            "load_status": r.load_status,
            "load_error": r.load_error,
        })

    # Which keys already exist in this batch? (executemany cannot fetch
    # RETURNING rows, so insert-vs-update is derived from a pre-read.)
    batch_keys = {r["batch_id"] for r in params}
    existing: set[tuple[str, str]] = set()
    for b in batch_keys:
        rows = session.execute(
            text("SELECT batch_id, settlement_id FROM settlement_records "
                 "WHERE batch_id = :b"),
            {"b": b}).mappings().all()
        existing.update((row["batch_id"], row["settlement_id"]) for row in rows)

    for start in range(0, len(params), chunk_size):
        session.execute(insert_sql, params[start:start + chunk_size])

    inserted = sum(1 for p in params
                   if (p["batch_id"], p["settlement_id"]) not in existing)
    updated = len(params) - inserted
    invalid = sum(1 for r in staged if not r.is_valid)

    session.commit()
    return {
        "batch_id": batch_keys.pop() if len(batch_keys) == 1 else batch_id,
        "total": len(staged),
        "inserted": inserted,
        "updated": updated,
        "valid": len(staged) - invalid,
        "invalid": invalid,
    }
