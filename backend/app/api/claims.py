"""Claims intake & adjuster queue endpoints."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..db import get_session
from ..errors import ApiError
from ..models import Claim, ClaimEvent, Policy
from ..schemas import (
    ClaimCreate,
    ClaimCreatedOut,
    ClaimDetailOut,
    ClaimEventOut,
    ClaimListOut,
    ClaimOut,
    TriageOut,
)
from ..services.rules import ALL_STATUSES, is_terminal
from ..services.triage import money_str, run_triage

router = APIRouter(prefix="/api/v1", tags=["claims"])


def _claim_out(claim: Claim, *, replay: bool = False) -> dict:
    payload = {
        "claim_id": claim.claim_id,
        "policy_id": claim.policy_id,
        "claimant_ref": claim.claimant_ref,
        "amount_claimed": claim.amount_claimed,
        "currency": claim.currency,
        "loss_date": claim.loss_date,
        "submitted_at": claim.submitted_at,
        "status": claim.status,
        "source": claim.source,
        "load_notes": claim.load_notes or "",
        "last_triage": claim.last_triage,
        "created_at": claim.created_at,
        "updated_at": claim.updated_at,
    }
    if replay:
        payload["idempotent_replay"] = True
    return payload


def _request_hash(payload: ClaimCreate) -> str:
    canonical = json.dumps(
        {
            "policy_id": payload.policy_id,
            "amount_claimed": str(payload.amount_claimed) if payload.amount_claimed is not None else None,
            "currency": payload.currency,
            "loss_date": payload.loss_date.isoformat() if payload.loss_date else None,
            "status": payload.status,
            "source": payload.source,
            "claimant_ref": payload.claimant_ref,
        },
        sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@router.post("/claims", status_code=201, response_model=None)
def create_claim(
    payload: ClaimCreate,
    request: Request,
    response: Response,
    session: Session = Depends(get_session),
    idempotency_key_header: Optional[str] = Header(default=None, alias="Idempotency-Key"),
):
    key = idempotency_key_header or payload.idempotency_key
    if key is not None:
        key = key.strip()
        if not (8 <= len(key) <= 128):
            raise ApiError("IDEMPOTENCY_KEY_INVALID",
                           "Idempotency-Key must be 8-128 characters", 422)
    req_hash = _request_hash(payload)

    if key:
        existing = session.execute(
            select(Claim).where(Claim.idempotency_key == key)
        ).scalar_one_or_none()
        if existing is not None:
            if existing.request_hash != req_hash:
                raise ApiError(
                    "IDEMPOTENCY_KEY_CONFLICT",
                    "Idempotency-Key was already used with a different payload",
                    409)
            response.status_code = 200
            return ClaimCreatedOut(**_claim_out(existing, replay=True))

    if payload.policy_id:
        policy = session.get(Policy, payload.policy_id)
        if policy is None:
            raise ApiError("POLICY_NOT_FOUND",
                           f"policy {payload.policy_id} does not exist", 422,
                           [{"field": "policy_id", "message": "unknown policy"}])

    claim_id = payload.claim_id or f"CLM-API-{uuid.uuid4().hex[:10].upper()}"
    if payload.claim_id:
        clash = session.get(Claim, payload.claim_id)
        if clash is not None:
            raise ApiError("CLAIM_ID_CONFLICT",
                           f"claim {payload.claim_id} already exists", 409)

    submitted_at = payload.submitted_at or datetime.now(timezone.utc)
    claim = Claim(
        claim_id=claim_id,
        policy_id=payload.policy_id,
        claimant_ref=payload.claimant_ref or f"CUST-{uuid.uuid4().hex[:12]}",
        amount_claimed=payload.amount_claimed,
        currency=payload.currency,
        loss_date=payload.loss_date,
        submitted_at=submitted_at,
        status=payload.status,
        source=payload.source,
        idempotency_key=key,
        request_hash=req_hash if key else None,
        load_notes="",
    )
    session.add(claim)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        # Race: another request inserted the same key between our check and
        # insert - treat as replay if the payload matches.
        if key:
            existing = session.execute(
                select(Claim).where(Claim.idempotency_key == key)
            ).scalar_one_or_none()
            if existing is not None and existing.request_hash == req_hash:
                response.status_code = 200
                return ClaimCreatedOut(**_claim_out(existing, replay=True))
        raise ApiError("CONFLICT", "Claim conflicts with an existing record", 409)

    return ClaimCreatedOut(**_claim_out(claim))


@router.get("/claims", response_model=ClaimListOut)
def list_claims(
    status: Optional[str] = Query(
        default=None,
        description="Comma-separated statuses, e.g. SUBMITTED,UNDER_REVIEW"),
    q: Optional[str] = Query(default=None, max_length=128,
                              description="Substring match on claim_id or policy_id"),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=1, le=200),
    session: Session = Depends(get_session),
):
    filters = []
    statuses: list[str] = []
    if status:
        statuses = [s.strip().upper() for s in status.split(",") if s.strip()]
        unknown = [s for s in statuses if s not in ALL_STATUSES]
        if unknown:
            raise ApiError("INVALID_STATUS_FILTER",
                           f"unknown status filter: {', '.join(unknown)}", 422,
                           [{"field": "status", "message": "unsupported status"}])
        filters.append(Claim.status.in_(statuses))
    if q:
        like = f"%{q.strip()}%"
        filters.append(Claim.claim_id.ilike(like) | Claim.policy_id.ilike(like))

    total = session.execute(
        select(func.count()).select_from(Claim).where(*filters)
    ).scalar_one()
    rows = session.execute(
        select(Claim)
        .where(*filters)
        .order_by(Claim.submitted_at.desc(), Claim.claim_id.asc())
        .offset((page - 1) * limit)
        .limit(limit)
    ).scalars().all()
    return ClaimListOut(
        items=[ClaimOut(**_claim_out(c)) for c in rows],
        total=int(total), page=page, limit=limit, statuses=statuses,
    )


@router.get("/claims/{claim_id}", response_model=ClaimDetailOut)
def get_claim(claim_id: str, session: Session = Depends(get_session)):
    claim = session.get(Claim, claim_id)
    if claim is None:
        raise ApiError("CLAIM_NOT_FOUND", f"claim {claim_id} not found", 404)
    events = session.execute(
        select(ClaimEvent)
        .where(ClaimEvent.claim_id == claim_id)
        .order_by(ClaimEvent.occurred_at.desc(), ClaimEvent.event_id.desc())
        .limit(20)
    ).scalars().all()
    return ClaimDetailOut(
        **_claim_out(claim),
        events=[ClaimEventOut(
            event_id=e.event_id, claim_id=e.claim_id, from_status=e.from_status,
            to_status=e.to_status, occurred_at=e.occurred_at, actor=e.actor,
            note=e.note, valid=e.valid,
        ) for e in events],
    )


@router.post("/claims/{claim_id}/triage", response_model=TriageOut)
def triage_claim(claim_id: str, session: Session = Depends(get_session)):
    claim = session.get(Claim, claim_id)
    if claim is None:
        raise ApiError("CLAIM_NOT_FOUND", f"claim {claim_id} not found", 404)
    if is_terminal(claim.status):
        raise ApiError(
            "INVALID_STATUS_TRANSITION",
            f"claim is {claim.status} (terminal) and cannot be re-triaged", 409,
            [{"field": "status", "message": "terminal status"}])

    result = run_triage(session, claim)
    now = datetime.now(timezone.utc)

    if result.changed:
        claim.status = result.status_after
        claim.updated_at = now
        session.add(ClaimEvent(
            event_id=f"EVT-API-{uuid.uuid4().hex[:12].upper()}",
            claim_id=claim.claim_id,
            from_status=result.status_before,
            to_status=result.status_after,
            occurred_at=now,
            actor="triage.engine",
            note=f"triage decision: {result.decision}",
            valid=True,
        ))
    claim.last_triage = result.to_json()
    session.commit()

    return TriageOut(**result.to_json())


@router.get("/claims/{claim_id}/triage", response_model=dict)
def get_last_triage(claim_id: str, session: Session = Depends(get_session)):
    claim = session.get(Claim, claim_id)
    if claim is None:
        raise ApiError("CLAIM_NOT_FOUND", f"claim {claim_id} not found", 404)
    if claim.last_triage is None:
        raise ApiError("TRIAGE_NOT_RUN",
                       "no triage result stored for this claim yet", 404)
    return claim.last_triage
