"""Settlement reconciliation engine.

Design (matches the guardrails in the README):

* Money math is NUMERIC in Postgres and Decimal in Python - never float.
  The per-row query computes `delta = s.amount_paid - cl.amount_claimed` in
  SQL; the pure `classify_settlement_row` function applies the documented
  thresholds to that Decimal delta and is unit-tested directly.
* The run is executed in chunks (configurable, default 10k rows) so we get
  real per-chunk latency samples -> p50/p95/p99 batch-execution metrics.
* Duplicate detection is a single full-scope window query (a pair split
  across chunks must still be detected); every other check is per-row.
* MISSING_SETTLEMENT (approved claim never paid) is claim-level and only
  evaluated for unscoped runs - a single-batch run cannot know which claims
    that batch was supposed to cover.

Discrepancy classification is deterministic; the optional AI summary endpoint
only *reads* what this module wrote.
"""

from __future__ import annotations

import math
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from time import perf_counter
from typing import Any, Mapping, Optional, Sequence

from sqlalchemy import insert, text
from sqlalchemy.orm import Session

from ..config import settings
from ..models import ReconciliationDiscrepancy, ReconciliationRun

# --------------------------------------------------------------------------- #
# Classification constants
# --------------------------------------------------------------------------- #

DUPLICATE_SETTLEMENT = "DUPLICATE_SETTLEMENT"
MISSING_CLAIM = "MISSING_CLAIM"
MISSING_SETTLEMENT = "MISSING_SETTLEMENT"
ROUNDING_DRIFT = "ROUNDING_DRIFT"
AMOUNT_MISMATCH = "AMOUNT_MISMATCH"
LATE_SETTLEMENT = "LATE_SETTLEMENT"
POLICY_INACTIVE = "POLICY_INACTIVE"
NEGATIVE_AMOUNT = "NEGATIVE_AMOUNT"
INVALID_RECORD = "INVALID_RECORD"

DISCREPANCY_TYPES = (
    DUPLICATE_SETTLEMENT, MISSING_CLAIM, MISSING_SETTLEMENT, ROUNDING_DRIFT,
    AMOUNT_MISMATCH, LATE_SETTLEMENT, POLICY_INACTIVE, NEGATIVE_AMOUNT,
    INVALID_RECORD,
)


def money(value: Optional[Decimal]) -> Optional[str]:
    if value is None:
        return None
    return f"{value.quantize(Decimal('0.01'))}"


# --------------------------------------------------------------------------- #
# SQL
# --------------------------------------------------------------------------- #

_SCOPE = "(:batch_id IS NULL OR s.batch_id = :batch_id)"

# Per-chunk row fetch. `delta` is computed by Postgres (NUMERIC arithmetic).
_CHUNK_SELECT = text(f"""
    SELECT s.id,
           s.settlement_id,
           s.claim_id,
           s.batch_id,
           s.amount_paid,
           s.settled_at,
           s.load_status,
           s.load_error,
           s.raw_amount,
           s.raw_settled_at,
           cl.claim_id        AS existing_claim_id,
           cl.amount_claimed,
           cl.submitted_at,
           cl.loss_date,
           cl.policy_id,
           p.status           AS policy_status,
           p.effective_date,
           p.expiry_date,
           CASE WHEN s.amount_paid IS NOT NULL AND cl.amount_claimed IS NOT NULL
                THEN s.amount_paid - cl.amount_claimed
           END AS delta
    FROM settlement_records s
    LEFT JOIN claims cl ON cl.claim_id = s.claim_id
    LEFT JOIN policies p ON p.policy_id = cl.policy_id
    WHERE s.id = ANY(:ids)
    ORDER BY s.id
""")

# Duplicate payments: full scope, one window pass, only extra occurrences.
_DUPLICATE_INSERT = text("""
    WITH ranked AS (
        SELECT settlement_id, claim_id, batch_id,
               ROW_NUMBER() OVER (PARTITION BY claim_id ORDER BY settlement_id) AS rn
        FROM settlement_records
        WHERE load_status = 'VALID'
          AND claim_id IS NOT NULL
          AND (:batch_id IS NULL OR batch_id = :batch_id)
    )
    INSERT INTO reconciliation_discrepancies
        (run_id, record_kind, settlement_id, claim_id, batch_id,
         discrepancy_type, detail)
    SELECT :run_id, 'SETTLEMENT', r.settlement_id, r.claim_id, r.batch_id,
           'DUPLICATE_SETTLEMENT',
           jsonb_build_object('occurrence', r.rn)
    FROM ranked r
    WHERE r.rn > 1
    RETURNING id
""")

# Expected-settlement scan: approved claims with complete, clean core fields
# that have no settlement record anywhere. Unscoped runs only.
_MISSING_SETTLEMENT_INSERT = text(f"""
    INSERT INTO reconciliation_discrepancies
        (run_id, record_kind, claim_id, batch_id, discrepancy_type, detail)
    SELECT :run_id, 'CLAIM', cl.claim_id, NULL, '{MISSING_SETTLEMENT}',
           jsonb_build_object(
               'status', cl.status,
               'amount_claimed', to_char(cl.amount_claimed, 'FM999999999999990.00'),
               'submitted_at', to_char(cl.submitted_at, 'YYYY-MM-DD"T"HH24:MI:SSOF'),
               'reason', 'approved claim with complete core fields has no settlement record')
    FROM claims cl
    WHERE cl.status = 'APPROVED'
      AND cl.amount_claimed IS NOT NULL
      AND cl.amount_claimed > 0
      AND cl.loss_date IS NOT NULL
      AND cl.policy_id IS NOT NULL
      AND (cl.load_notes IS NULL OR cl.load_notes = '')
      AND NOT EXISTS (
          SELECT 1 FROM settlement_records s WHERE s.claim_id = cl.claim_id
      )
      AND :batch_id IS NULL
    RETURNING id
""")

_IDS_SELECT = text(f"""
    SELECT id FROM settlement_records s
    WHERE s.id > :last_id AND {_SCOPE}
    ORDER BY s.id
    LIMIT :chunk_size
""")

_SCOPE_COUNT = text(f"SELECT count(*) FROM settlement_records s WHERE {_SCOPE}")


# --------------------------------------------------------------------------- #
# Pure classification (unit-tested directly)
# --------------------------------------------------------------------------- #

def classify_settlement_row(row: Mapping[str, Any], *, sla_days: int,
                            tolerance: Decimal) -> list[dict[str, Any]]:
    """Return the discrepancy dicts for one settlement row.

    Pure function: takes an already-joined row (SQL computed `delta`) and
    applies deterministic rules. All comparisons are Decimal.
    """
    out: list[dict[str, Any]] = []
    base = {
        "record_kind": "SETTLEMENT",
        "settlement_id": row["settlement_id"],
        "claim_id": row["claim_id"],
        "batch_id": row["batch_id"],
    }

    def add(dtype: str, *, expected=None, actual=None, delta=None,
            detail: Optional[dict[str, Any]] = None) -> None:
        out.append({
            **base,
            "discrepancy_type": dtype,
            "expected_amount": expected,
            "actual_amount": actual,
            "delta": delta,
            "detail": detail or {},
        })

    # 1) staging-invalid rows: flagged, excluded from every money check
    if row["load_status"] != "VALID":
        add(INVALID_RECORD, actual=row["amount_paid"],
            detail={
                "error": row["load_error"],
                "raw_amount": row["raw_amount"],
                "raw_settled_at": row["raw_settled_at"],
            })
        return out

    # 2) orphan settlement - claim does not exist, nothing else is comparable
    if row["claim_id"] and row["existing_claim_id"] is None:
        add(MISSING_CLAIM, actual=row["amount_paid"],
            detail={"reason": "no claim exists with this claim_id"})
        return out

    # From here the row is VALID and references an existing claim.
    amount_paid: Optional[Decimal] = row["amount_paid"]
    amount_claimed: Optional[Decimal] = row["amount_claimed"]

    # 3) negative payment (reversal) - flagged, excluded from amount math
    if amount_paid is not None and amount_paid < 0:
        add(NEGATIVE_AMOUNT, expected=amount_claimed, actual=amount_paid,
            delta=row["delta"],
            detail={"reason": "negative settlement amount (possible reversal)"})

    # 4) amount comparison - only for non-negative payments with both sides
    delta: Optional[Decimal] = row["delta"]
    if (delta is not None and delta != 0
            and (amount_paid is None or amount_paid >= 0)):
        if abs(delta) <= tolerance:
            add(ROUNDING_DRIFT, expected=amount_claimed, actual=amount_paid,
                delta=delta,
                detail={"tolerance": str(tolerance),
                        "reason": "sub-rupee rounding drift within tolerance"})
        else:
            add(AMOUNT_MISMATCH, expected=amount_claimed, actual=amount_paid,
                delta=delta,
                detail={"tolerance": str(tolerance),
                        "reason": "material amount discrepancy"})

    # 5) late settlement (SLA breach)
    settled_at = row["settled_at"]
    submitted_at = row["submitted_at"]
    if settled_at is not None and submitted_at is not None:
        deadline = submitted_at + timedelta(days=sla_days)
        if settled_at > deadline:
            days_late = (settled_at - submitted_at).days
            add(LATE_SETTLEMENT, detail={
                "sla_days": sla_days,
                "days_after_submission": days_late,
                "settled_at": settled_at.isoformat(),
                "submitted_at": submitted_at.isoformat(),
            })

    # 6) policy eligibility at loss date
    loss_date = row["loss_date"]
    policy_id = row["policy_id"]
    if loss_date is not None and policy_id is not None:
        policy_status = row["policy_status"]
        in_window = (
            row["effective_date"] is not None
            and row["expiry_date"] is not None
            and row["effective_date"] <= loss_date <= row["expiry_date"]
        )
        if policy_status is None:
            add(POLICY_INACTIVE, detail={
                "reason": "referenced policy not found",
                "policy_id": policy_id})
        elif policy_status != "ACTIVE":
            add(POLICY_INACTIVE, detail={
                "reason": f"policy status is {policy_status} at reconciliation time",
                "policy_id": policy_id, "policy_status": policy_status})
        elif not in_window:
            add(POLICY_INACTIVE, detail={
                "reason": "loss date outside policy coverage window",
                "policy_id": policy_id,
                "loss_date": loss_date.isoformat(),
                "effective_date": row["effective_date"].isoformat(),
                "expiry_date": row["expiry_date"].isoformat(),
            })

    return out


# --------------------------------------------------------------------------- #
# Percentiles (nearest-rank, deterministic)
# --------------------------------------------------------------------------- #

def percentile(samples: Sequence[int], p: int) -> Optional[int]:
    if not samples:
        return None
    ordered = sorted(samples)
    rank = math.ceil(p / 100 * len(ordered))
    rank = min(max(rank, 1), len(ordered))
    return int(ordered[rank - 1])


# --------------------------------------------------------------------------- #
# Run orchestration
# --------------------------------------------------------------------------- #

def run_reconciliation(session: Session, *, batch_id: Optional[str] = None,
                       triggered_by: str = "api",
                       chunk_size: Optional[int] = None) -> dict[str, Any]:
    chunk_size = chunk_size or settings.reconciliation_chunk_size
    tolerance = Decimal(settings.rounding_tolerance)
    sla_days = settings.settlement_sla_days

    run_id = f"RUN-{uuid.uuid4().hex[:12].upper()}"
    started = datetime.now(timezone.utc)
    t_run_start = perf_counter()
    run = ReconciliationRun(
        run_id=run_id, batch_id=batch_id, status="RUNNING",
        started_at=started, triggered_by=triggered_by,
    )
    session.add(run)
    session.commit()

    phase_ms: dict[str, float] = {}
    chunk_latencies: list[int] = []
    chunk_count = 0
    try:
        # --- phase: duplicate detection (full scope, one pass) -------------
        t = perf_counter()
        dup_rows = session.execute(_DUPLICATE_INSERT, {
            "run_id": run_id, "batch_id": batch_id}).fetchall()
        phase_ms["duplicates"] = (perf_counter() - t) * 1000

        # --- phase: chunked per-row matching --------------------------------
        t = perf_counter()
        last_id = 0
        insert_stmt = insert(ReconciliationDiscrepancy)
        while True:
            ids = session.execute(_IDS_SELECT, {
                "last_id": last_id, "batch_id": batch_id,
                "chunk_size": chunk_size}).scalars().all()
            if not ids:
                break
            t_chunk = perf_counter()
            rows = session.execute(_CHUNK_SELECT, {"ids": ids}).mappings().all()
            discrepancies: list[dict[str, Any]] = []
            for row in rows:
                classified = classify_settlement_row(
                    row, sla_days=sla_days, tolerance=tolerance)
                for d in classified:
                    d["run_id"] = run_id
                    # JSONB-safe details: Decimal -> fixed 2dp string
                    d["detail"] = {
                        k: (money(v) if isinstance(v, Decimal) else v)
                        for k, v in d["detail"].items()
                    }
                discrepancies.extend(classified)
            if discrepancies:
                session.execute(insert_stmt, discrepancies)
            session.commit()
            chunk_latencies.append(
                max(1, int(round((perf_counter() - t_chunk) * 1000))))
            chunk_count += 1
            last_id = ids[-1]
        phase_ms["chunked_match"] = (perf_counter() - t) * 1000

        # --- phase: expected-settlement scan (unscoped runs only) -----------
        t = perf_counter()
        missing_rows = session.execute(_MISSING_SETTLEMENT_INSERT,
                                       {"run_id": run_id, "batch_id": batch_id}).fetchall()
        phase_ms["missing_settlement"] = (perf_counter() - t) * 1000

        # --- phase: summary aggregation -------------------------------------
        t = perf_counter()
        total = session.execute(_SCOPE_COUNT, {"batch_id": batch_id}).scalar_one()
        summary = session.execute(text("""
            SELECT
                count(*) FILTER (WHERE record_kind = 'SETTLEMENT') AS mismatched_settlements,
                count(DISTINCT settlement_id)
                    FILTER (WHERE record_kind = 'SETTLEMENT')      AS mismatched_records,
                count(DISTINCT claim_id)
                    FILTER (WHERE discrepancy_type = :dup)         AS duplicate_claim_ids,
                count(*) FILTER (WHERE discrepancy_type IN (:mismatch, :drift))
                                                          AS amount_discrepancies
            FROM reconciliation_discrepancies
            WHERE run_id = :run_id
        """), {"run_id": run_id, "dup": DUPLICATE_SETTLEMENT,
               "mismatch": AMOUNT_MISMATCH, "drift": ROUNDING_DRIFT}).mappings().one()
        by_type_rows = session.execute(text("""
            SELECT discrepancy_type, count(*) AS n
            FROM reconciliation_discrepancies
            WHERE run_id = :run_id
            GROUP BY discrepancy_type
        """), {"run_id": run_id}).mappings().all()
        phase_ms["summary"] = (perf_counter() - t) * 1000

        by_type = {r["discrepancy_type"]: int(r["n"]) for r in by_type_rows}
        mismatched_records = int(summary["mismatched_records"])
        matched_records = max(0, int(total) - mismatched_records)
        finished = datetime.now(timezone.utc)

        run.status = "COMPLETED"
        run.finished_at = finished
        run.duration_ms = int((finished - started).total_seconds() * 1000)
        run.total_records = int(total)
        run.matched_records = matched_records
        run.mismatched_records = mismatched_records
        run.duplicate_claim_ids = int(summary["duplicate_claim_ids"] or 0)
        run.amount_discrepancies = int(summary["amount_discrepancies"] or 0)
        run.chunk_latencies_ms = chunk_latencies
        run.p50_ms = percentile(chunk_latencies, 50)
        run.p95_ms = percentile(chunk_latencies, 95)
        run.p99_ms = percentile(chunk_latencies, 99)
        phase_ms["total"] = (perf_counter() - t_run_start) * 1000
        run.phase_timings_ms = {k: round(v, 2) for k, v in phase_ms.items()}
        session.commit()
    except Exception as exc:  # noqa: BLE001 - record failure on the run row
        run.status = "FAILED"
        run.finished_at = datetime.now(timezone.utc)
        run.duration_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
        run.error = f"{type(exc).__name__}: {exc}"[:500]
        run.phase_timings_ms = {k: round(v, 2) for k, v in phase_ms.items()}
        session.commit()
        raise

    return {
        "run_id": run_id,
        "batch_id": batch_id,
        "status": "COMPLETED",
        "duration_ms": run.duration_ms,
        "total_records": run.total_records,
        "matched_records": run.matched_records,
        "mismatched_records": run.mismatched_records,
        "duplicate_claim_ids": run.duplicate_claim_ids,
        "amount_discrepancies": run.amount_discrepancies,
        "discrepancy_counts": by_type,
        "p50_ms": run.p50_ms,
        "p95_ms": run.p95_ms,
        "p99_ms": run.p99_ms,
        "chunk_count": chunk_count,
        "chunk_size": chunk_size,
        "phase_timings_ms": run.phase_timings_ms,
        "inserted_missing_settlements": len(missing_rows),
        "inserted_duplicates": len(dup_rows),
    }


# --------------------------------------------------------------------------- #
# Report
# --------------------------------------------------------------------------- #

def get_report(session: Session, run_id: str, *,
               discrepancy_type: Optional[str] = None,
               claim_id: Optional[str] = None,
               batch_id: Optional[str] = None,
               min_abs_delta: Optional[Decimal] = None,
               limit: int = 100, offset: int = 0) -> dict[str, Any]:
    run = session.get(ReconciliationRun, run_id)
    if run is None:
        raise KeyError(run_id)

    filters = ["run_id = :run_id"]
    params: dict[str, Any] = {"run_id": run_id}
    if discrepancy_type:
        filters.append("discrepancy_type = :dtype")
        params["dtype"] = discrepancy_type
    if claim_id:
        filters.append("claim_id = :claim_id")
        params["claim_id"] = claim_id
    if batch_id:
        filters.append("batch_id = :batch_id")
        params["batch_id"] = batch_id
    if min_abs_delta is not None:
        filters.append("abs(delta) >= :min_delta")
        params["min_delta"] = min_abs_delta
    where = " AND ".join(filters)

    total = session.execute(text(
        f"SELECT count(*) FROM reconciliation_discrepancies WHERE {where}"
    ), params).scalar_one()

    rows = session.execute(text(f"""
        SELECT id, record_kind, settlement_id, claim_id, batch_id,
               discrepancy_type, expected_amount, actual_amount, delta,
               detail, created_at
        FROM reconciliation_discrepancies
        WHERE {where}
        ORDER BY abs(delta) DESC NULLS LAST, id ASC
        LIMIT :limit OFFSET :offset
    """), {**params, "limit": limit, "offset": offset}).mappings().all()

    by_type_rows = session.execute(text("""
        SELECT discrepancy_type, count(*) AS n
        FROM reconciliation_discrepancies
        WHERE run_id = :run_id
        GROUP BY discrepancy_type
        ORDER BY n DESC
    """), {"run_id": run_id}).mappings().all()

    return {
        "run": {
            "run_id": run.run_id,
            "batch_id": run.batch_id,
            "status": run.status,
            "started_at": run.started_at.isoformat() if run.started_at else None,
            "finished_at": run.finished_at.isoformat() if run.finished_at else None,
            "duration_ms": run.duration_ms,
            "total_records": run.total_records,
            "matched_records": run.matched_records,
            "mismatched_records": run.mismatched_records,
            "duplicate_claim_ids": run.duplicate_claim_ids,
            "amount_discrepancies": run.amount_discrepancies,
            "p50_ms": run.p50_ms,
            "p95_ms": run.p95_ms,
            "p99_ms": run.p99_ms,
            "phase_timings_ms": run.phase_timings_ms,
            "chunk_latencies_ms": run.chunk_latencies_ms,
            "triggered_by": run.triggered_by,
            "error": run.error,
        },
        "summary": {
            "counts_by_type": {r["discrepancy_type"]: int(r["n"])
                               for r in by_type_rows},
            "total_discrepancies": int(total) if discrepancy_type is None else None,
            "discrepancy_types": list(DISCREPANCY_TYPES),
        },
        "discrepancies": {
            "items": [_discrepancy_json(r) for r in rows],
            "total": int(total),
            "limit": limit,
            "offset": offset,
        },
    }


def _discrepancy_json(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "record_kind": row["record_kind"],
        "settlement_id": row["settlement_id"],
        "claim_id": row["claim_id"],
        "batch_id": row["batch_id"],
        "discrepancy_type": row["discrepancy_type"],
        "expected_amount": money(row["expected_amount"]),
        "actual_amount": money(row["actual_amount"]),
        "delta": money(row["delta"]),
        "detail": row["detail"] or {},
        "created_at": row["created_at"].isoformat() if row["created_at"] else None,
    }


def list_runs(session: Session, limit: int = 20) -> list[dict[str, Any]]:
    rows = session.execute(text("""
        SELECT run_id, batch_id, status, started_at, finished_at, duration_ms,
               total_records, matched_records, mismatched_records,
               duplicate_claim_ids, amount_discrepancies,
               p50_ms, p95_ms, p99_ms, triggered_by
        FROM reconciliation_runs
        ORDER BY started_at DESC
        LIMIT :limit
    """), {"limit": limit}).mappings().all()
    return [{
        "run_id": r["run_id"],
        "batch_id": r["batch_id"],
        "status": r["status"],
        "started_at": r["started_at"].isoformat() if r["started_at"] else None,
        "finished_at": r["finished_at"].isoformat() if r["finished_at"] else None,
        "duration_ms": r["duration_ms"],
        "total_records": r["total_records"],
        "matched_records": r["matched_records"],
        "mismatched_records": r["mismatched_records"],
        "duplicate_claim_ids": r["duplicate_claim_ids"],
        "amount_discrepancies": r["amount_discrepancies"],
        "p50_ms": r["p50_ms"], "p95_ms": r["p95_ms"], "p99_ms": r["p99_ms"],
        "triggered_by": r["triggered_by"],
    } for r in rows]
