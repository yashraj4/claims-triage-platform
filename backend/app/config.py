"""Application settings - plain env lookup, no extra dependencies."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    database_url: str = field(
        default_factory=lambda: os.getenv(
            "DATABASE_URL", "postgresql+psycopg2://postgres@127.0.0.1:5432/claims_qa"
        )
    )
    # Reconciliation chunk size - tuned in BENCHMARKS.md.
    reconciliation_chunk_size: int = field(default_factory=lambda: _int("RECONCILIATION_CHUNK_SIZE", 10_000))
    # Max inline records accepted by POST /reconciliations/run.
    max_inline_records: int = field(default_factory=lambda: _int("MAX_INLINE_RECORDS", 50_000))
    # Settlement SLA: settled_at must be <= submitted_at + SLA days.
    settlement_sla_days: int = field(default_factory=lambda: _int("SETTLEMENT_SLA_DAYS", 30))
    # Deterministic amount tolerance: |delta| <= tolerance => ROUNDING_DRIFT.
    rounding_tolerance: str = field(default_factory=lambda: os.getenv("ROUNDING_TOLERANCE", "0.05"))
    # Sanity cap for a single claim amount (flagged, not rejected).
    amount_sanity_cap: str = field(default_factory=lambda: os.getenv("AMOUNT_SANITY_CAP", "100000000.00"))

    # Optional AI summary (Step D). Without a key the endpoint falls back to a
    # deterministic template summarizer - the raw discrepancy table never
    # depends on an LLM.
    ai_api_key: str = field(default_factory=lambda: os.getenv("AI_API_KEY", os.getenv("OPENAI_API_KEY", "")))
    ai_base_url: str = field(default_factory=lambda: os.getenv("AI_BASE_URL", "https://api.openai.com/v1"))
    ai_model: str = field(default_factory=lambda: os.getenv("AI_MODEL", "gpt-4o-mini"))
    ai_timeout_seconds: float = field(default_factory=lambda: float(os.getenv("AI_TIMEOUT_SECONDS", "20")))


settings = Settings()
