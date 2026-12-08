"""Deterministic triage engine.

Runs an ordered set of eligibility / coverage-limit / duplicate / data-quality
checks against a claim and produces a decision:

    any FAIL  -> REJECTED
    any FLAG  -> UNDER_REVIEW
    otherwise -> VALIDATED

Money math here is Decimal-only (never float):
    estimated_payable = max(0, min(amount_claimed, coverage_limit) - deductible)

The result is stored on claims.last_triage so the adjuster queue can show the
exact rule outcomes that produced the decision.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.orm import Session

from ..config import settings
from ..models import Claim, Policy
from .rules import SUBMITTED, UNDER_REVIEW, VALIDATED, validate_transition

PASS = "PASS"
FLAG = "FLAG"
FAIL = "FAIL"
SKIP = "SKIP"

OUTCOME_RANK = {FAIL: 3, FLAG: 2, SKIP: 1, PASS: 0}


@dataclass
class Check:
    code: str
    outcome: str
    message: str
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass
class TriageResult:
    claim_id: str
    status_before: str
    status_after: str
    changed: bool
    decision: str
    checks: list[Check]
    estimated_payable: Optional[Decimal]
    executed_at: datetime

    def to_json(self) -> dict[str, Any]:
        """JSONB-safe representation (Decimals -> fixed 2dp strings)."""
        return {
            "claim_id": self.claim_id,
            "status_before": self.status_before,
            "status_after": self.status_after,
            "changed": self.changed,
            "decision": self.decision,
            "executed_at": self.executed_at.isoformat(),
            "estimated_payable": (
                money_str(self.estimated_payable)
                if self.estimated_payable is not None else None
            ),
            "checks": [
                {"code": c.code, "outcome": c.outcome, "message": c.message,
                 "evidence": _jsonable(c.evidence)}
                for c in self.checks
            ],
        }


def money_str(value: Optional[Decimal]) -> Optional[str]:
    if value is None:
        return None
    return f"{value.quantize(Decimal('0.01'))}"


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return money_str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value


def run_triage(session: Session, claim: Claim) -> TriageResult:
    """Evaluate all checks (never short-circuit) and derive a decision."""
    checks: list[Check] = []
    tolerance = Decimal(settings.rounding_tolerance)
    sanity_cap = Decimal(settings.amount_sanity_cap)

    policy: Optional[Policy] = None
    if not claim.policy_id:
        checks.append(Check(
            "POLICY_MISSING", FAIL,
            "claim has no policy reference - cannot verify eligibility",
            {"policy_id": None}))
    else:
        policy = session.get(Policy, claim.policy_id)
        if policy is None:
            checks.append(Check(
                "POLICY_MISSING", FAIL,
                "referenced policy does not exist",
                {"policy_id": claim.policy_id}))
        else:
            checks.append(Check(
                "POLICY_EXISTS", PASS,
                f"policy {policy.policy_id} found",
                {"policy_id": policy.policy_id, "status": policy.status}))

    # --- loss date validity ------------------------------------------------
    loss_date: Optional[date] = claim.loss_date
    if loss_date is None:
        checks.append(Check(
            "LOSS_DATE_VALID", FLAG,
            "loss_date is missing or malformed in the source feed - manual review required",
            {"loss_date": None}))
    elif claim.submitted_at is not None and loss_date > claim.submitted_at.date():
        checks.append(Check(
            "LOSS_DATE_VALID", FLAG,
            "loss_date is after submitted_at - possible data-entry error",
            {"loss_date": loss_date, "submitted_at": claim.submitted_at.date()}))
    else:
        checks.append(Check("LOSS_DATE_VALID", PASS, "loss_date present and plausible",
                            {"loss_date": loss_date}))

    # --- policy active at loss date ---------------------------------------
    if policy is None or loss_date is None:
        checks.append(Check(
            "POLICY_ACTIVE_AT_LOSS", SKIP,
            "skipped: policy or loss date unavailable",
            {}))
    elif policy.status != "ACTIVE":
        checks.append(Check(
            "POLICY_ACTIVE_AT_LOSS", FAIL,
            f"policy status is {policy.status} - claim is not eligible",
            {"policy_status": policy.status, "loss_date": loss_date}))
    elif not (policy.effective_date <= loss_date <= policy.expiry_date):
        checks.append(Check(
            "POLICY_ACTIVE_AT_LOSS", FAIL,
            "loss date falls outside the policy coverage window",
            {"loss_date": loss_date, "effective_date": policy.effective_date,
             "expiry_date": policy.expiry_date}))
    else:
        checks.append(Check(
            "POLICY_ACTIVE_AT_LOSS", PASS,
            "loss date is inside an active coverage window",
            {"loss_date": loss_date, "effective_date": policy.effective_date,
             "expiry_date": policy.expiry_date}))

    # --- filing window -----------------------------------------------------
    if loss_date is None or claim.submitted_at is None:
        checks.append(Check("FILING_WINDOW", SKIP, "skipped: loss date unavailable", {}))
    else:
        filing_days = policy.filing_window_days if policy else 365
        deadline = loss_date.fromordinal(loss_date.toordinal() + filing_days)
        if claim.submitted_at.date() > deadline:
            checks.append(Check(
                "FILING_WINDOW", FLAG,
                f"submitted more than {filing_days} days after the loss date",
                {"loss_date": loss_date, "deadline": deadline,
                 "submitted_at": claim.submitted_at.date()}))
        else:
            checks.append(Check(
                "FILING_WINDOW", PASS, "submitted inside the filing window",
                {"deadline": deadline}))

    # --- amount validity ---------------------------------------------------
    amount: Optional[Decimal] = claim.amount_claimed
    if amount is None:
        checks.append(Check(
            "AMOUNT_VALID", FLAG,
            "amount_claimed is missing - manual review required",
            {"amount_claimed": None}))
    elif amount <= 0:
        checks.append(Check(
            "AMOUNT_VALID", FAIL,
            "amount_claimed must be positive",
            {"amount_claimed": amount}))
    elif amount > sanity_cap:
        checks.append(Check(
            "AMOUNT_VALID", FLAG,
            f"amount_claimed exceeds sanity cap {money_str(sanity_cap)}",
            {"amount_claimed": amount, "sanity_cap": sanity_cap}))
    else:
        checks.append(Check("AMOUNT_VALID", PASS, "amount_claimed within sane bounds",
                            {"amount_claimed": amount}))

    # --- coverage limit ----------------------------------------------------
    estimated_payable: Optional[Decimal] = None
    if policy is None or amount is None:
        checks.append(Check(
            "COVERAGE_LIMIT", SKIP, "skipped: policy or amount unavailable", {}))
    elif amount <= 0:
        checks.append(Check(
            "COVERAGE_LIMIT", SKIP, "skipped: non-positive amount", {}))
    else:
        if amount <= policy.coverage_limit:
            checks.append(Check(
                "COVERAGE_LIMIT", PASS,
                f"amount within coverage limit {money_str(policy.coverage_limit)}",
                {"coverage_limit": policy.coverage_limit}))
        else:
            checks.append(Check(
                "COVERAGE_LIMIT", FLAG,
                f"amount exceeds coverage limit by "
                f"{money_str(amount - policy.coverage_limit)} - adjuster must cap payout",
                {"coverage_limit": policy.coverage_limit,
                 "overage": amount - policy.coverage_limit}))
        capped = min(amount, policy.coverage_limit)
        estimated_payable = max(Decimal("0.00"), capped - policy.deductible)

    # --- duplicate claim detection ----------------------------------------
    if claim.policy_id is None or loss_date is None or amount is None:
        checks.append(Check(
            "DUPLICATE_CLAIM", SKIP,
            "skipped: policy, loss date or amount unavailable", {}))
    else:
        matches = session.execute(text("""
            SELECT claim_id, amount_claimed
            FROM claims
            WHERE claim_id <> :claim_id
              AND policy_id = :policy_id
              AND loss_date = :loss_date
              AND amount_claimed IS NOT NULL
              AND abs(amount_claimed - :amount) <= :tolerance
            ORDER BY claim_id
            LIMIT 5
        """), {
            "claim_id": claim.claim_id,
            "policy_id": claim.policy_id,
            "loss_date": loss_date,
            "amount": amount,
            "tolerance": Decimal("0.01"),
        }).mappings().all()
        if matches:
            checks.append(Check(
                "DUPLICATE_CLAIM", FLAG,
                f"{len(matches)} similar claim(s) already exist for this policy, "
                "loss date and amount - possible duplicate",
                {"matching_claim_ids": [m["claim_id"] for m in matches]}))
        else:
            checks.append(Check("DUPLICATE_CLAIM", PASS,
                                "no similar claim found", {}))

    # --- intake data quality (raw ETL notes) -------------------------------
    notes = (claim.load_notes or "").strip()
    if notes:
        checks.append(Check(
            "INTAKE_DATA_QUALITY", FLAG,
            "source feed flagged data-quality issues on this claim",
            {"load_notes": notes}))
    else:
        checks.append(Check("INTAKE_DATA_QUALITY", PASS,
                            "no intake data-quality notes", {}))

    # --- decision ----------------------------------------------------------
    worst = max(checks, key=lambda c: OUTCOME_RANK[c.outcome]).outcome
    status_before = claim.status
    if worst == FAIL:
        decision = "REJECTED"
        status_after = "REJECTED"
    elif worst == FLAG:
        decision = "UNDER_REVIEW"
        status_after = UNDER_REVIEW
    else:
        decision = "VALIDATED"
        # never downgrade a claim that is already under review
        status_after = VALIDATED if status_before in (SUBMITTED, VALIDATED) else status_before

    changed = status_after != status_before
    if changed:
        validate_transition(status_before, status_after)

    return TriageResult(
        claim_id=claim.claim_id,
        status_before=status_before,
        status_after=status_after,
        changed=changed,
        decision=decision,
        checks=checks,
        estimated_payable=estimated_payable,
        executed_at=datetime.now(timezone.utc),
    )
