"""Reconciliation run / report / AI-summary endpoints."""

from __future__ import annotations

import csv
import io
import uuid
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, File, Query, UploadFile
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from ..config import settings
from ..db import get_session
from ..errors import ApiError
from ..models import SettlementRecord
from ..schemas import (
    ReconciliationRunIn,
    ReconciliationRunOut,
    ReportOut,
    SummaryOut,
    UploadOut,
)
from ..services import reconciliation as recon
from ..services.ai_summary import summarize_run
from ..services.staging import stage_records

router = APIRouter(prefix="/api/v1", tags=["reconciliations"])

MAX_CSV_BYTES = 50 * 1024 * 1024  # 50 MB upload cap


def _run_out(result: dict) -> ReconciliationRunOut:
    warnings: list[str] = []
    if result.get("total_records", 0) == 0:
        warnings.append("no settlement records in scope - run completed with zero rows")
    if result.get("batch_id") is None:
        warnings.append("unscoped run: all staged batches were reconciled")
    return ReconciliationRunOut(**result, warnings=warnings)


@router.post("/reconciliations/run", status_code=201, response_model=ReconciliationRunOut)
def run_reconciliation_endpoint(
    payload: ReconciliationRunIn,
    session: Session = Depends(get_session),
):
    batch_id = payload.batch_id
    if payload.records is not None:
        if len(payload.records) > settings.max_inline_records:
            raise ApiError(
                "TOO_MANY_RECORDS",
                f"inline records exceed limit of {settings.max_inline_records}",
                422, [{"field": "records", "message": "too many records"}])
        if not batch_id:
            raise ApiError("BATCH_ID_REQUIRED",
                           "batch_id is required when posting inline records", 422,
                           [{"field": "batch_id", "message": "required with records"}])
        stage_records(
            session,
            [r.model_dump() for r in payload.records],
            batch_id,
        )
    elif batch_id:
        existing = session.execute(
            select(func.count()).select_from(SettlementRecord)
            .where(SettlementRecord.batch_id == batch_id)
        ).scalar_one()
        if existing == 0:
            raise ApiError("BATCH_NOT_FOUND",
                           f"no staged settlement records for batch {batch_id}", 404)

    result = recon.run_reconciliation(
        session, batch_id=batch_id, triggered_by=payload.triggered_by)
    return _run_out(result)


@router.post("/reconciliations/upload", response_model=UploadOut)
async def upload_settlements(
    file: UploadFile = File(...),
    batch_id: Optional[str] = Query(default=None, max_length=128),
    run: bool = Query(default=False, description="Trigger a run after staging"),
    session: Session = Depends(get_session),
):
    """Stage a CSV settlement feed (strict row-level validation).

    Expected header: settlement_id, claim_id, batch_id, amount_paid,
    settled_at, payment_ref.  `batch_id` query param overrides the column.
    Invalid rows are staged with load_status=INVALID and surface as
    INVALID_RECORD discrepancies instead of failing the whole upload.
    """
    raw = await file.read()
    if len(raw) > MAX_CSV_BYTES:
        raise ApiError("PAYLOAD_TOO_LARGE",
                       "CSV exceeds 50 MB upload limit", 413)
    try:
        text_content = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ApiError("INVALID_CSV", "CSV must be UTF-8 encoded", 422)

    reader = csv.DictReader(io.StringIO(text_content))
    if not reader.fieldnames:
        raise ApiError("INVALID_CSV", "CSV has no header row", 422)
    known = {"settlement_id", "claim_id", "batch_id", "amount_paid",
             "settled_at", "payment_ref"}
    if not known.intersection({f.strip() for f in reader.fieldnames}):
        raise ApiError(
            "INVALID_CSV",
            f"CSV header must include at least one of: {', '.join(sorted(known))}",
            422, [{"field": "header", "message": "unrecognized header"}])

    rows = [{(k.strip() if k else k): (v if v is not None else "")
             for k, v in row.items()} for row in reader]
    if batch_id:
        for row in rows:
            row["batch_id"] = batch_id
    default_batch = batch_id or f"UPLOAD-{uuid.uuid4().hex[:10].upper()}"
    if len(rows) > settings.max_inline_records:
        raise ApiError("TOO_MANY_RECORDS",
                       f"CSV exceeds limit of {settings.max_inline_records} rows",
                       422)

    stats = stage_records(session, rows, default_batch)
    run_result = None
    if run:
        scope = batch_id if batch_id else (
            stats["batch_id"] if rows and all(
                r.get("batch_id") == stats["batch_id"] for r in rows) else None)
        run_result = recon.run_reconciliation(
            session, batch_id=scope, triggered_by="upload")
    return UploadOut(**stats, run=_run_out(run_result) if run_result else None)


@router.get("/reconciliations/runs")
def list_runs(limit: int = Query(default=20, ge=1, le=100),
              session: Session = Depends(get_session)):
    return {"items": recon.list_runs(session, limit=limit)}


@router.get("/reconciliations/{run_id}/report", response_model=ReportOut)
def get_report(
    run_id: str,
    discrepancy_type: Optional[str] = Query(default=None),
    claim_id: Optional[str] = Query(default=None, max_length=128),
    batch_id: Optional[str] = Query(default=None, max_length=128),
    min_abs_delta: Optional[Decimal] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    session: Session = Depends(get_session),
):
    if discrepancy_type and discrepancy_type not in recon.DISCREPANCY_TYPES:
        raise ApiError("INVALID_DISCREPANCY_TYPE",
                       f"unknown discrepancy type: {discrepancy_type}", 422,
                       [{"field": "discrepancy_type",
                         "message": "unsupported type"}])
    try:
        report = recon.get_report(
            session, run_id,
            discrepancy_type=discrepancy_type,
            claim_id=claim_id,
            batch_id=batch_id,
            min_abs_delta=min_abs_delta,
            limit=limit, offset=offset,
        )
    except KeyError:
        raise ApiError("RUN_NOT_FOUND", f"reconciliation run {run_id} not found", 404)
    return ReportOut(**report)


@router.post("/reconciliations/{run_id}/summary", response_model=SummaryOut)
def summarize(run_id: str, session: Session = Depends(get_session)):
    """Bounded AI shift-summary (Step D).

    Deterministic discrepancy rows are the source of truth; this endpoint only
    rephrases aggregates + PII-free sample rows.
    """
    try:
        result = summarize_run(session, run_id)
    except KeyError:
        raise ApiError("RUN_NOT_FOUND", f"reconciliation run {run_id} not found", 404)
    return SummaryOut(**result)
