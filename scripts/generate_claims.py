#!/usr/bin/env python3
"""Step A - Synthetic claims / settlement data generator with planted anomalies.

Produces deterministic, reproducible CSV datasets plus a ground-truth manifest
so tests can assert that the reconciliation engine finds *exactly* the anomalies
that were planted.

Design rules that keep the ground truth assertable:

* Money is generated in integer PAISA (1 INR = 100 paisa) and converted to
  Decimal(2dp) at write time.  No float ever touches a currency value.
* Anomaly row pools are DISJOINT - each settlement row carries at most one
  planted anomaly, so discrepancy counts add up exactly.
* Every non-anomalous claim gets an ACTIVE policy whose coverage window
  contains its loss date, so clean rows can never trip POLICY_INACTIVE.
* Settlement dates are clamped to <= 2026-12-07 (yesterday) so no "late"
  planted row is accidentally future-dated, and clean rows always settle
  inside the 30-day SLA.

Outputs (default --out data):
    policies.csv              reference policies (coverage windows + limits)
    claims.csv                claims incl. messy rows (missing/malformed fields)
    claim_events.csv          status history incl. planted invalid transitions
    settlements.csv           incoming settlement batch rows
    anomalies_manifest.json   ground truth: counts + ids + expected totals

Usage:
    python scripts/generate_claims.py --claims 100000 --seed 42 --out data
"""

from __future__ import annotations

import argparse
import csv
import json
import random
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# --------------------------------------------------------------------------- #
# Money helpers - integer paisa in, Decimal(2dp) out.  Never float.
# --------------------------------------------------------------------------- #

PAISA_PER_INR = 100


def paisa_to_amount(paisa: int) -> Decimal:
    return (Decimal(paisa) / PAISA_PER_INR).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


# --------------------------------------------------------------------------- #
# Domain constants
# --------------------------------------------------------------------------- #

CLAIM_STATUSES = ("SUBMITTED", "VALIDATED", "UNDER_REVIEW", "APPROVED", "REJECTED")
APPROVED = "APPROVED"
LOBS = ("MOTOR", "HEALTH", "PROPERTY", "LIFE")
SOURCES = ("WEB", "MOBILE", "AGENT", "API")
ACTORS = ("system", "adjuster.a1", "adjuster.a2", "adjuster.b1", "intake.bot")

VALID_TRANSITIONS: Dict[str, set] = {
    "SUBMITTED": {"VALIDATED", "UNDER_REVIEW", "REJECTED"},
    "VALIDATED": {"UNDER_REVIEW", "APPROVED", "REJECTED"},
    "UNDER_REVIEW": {"APPROVED", "REJECTED"},
    "APPROVED": set(),
    "REJECTED": set(),
}

INVALID_TRANSITION_SAMPLES = [
    ("SUBMITTED", "APPROVED"),      # skips validation
    ("APPROVED", "SUBMITTED"),      # terminal state reopened
    ("REJECTED", "APPROVED"),       # terminal state reopened
    ("VALIDATED", "SUBMITTED"),     # back transition
    ("UNDER_REVIEW", "VALIDATED"),  # back transition
]

BASE_DATE = date(2026, 1, 1)
CUTOFF = date(2026, 12, 7)          # no settled_at may exceed this (yesterday)
SETTLEMENT_SLA_DAYS = 30            # settled_at must be <= submitted_at + 30d

BATCH_IDS = [
    "SETTLE_2026_10_31",
    "SETTLE_2026_11_15",
    "SETTLE_2026_11_30",
    "SETTLE_2026_12_07",
]


# --------------------------------------------------------------------------- #
# Anomaly plan - how many of each class to plant (scales with claim volume).
# --------------------------------------------------------------------------- #

class AnomalyPlan:
    def __init__(self, n_claims: int) -> None:
        scale = n_claims / 100_000.0

        def s(base: int) -> int:
            return max(1, int(round(base * scale)))

        # claims-side anomalies (messy legacy-ETL rows)
        self.missing_policy_id = s(40)
        self.missing_amount = s(35)
        self.missing_loss_date = s(30)
        self.negative_amount = s(25)
        self.zero_amount = s(20)
        self.over_limit_amount = s(60)
        self.huge_amount = s(15)
        self.future_loss_date = s(25)
        self.malformed_loss_date = s(25)
        self.late_submission = s(80)
        self.duplicate_claim_pairs = s(40)
        self.invalid_transition_events = s(40)

        # settlement-side anomalies (disjoint row pools)
        self.duplicate_settlement_claims = s(50)
        self.orphan_settlements = s(45)
        self.missing_settlements = s(70)
        self.rounding_drift = s(120)
        self.material_mismatch = s(90)
        self.late_settlement = s(100)
        self.policy_inactive_settlements = s(30)
        self.settlement_missing_amount = s(30)
        self.settlement_malformed_date = s(25)
        self.settlement_missing_claim_id = s(20)
        self.settlement_negative_amount = s(15)
        self.settlement_zero_amount = s(10)


# --------------------------------------------------------------------------- #
# Pseudo-PII helpers (no raw personal data is ever generated)
# --------------------------------------------------------------------------- #

FIRST_NAMES = ["Aarav", "Diya", "Ishaan", "Meera", "Rohan", "Anaya", "Kabir", "Sara",
               "Vikram", "Nisha", "Arjun", "Pooja", "Rahul", "Kavya", "Dev", "Tara"]
LAST_NAMES = ["Sharma", "Patel", "Reddy", "Nair", "Gupta", "Iyer", "Singh", "Joshi",
              "Khan", "Bose", "Menon", "Rao", "Das", "Kulkarni", "Verma", "Chawla"]


def claimant_ref(rng: random.Random) -> str:
    """Synthetic customer reference - a hash-shaped token, not a name."""
    return f"CUST-{rng.getrandbits(48):012x}"


def clamp_settlement_date(submitted: datetime, days: int) -> datetime:
    """submitted + days, clamped so settled_at never exceeds the cutoff and
    never precedes submitted (cutoff - submitted is always >= 2 days for the
    date ranges used here)."""
    candidate = submitted + timedelta(days=days)
    cutoff_dt = datetime.combine(CUTOFF, datetime.min.time())
    if candidate > cutoff_dt:
        return max(submitted + timedelta(days=2), cutoff_dt)
    return candidate


# --------------------------------------------------------------------------- #
# Policies
# --------------------------------------------------------------------------- #

def gen_policies(rng: random.Random, n: int) -> List[Dict[str, Any]]:
    policies = []
    for i in range(n):
        eff = BASE_DATE - timedelta(days=rng.randint(0, 400))
        term_days = rng.choice([180, 365, 365, 365, 730])
        expiry = eff + timedelta(days=term_days)
        roll = rng.random()
        if roll < 0.75:
            status = "ACTIVE"
        elif roll < 0.88:
            status = "EXPIRED"
        elif roll < 0.96:
            status = "CANCELLED"
        else:
            status = "PENDING"
        limit_paisa = rng.choice([500_000, 1_000_000, 2_000_000, 5_000_000, 10_000_000])
        deductible_paisa = rng.choice([0, 1_000, 5_000, 10_000])
        policies.append({
            "policy_id": f"POL-{i + 1:06d}",
            "policyholder_name": f"{rng.choice(FIRST_NAMES)} {rng.choice(LAST_NAMES)}",
            "line_of_business": rng.choice(LOBS),
            "coverage_limit": paisa_to_amount(limit_paisa),
            "deductible": paisa_to_amount(deductible_paisa),
            "status": status,
            "effective_date": eff.isoformat(),
            "expiry_date": expiry.isoformat(),
            "filing_window_days": rng.choice([180, 365, 365, 365]),
        })
    return policies


def pick_policy_covering(rng: random.Random, policies: List[Dict[str, Any]],
                         loss: date, require_active: bool = True) -> Dict[str, Any]:
    """Deterministic policy pick: ACTIVE policy whose window contains `loss`.
    Falls back to any active policy, then any policy, rather than failing."""
    candidates = [p for p in policies
                  if (not require_active or p["status"] == "ACTIVE")
                  and p["effective_date"] <= loss.isoformat() <= p["expiry_date"]]
    if not candidates:
        candidates = [p for p in policies if p["status"] == "ACTIVE"] or policies
    return rng.choice(candidates)


# --------------------------------------------------------------------------- #
# Claims
# --------------------------------------------------------------------------- #

CLAIM_ANOMALY_KEYS = [
    "missing_policy_id", "missing_amount", "missing_loss_date", "negative_amount",
    "zero_amount", "over_limit_amount", "huge_amount", "future_loss_date",
    "malformed_loss_date", "late_submission",
]


def gen_claims(rng: random.Random, policies: List[Dict[str, Any]], plan: AnomalyPlan,
               n: int) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    anomaly_ids: Dict[str, Any] = {k: [] for k in CLAIM_ANOMALY_KEYS}
    anomaly_ids["duplicate_claim_pairs"] = []

    # Reserve disjoint row pools for each claim anomaly class.
    pools: Dict[str, set] = {k: set() for k in CLAIM_ANOMALY_KEYS}
    reserved = 0
    counts = {
        "missing_policy_id": plan.missing_policy_id,
        "missing_amount": plan.missing_amount,
        "missing_loss_date": plan.missing_loss_date,
        "negative_amount": plan.negative_amount,
        "zero_amount": plan.zero_amount,
        "over_limit_amount": plan.over_limit_amount,
        "huge_amount": plan.huge_amount,
        "future_loss_date": plan.future_loss_date,
        "malformed_loss_date": plan.malformed_loss_date,
        "late_submission": plan.late_submission,
    }
    indices = list(range(n))
    rng.shuffle(indices)
    cursor = 0
    for key in CLAIM_ANOMALY_KEYS:
        count = counts[key]
        pools[key] = set(indices[cursor:cursor + count])
        cursor += count
        reserved += count
    assert reserved < n, "anomaly plan exceeds claim count - raise --claims"

    claim_rows: List[Dict[str, Any]] = []
    # APPROVED share drives settlement volume: one settlement per approved,
    # settlement-eligible claim (plus planted anomalies).
    status_cycle = (["SUBMITTED"] * 25 + ["VALIDATED"] * 20 + ["UNDER_REVIEW"] * 15
                    + ["APPROVED"] * 35 + ["REJECTED"] * 5)

    for i in range(n):
        claim_id = f"CLM-{i + 1:08d}"
        status = status_cycle[i % len(status_cycle)]
        load_notes: List[str] = []
        policy_id: Optional[str] = None
        amount: Optional[Decimal] = None
        loss_date_str: Optional[str] = None

        # --- dates first, so we can pick a policy whose window covers loss ---
        loss = BASE_DATE + timedelta(days=rng.randint(0, 330))
        submitted = datetime.combine(loss + timedelta(days=rng.randint(0, 7)),
                                     datetime.min.time()) + timedelta(
            hours=rng.randint(8, 20), minutes=rng.randint(0, 59))

        if i in pools["late_submission"]:
            # filed well beyond a 365-day window, still before the cutoff
            loss = date(2025, 1, 1) + timedelta(days=rng.randint(0, 180))
            submitted = datetime.combine(
                loss + timedelta(days=rng.randint(370, 450)), datetime.min.time()
            ) + timedelta(hours=rng.randint(8, 20))
            anomaly_ids["late_submission"].append(claim_id)
            load_notes.append("submitted beyond filing window")

        if i in pools["malformed_loss_date"]:
            loss_date_str = rng.choice(["31/02/2026", "not-a-date", "2026-13-45", ""])
            anomaly_ids["malformed_loss_date"].append(claim_id)
            load_notes.append(f"loss_date malformed in source feed: {loss_date_str!r}")
        elif i in pools["missing_loss_date"]:
            loss_date_str = None
            anomaly_ids["missing_loss_date"].append(claim_id)
            load_notes.append("loss_date missing in source feed")
        elif i in pools["future_loss_date"]:
            loss = submitted.date() + timedelta(days=rng.randint(5, 60))
            loss_date_str = loss.isoformat()
            anomaly_ids["future_loss_date"].append(claim_id)
            load_notes.append("loss_date after submitted_at")
        else:
            loss_date_str = loss.isoformat()

        # --- pick a policy that actually covers the loss date ---
        if i in pools["over_limit_amount"]:
            policy = pick_policy_covering(rng, policies, loss)
            amount = policy["coverage_limit"] + paisa_to_amount(rng.randint(10_000, 5_000_000))
            anomaly_ids["over_limit_amount"].append(claim_id)
            load_notes.append("amount_claimed exceeds coverage limit")
            policy_id = policy["policy_id"]
        else:
            policy = pick_policy_covering(rng, policies, loss)
            policy_id = policy["policy_id"]
            amount = paisa_to_amount(rng.randint(5_000, 2_000_000))  # 50.00-20,000.00

        if i in pools["missing_policy_id"]:
            policy_id = None
            anomaly_ids["missing_policy_id"].append(claim_id)
            load_notes.append("policy_id missing in source feed")
        if i in pools["missing_amount"]:
            amount = None
            anomaly_ids["missing_amount"].append(claim_id)
            load_notes.append("amount_claimed missing in source feed")
        elif i in pools["negative_amount"]:
            amount = paisa_to_amount(-rng.randint(100, 100_000))
            anomaly_ids["negative_amount"].append(claim_id)
            load_notes.append("negative amount_claimed")
        elif i in pools["zero_amount"]:
            amount = Decimal("0.00")
            anomaly_ids["zero_amount"].append(claim_id)
            load_notes.append("zero amount_claimed")
        elif i in pools["huge_amount"]:
            amount = Decimal("999999999.99")
            anomaly_ids["huge_amount"].append(claim_id)
            load_notes.append("absurd amount_claimed")

        claim_rows.append({
            "claim_id": claim_id,
            "policy_id": policy_id,
            "claimant_ref": claimant_ref(rng),
            "amount_claimed": amount,
            "currency": "INR",
            "loss_date": loss_date_str,
            "submitted_at": submitted.strftime("%Y-%m-%dT%H:%M:%S"),
            "status": status,
            "source": rng.choice(SOURCES),
            "load_notes": json.dumps(load_notes) if load_notes else "",
        })

    # Near-duplicate claims: same policy + loss_date + amount, different claim_id.
    dup_candidates = [r for r in claim_rows
                      if r["policy_id"] and r["amount_claimed"] is not None
                      and r["loss_date"] and len(r["loss_date"]) == 10
                      and not r["load_notes"]
                      and r["status"] in ("VALIDATED", "APPROVED", "UNDER_REVIEW")]
    rng.shuffle(dup_candidates)
    dup_pairs: List[List[str]] = []
    for base in dup_candidates[:plan.duplicate_claim_pairs]:
        clone = dict(base)
        clone["claim_id"] = f"CLM-D{int(base['claim_id'].split('-')[1]):07d}"
        clone["claimant_ref"] = claimant_ref(rng)
        clone["submitted_at"] = (
            datetime.strptime(base["submitted_at"], "%Y-%m-%dT%H:%M:%S")
            + timedelta(days=1, hours=1)
        ).strftime("%Y-%m-%dT%H:%M:%S")
        clone["source"] = rng.choice(SOURCES)
        claim_rows.append(clone)
        anomaly_ids["duplicate_claim_pairs"].append(clone["claim_id"])
        dup_pairs.append([base["claim_id"], clone["claim_id"]])
    anomaly_ids["duplicate_claim_pairs_detail"] = dup_pairs

    claim_rows.sort(key=lambda r: r["claim_id"])
    return claim_rows, anomaly_ids


# --------------------------------------------------------------------------- #
# Claim events
# --------------------------------------------------------------------------- #

def gen_events(rng: random.Random, claims: List[Dict[str, Any]], plan: AnomalyPlan
               ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    events: List[Dict[str, Any]] = []
    seq = 0

    def add(claim_id: str, frm: Optional[str], to: str, occurred: datetime,
            actor: str, note: str, valid: bool) -> None:
        nonlocal seq
        seq += 1
        events.append({
            "event_id": f"EVT-{seq:09d}",
            "claim_id": claim_id,
            "from_status": frm if frm is not None else "",
            "to_status": to,
            "occurred_at": occurred.strftime("%Y-%m-%dT%H:%M:%S"),
            "actor": actor,
            "note": note,
            "valid": valid,
        })

    # Legal path from SUBMITTED to the claim's current status.
    chains = {
        "SUBMITTED": ["SUBMITTED"],
        "VALIDATED": ["SUBMITTED", "VALIDATED"],
        "UNDER_REVIEW": ["SUBMITTED", "VALIDATED", "UNDER_REVIEW"],
        "APPROVED": ["SUBMITTED", "VALIDATED", "UNDER_REVIEW", "APPROVED"],
        "REJECTED": ["SUBMITTED", "UNDER_REVIEW", "REJECTED"],
    }
    for claim in claims:
        status = claim["status"]
        submitted = datetime.strptime(claim["submitted_at"], "%Y-%m-%dT%H:%M:%S")
        chain = chains[status]
        add(claim["claim_id"], None, chain[0], submitted, "intake.bot",
            "claim received", True)
        t = submitted
        for frm, to in zip(chain, chain[1:]):
            t = t + timedelta(hours=rng.randint(2, 72))
            add(claim["claim_id"], frm, to, t, rng.choice(ACTORS),
                f"transition {frm} -> {to}", True)

    # Plant invalid transitions on a deterministic subset of claims.
    claim_ids = [c["claim_id"] for c in claims]
    rng.shuffle(claim_ids)
    invalid_events: List[Dict[str, Any]] = []
    for i, claim_id in enumerate(claim_ids[:plan.invalid_transition_events]):
        frm, to = INVALID_TRANSITION_SAMPLES[i % len(INVALID_TRANSITION_SAMPLES)]
        t = datetime(2026, rng.randint(1, 11), rng.randint(1, 28),
                     rng.randint(0, 23), rng.randint(0, 59))
        add(claim_id, frm, to, t, rng.choice(ACTORS),
            f"ILLEGAL transition {frm} -> {to}", False)
        invalid_events.append(events[-1])

    events.sort(key=lambda e: (e["claim_id"], e["occurred_at"], e["event_id"]))
    return events, invalid_events


# --------------------------------------------------------------------------- #
# Settlements
# --------------------------------------------------------------------------- #

def gen_settlements(rng: random.Random, claims: List[Dict[str, Any]],
                    policies: Dict[str, Dict[str, Any]], plan: AnomalyPlan
                    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    def has_notes(claim: Dict[str, Any]) -> bool:
        return bool(claim["load_notes"])

    def amount_positive(claim: Dict[str, Any]) -> bool:
        a = claim["amount_claimed"]
        return a is not None and a > 0

    approved = [c for c in claims if c["status"] == APPROVED]
    # Settlement-eligible approved claims = clean rows with a real amount.
    # (Matches the reconciliation rule for MISSING_SETTLEMENT - documented in
    # backend/app/services/reconciliation.py - so planted counts line up.)
    eligible = [c for c in approved if amount_positive(c) and not has_notes(c)]
    rng.shuffle(eligible)

    missing_ids = {c["claim_id"] for c in eligible[:plan.missing_settlements]}
    payable_base = [c for c in approved if amount_positive(c)]
    payable = [c for c in payable_base if c["claim_id"] not in missing_ids]
    rng.shuffle(payable)

    # Disjoint row pools over the payable set.
    idx = list(range(len(payable)))
    rng.shuffle(idx)

    # A planted LATE_SETTLEMENT must actually breach the 30-day SLA *and* stay
    # on/before CUTOFF, so it can only be planted on claims submitted at least
    # 31 days before the cutoff (otherwise the date clamp lands it inside SLA
    # and the planted anomaly silently disappears - caught by
    # backend/tests/verify_ground_truth.py).
    cutoff_dt = datetime.combine(CUTOFF, datetime.min.time())

    def _submitted(i: int) -> datetime:
        return datetime.strptime(payable[i]["submitted_at"], "%Y-%m-%dT%H:%M:%S")

    late_candidates = [i for i in idx
                       if _submitted(i) + timedelta(days=31) <= cutoff_dt]
    late_set = set(late_candidates[:plan.late_settlement])
    idx = [i for i in idx if i not in late_set]

    cursor = 0
    pools: Dict[str, List[int]] = {}

    def take(key: str, count: int) -> List[int]:
        nonlocal cursor
        count = min(count, max(0, len(idx) - cursor))
        rows = idx[cursor:cursor + count]
        cursor += count
        pools[key] = rows
        return rows

    dup_set = set(take("duplicate_settlement_claims", plan.duplicate_settlement_claims))
    rounding_set = set(take("rounding_drift", plan.rounding_drift))
    material_set = set(take("material_mismatch", plan.material_mismatch))
    inactive_set = set(take("policy_inactive_settlements", plan.policy_inactive_settlements))
    miss_amt_set = set(take("settlement_missing_amount", plan.settlement_missing_amount))
    bad_date_set = set(take("settlement_malformed_date", plan.settlement_malformed_date))
    miss_cid_set = set(take("settlement_missing_claim_id", plan.settlement_missing_claim_id))
    neg_set = set(take("settlement_negative_amount", plan.settlement_negative_amount))
    zero_set = set(take("settlement_zero_amount", plan.settlement_zero_amount))

    inactive_policies = [p for p in policies.values()
                         if p["status"] in ("EXPIRED", "CANCELLED")]

    rows: List[Dict[str, Any]] = []
    anomaly_ids: Dict[str, Any] = {
        "duplicate_settlement_claim_ids": [],
        "duplicate_settlement_rows": [],
        "orphan_settlements": [],
        "missing_settlements": sorted(missing_ids),
        "rounding_drift": [],
        "material_mismatch": [],
        "late_settlement": [],
        "policy_inactive_settlements": [],
        "settlement_missing_amount": [],
        "settlement_malformed_date": [],
        "settlement_missing_claim_id": [],
        "settlement_missing_claim_id_claims": [],
        "settlement_negative_amount": [],
        "settlement_zero_amount": [],
    }

    sid = 0

    def next_sid() -> str:
        nonlocal sid
        sid += 1
        return f"STL-{sid:09d}"

    for i, claim in enumerate(payable):
        claim_id = claim["claim_id"]
        submitted = datetime.strptime(claim["submitted_at"], "%Y-%m-%dT%H:%M:%S")
        batch_id = BATCH_IDS[i % len(BATCH_IDS)]

        amount: Optional[Decimal] = claim["amount_claimed"]
        settled_at = clamp_settlement_date(submitted, rng.randint(2, 25))
        cid: Optional[str] = claim_id
        anomaly_key: Optional[str] = None

        if i in rounding_set:
            drift = rng.choice([-5, -4, -3, -2, -1, 1, 2, 3, 4, 5])  # paisa
            amount = (claim["amount_claimed"] + Decimal(drift) / 100).quantize(Decimal("0.01"))
            anomaly_key = "rounding_drift"
        elif i in material_set:
            drift_paisa = rng.randint(6, 500_000) * rng.choice([1, -1])
            candidate = claim["amount_claimed"] + Decimal(drift_paisa) / 100
            if candidate <= 0:
                candidate = claim["amount_claimed"] + Decimal(abs(drift_paisa)) / 100
            amount = candidate.quantize(Decimal("0.01"))
            anomaly_key = "material_mismatch"
        elif i in late_set:
            settled_at = clamp_settlement_date(submitted, rng.randint(31, 120))
            anomaly_key = "late_settlement"
        elif i in inactive_set:
            if inactive_policies:
                claim["policy_id"] = rng.choice(inactive_policies)["policy_id"]
                notes = json.loads(claim["load_notes"]) if claim["load_notes"] else []
                notes.append("policy re-pointed to inactive policy by fixture")
                claim["load_notes"] = json.dumps(notes)
            anomaly_key = "policy_inactive_settlements"
        elif i in miss_amt_set:
            amount = None
            anomaly_key = "settlement_missing_amount"
        elif i in bad_date_set:
            settled_at = None  # type: ignore[assignment]
            anomaly_key = "settlement_malformed_date"
        elif i in miss_cid_set:
            cid = ""
            anomaly_key = "settlement_missing_claim_id"
            # The payment row loses its claim_id, so the claim it was meant to
            # pay has NO identifiable settlement -> reconciliation correctly
            # flags it as MISSING_SETTLEMENT too (claim-level discrepancy).
            anomaly_ids["settlement_missing_claim_id_claims"].append(claim_id)
        elif i in neg_set:
            amount = -paisa_to_amount(rng.randint(100, 50_000))
            anomaly_key = "settlement_negative_amount"
        elif i in zero_set:
            amount = Decimal("0.00")
            anomaly_key = "settlement_zero_amount"

        settlement_id = next_sid()
        rows.append({
            "settlement_id": settlement_id,
            "claim_id": cid if cid is not None else "",
            "batch_id": batch_id,
            "amount_paid": amount,
            "settled_at": settled_at.strftime("%Y-%m-%dT%H:%M:%S") if settled_at else "",
            "payment_ref": f"PAY-{rng.getrandbits(48):012x}",
        })
        if anomaly_key:
            anomaly_ids[anomaly_key].append(settlement_id)

        # Duplicate payment: a second settlement row for the same claim_id,
        # in the SAME batch (so a single-batch run still sees the duplicate).
        if i in dup_set:
            rows.append({
                "settlement_id": next_sid(),
                "claim_id": claim_id,
                "batch_id": batch_id,
                "amount_paid": claim["amount_claimed"],
                "settled_at": settled_at.strftime("%Y-%m-%dT%H:%M:%S"),
                "payment_ref": f"PAY-{rng.getrandbits(48):012x}",
            })
            anomaly_ids["duplicate_settlement_claim_ids"].append(claim_id)
            anomaly_ids["duplicate_settlement_rows"].append(rows[-1]["settlement_id"])

    # Orphan settlements: paid against claim ids that do not exist.
    for k in range(plan.orphan_settlements):
        rows.append({
            "settlement_id": next_sid(),
            "claim_id": f"CLM-9{k + 1:07d}",
            "batch_id": BATCH_IDS[k % len(BATCH_IDS)],
            "amount_paid": paisa_to_amount(rng.randint(10_000, 5_000_000)),
            "settled_at": clamp_settlement_date(
                datetime(2026, 3, 1), rng.randint(150, 340)).strftime("%Y-%m-%dT%H:%M:%S"),
            "payment_ref": f"PAY-{rng.getrandbits(48):012x}",
        })
        anomaly_ids["orphan_settlements"].append(rows[-1]["settlement_id"])

    rng.shuffle(rows)

    # ---- exact expected reconciliation outcome (ground truth for tests) ----
    dup_rows = len(anomaly_ids["duplicate_settlement_rows"])
    rounding = len(anomaly_ids["rounding_drift"])
    material = len(anomaly_ids["material_mismatch"])
    zero = len(anomaly_ids["settlement_zero_amount"])
    negative = len(anomaly_ids["settlement_negative_amount"])
    late = len(anomaly_ids["late_settlement"])
    inactive = len(anomaly_ids["policy_inactive_settlements"])
    orphans = len(anomaly_ids["orphan_settlements"])
    invalid = (len(anomaly_ids["settlement_missing_amount"])
               + len(anomaly_ids["settlement_malformed_date"])
               + len(anomaly_ids["settlement_missing_claim_id"]))

    mismatched = dup_rows + rounding + material + zero + negative + late + inactive + orphans + invalid
    # MISSING_SETTLEMENT = planted never-paid claims + claims whose only
    # settlement row lost its claim_id (payment cannot be tied to the claim).
    missing_settlement_total = (len(anomaly_ids["missing_settlements"])
                                + len(anomaly_ids["settlement_missing_claim_id_claims"]))
    anomaly_ids["expected_discrepancy_counts"] = {
        "DUPLICATE_SETTLEMENT": dup_rows,
        "MISSING_CLAIM": orphans,
        "MISSING_SETTLEMENT": missing_settlement_total,
        "ROUNDING_DRIFT": rounding,
        "AMOUNT_MISMATCH": material + zero,
        "LATE_SETTLEMENT": late,
        "POLICY_INACTIVE": inactive,
        "NEGATIVE_AMOUNT": negative,
        "INVALID_RECORD": invalid,
    }
    anomaly_ids["expected_total_settlements"] = len(rows)
    anomaly_ids["expected_mismatched_records"] = mismatched
    anomaly_ids["expected_matched_records"] = len(rows) - mismatched
    return rows, anomaly_ids


# --------------------------------------------------------------------------- #
# Writers
# --------------------------------------------------------------------------- #

def write_csv(path: Path, fieldnames: List[str], rows: List[Dict[str, Any]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            out = {}
            for k in fieldnames:
                v = row.get(k, "")
                if isinstance(v, Decimal):
                    v = f"{v:.2f}"
                out[k] = "" if v is None else v
            writer.writerow(out)


def main() -> None:
    ap = argparse.ArgumentParser(description="Synthetic claims data generator")
    ap.add_argument("--claims", type=int, default=150_000)
    ap.add_argument("--policies", type=int, default=2_000)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--out", type=str, default="data")
    args = ap.parse_args()

    rng = random.Random(args.seed)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    plan = AnomalyPlan(args.claims)

    print(f"[1/5] generating {args.policies} policies ...")
    policies = gen_policies(rng, args.policies)
    policy_map = {p["policy_id"]: p for p in policies}

    print(f"[2/5] generating {args.claims} claims (with messy rows) ...")
    claims, claim_anoms = gen_claims(rng, policies, plan, args.claims)

    print("[3/5] generating claim events (incl. invalid transitions) ...")
    events, invalid_events = gen_events(rng, claims, plan)

    print("[4/5] generating settlement batch rows ...")
    settlements, settlement_anoms = gen_settlements(rng, claims, policy_map, plan)

    print(f"[5/5] writing CSV + manifest to {out}/ ...")
    write_csv(out / "policies.csv",
              ["policy_id", "policyholder_name", "line_of_business", "coverage_limit",
               "deductible", "status", "effective_date", "expiry_date", "filing_window_days"],
              policies)
    write_csv(out / "claims.csv",
              ["claim_id", "policy_id", "claimant_ref", "amount_claimed", "currency",
               "loss_date", "submitted_at", "status", "source", "load_notes"],
              claims)
    write_csv(out / "claim_events.csv",
              ["event_id", "claim_id", "from_status", "to_status", "occurred_at",
               "actor", "note", "valid"],
              events)
    write_csv(out / "settlements.csv",
              ["settlement_id", "claim_id", "batch_id", "amount_paid", "settled_at",
               "payment_ref"],
              settlements)

    manifest = {
        "seed": args.seed,
        "generated_at": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "row_counts": {
            "policies": len(policies),
            "claims": len(claims),
            "claim_events": len(events),
            "settlements": len(settlements),
        },
        "claim_anomalies": claim_anoms,
        "settlement_anomalies": settlement_anoms,
        "invalid_transition_event_ids": [e["event_id"] for e in invalid_events],
        "constants": {
            "settlement_sla_days": SETTLEMENT_SLA_DAYS,
            "cutoff_date": CUTOFF.isoformat(),
            "valid_transitions": {k: sorted(v) for k, v in VALID_TRANSITIONS.items()},
            "batches": BATCH_IDS,
        },
    }
    (out / "anomalies_manifest.json").write_text(
        json.dumps(manifest, indent=2, default=str), encoding="utf-8")

    print("done.")
    print(f"  policies     : {len(policies):>7,}")
    print(f"  claims       : {len(claims):>7,}")
    print(f"  claim_events : {len(events):>7,}")
    print(f"  settlements  : {len(settlements):>7,}")
    print(f"  manifest     : {out / 'anomalies_manifest.json'}")


if __name__ == "__main__":
    main()
