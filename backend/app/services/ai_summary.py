"""Bounded AI summary endpoint support (Step D).

The raw discrepancy table is always produced by deterministic SQL + rules.
This module only *summarizes* what the rules already found:

* the payload is aggregated counts + a handful of sample rows;
* sample rows carry claim_id / settlement_id / amounts only - never
  claimant_ref, names, or any raw PII;
* all numbers are pre-computed by SQL and formatted as strings, so the LLM
  rephrases them instead of doing money math;
* without an API key (or on any provider error) a deterministic template
  summarizer produces the same shape from the same numbers.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional

import httpx
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..config import settings
from ..models import ReconciliationRun

MAX_SAMPLE_ROWS = 8
SYSTEM_PROMPT = (
    "You are an insurance claims operations analyst. You write concise shift "
    "summaries for adjusters. Only restate the figures provided in the user "
    "message - never invent, recompute, or round them. Plain text, at most "
    "120 words, no preamble, no markdown headers."
)


def _fmt_amount(value: Optional[Decimal]) -> str:
    if value is None:
        return "n/a"
    return str(value.quantize(Decimal("0.01")))


def build_payload(session: Session, run_id: str) -> dict[str, Any]:
    """Aggregate stats + PII-free sample rows for the summarizer."""
    run = session.get(ReconciliationRun, run_id)
    if run is None:
        raise KeyError(run_id)

    by_type = session.execute(text("""
        SELECT discrepancy_type, count(*) AS n
        FROM reconciliation_discrepancies
        WHERE run_id = :run_id
        GROUP BY discrepancy_type
        ORDER BY n DESC
    """), {"run_id": run_id}).mappings().all()

    by_batch = session.execute(text("""
        SELECT batch_id, count(*) AS n
        FROM reconciliation_discrepancies
        WHERE run_id = :run_id AND batch_id IS NOT NULL
        GROUP BY batch_id
        ORDER BY n DESC
        LIMIT 4
    """), {"run_id": run_id}).mappings().all()

    samples = session.execute(text("""
        SELECT settlement_id, claim_id, batch_id, discrepancy_type,
               expected_amount, actual_amount, delta
        FROM reconciliation_discrepancies
        WHERE run_id = :run_id
        ORDER BY abs(delta) DESC NULLS LAST, id ASC
        LIMIT :n
    """), {"run_id": run_id, "n": MAX_SAMPLE_ROWS}).mappings().all()

    return {
        "run_id": run_id,
        "batch_scope": run.batch_id or "all staged batches",
        "total_records": run.total_records,
        "matched_records": run.matched_records,
        "mismatched_records": run.mismatched_records,
        "duplicate_claim_ids": run.duplicate_claim_ids,
        "amount_discrepancies": run.amount_discrepancies,
        "p95_chunk_ms": run.p95_ms,
        "duration_ms": run.duration_ms,
        "counts_by_type": {r["discrepancy_type"]: int(r["n"]) for r in by_type},
        "top_batches": {r["batch_id"]: int(r["n"]) for r in by_batch},
        # PII-free: identifiers + money only
        "sample_rows": [
            {
                "settlement_id": r["settlement_id"],
                "claim_id": r["claim_id"],
                "batch_id": r["batch_id"],
                "type": r["discrepancy_type"],
                "expected": _fmt_amount(r["expected_amount"]),
                "actual": _fmt_amount(r["actual_amount"]),
                "delta": _fmt_amount(r["delta"]),
            }
            for r in samples
        ],
    }


def deterministic_summary(payload: dict[str, Any]) -> str:
    """Fallback summarizer - template-driven, same numbers, zero network."""
    counts = payload["counts_by_type"]
    total = payload["total_records"]
    mismatched = payload["mismatched_records"]
    pct = (mismatched / total * 100) if total else 0.0
    parts = [
        f"Reconciliation {payload['run_id']} over {payload['batch_scope']}: "
        f"{total:,} records checked, {payload['matched_records']:,} matched, "
        f"{mismatched:,} mismatched ({pct:.1f}%)."
    ]
    if counts:
        breakdown = ", ".join(
            f"{k} x{v}" for k, v in sorted(counts.items(), key=lambda kv: -kv[1]))
        parts.append(f"Breakdown: {breakdown}.")
    if payload["top_batches"]:
        batch, n = next(iter(payload["top_batches"].items()))
        parts.append(f"Hottest batch {batch} with {n} discrepancies.")
    if payload["duplicate_claim_ids"]:
        parts.append(
            f"{payload['duplicate_claim_ids']} duplicate claim IDs require a "
            "payment hold before any further release.")
    drift = counts.get("ROUNDING_DRIFT", 0)
    if drift:
        parts.append(
            f"{drift} rounding drifts (<= 0.05 INR) are auto-clearable; "
            "the remaining amount discrepancies need manual settlement review.")
    if payload.get("p95_chunk_ms") is not None:
        parts.append(
            f"Batch p95 chunk latency {payload['p95_chunk_ms']} ms, "
            f"total duration {payload['duration_ms']} ms.")
    return " ".join(parts)


def call_llm(payload: dict[str, Any]) -> tuple[str, str]:
    """Synchronous OpenAI-compatible chat call. Raises on any failure."""
    body = {
        "model": settings.ai_model,
        "temperature": 0,
        "max_tokens": 300,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user",
             "content": "Summarize this reconciliation run for the shift log:\n"
                        + json.dumps(payload, ensure_ascii=True, default=str)},
        ],
    }
    with httpx.Client(base_url=settings.ai_base_url,
                      timeout=settings.ai_timeout_seconds) as client:
        resp = client.post(
            "/chat/completions",
            json=body,
            headers={"Authorization": f"Bearer {settings.ai_api_key}"},
        )
        resp.raise_for_status()
        data = resp.json()
    text_out = data["choices"][0]["message"]["content"].strip()
    if not text_out:
        raise ValueError("empty completion from model")
    return text_out, settings.ai_model


def summarize_run(session: Session, run_id: str) -> dict[str, Any]:
    payload = build_payload(session, run_id)
    warnings: list[str] = []
    source = "deterministic"
    model: Optional[str] = None
    summary_text: Optional[str] = None

    if settings.ai_api_key:
        try:
            summary_text, model = call_llm(payload)
            source = "llm"
        except Exception as exc:  # noqa: BLE001 - provider errors must not 500
            warnings.append(f"llm_unavailable: {type(exc).__name__}: {exc}"[:300])
    else:
        warnings.append("no AI_API_KEY configured - used deterministic summarizer")

    if summary_text is None:
        summary_text = deterministic_summary(payload)

    return {
        "run_id": run_id,
        "source": source,
        "model": model,
        "summary_text": summary_text,
        "word_count": len(summary_text.split()),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "warnings": warnings,
        # Echo what the summarizer was allowed to see (auditability).
        "input_payload": payload,
    }
