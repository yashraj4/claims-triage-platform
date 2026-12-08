-- =====================================================================
-- 001_schema.sql - Claims Triage & Settlement Reconciliation Platform
--
-- Conventions:
--   * Currency is NUMERIC(18,2) everywhere. NEVER float/double for money.
--   * Timestamps are TIMESTAMPTZ; dates are DATE.
--   * Claim status transitions are validated in the service layer against
--     the transition table also documented here (kept deterministic).
--   * Raw intake columns (load_notes / raw record) preserve whatever the
--     source feed sent so triage can flag it instead of silently coercing.
-- =====================================================================

BEGIN;

-- ---------------------------------------------------------------------
-- Policies: coverage reference data
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS policies (
    policy_id           TEXT PRIMARY KEY,
    policyholder_name   TEXT        NOT NULL,
    line_of_business    TEXT        NOT NULL
                        CHECK (line_of_business IN ('MOTOR','HEALTH','PROPERTY','LIFE')),
    coverage_limit      NUMERIC(18,2) NOT NULL CHECK (coverage_limit >= 0),
    deductible          NUMERIC(18,2) NOT NULL DEFAULT 0 CHECK (deductible >= 0),
    status              TEXT        NOT NULL
                        CHECK (status IN ('ACTIVE','EXPIRED','CANCELLED','PENDING')),
    effective_date      DATE        NOT NULL,
    expiry_date         DATE        NOT NULL,
    filing_window_days  INTEGER     NOT NULL DEFAULT 365 CHECK (filing_window_days > 0),
    CHECK (expiry_date >= effective_date),
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_policies_status        ON policies (status);
CREATE INDEX IF NOT EXISTS idx_policies_status_window ON policies (status, effective_date, expiry_date);

-- ---------------------------------------------------------------------
-- Claims: the adjuster queue
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS claims (
    claim_id            TEXT PRIMARY KEY,
    policy_id           TEXT REFERENCES policies (policy_id) ON DELETE SET NULL,
    claimant_ref        TEXT        NOT NULL,          -- synthetic token, no raw PII
    amount_claimed      NUMERIC(18,2),                 -- nullable: messy intake rows
    currency            TEXT        NOT NULL DEFAULT 'INR' CHECK (currency = 'INR'),
    loss_date           DATE,                          -- nullable / malformed in source
    submitted_at        TIMESTAMPTZ NOT NULL,
    status              TEXT        NOT NULL DEFAULT 'SUBMITTED'
                        CHECK (status IN ('SUBMITTED','VALIDATED','UNDER_REVIEW','APPROVED','REJECTED')),
    source              TEXT        NOT NULL DEFAULT 'API',
    -- Idempotency: one row per client-supplied key; request_hash detects
    -- key reuse with a *different* payload (409 in the API layer).
    idempotency_key     TEXT,
    request_hash        TEXT,
    load_notes          TEXT        NOT NULL DEFAULT '',  -- raw ETL data-quality notes
    last_triage         JSONB,                           -- last deterministic triage result
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_claims_idempotency_key
    ON claims (idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_claims_status_submitted ON claims (status, submitted_at DESC);
CREATE INDEX IF NOT EXISTS idx_claims_policy           ON claims (policy_id);
CREATE INDEX IF NOT EXISTS idx_claims_loss_date        ON claims (loss_date);
-- Default queue ordering is `ORDER BY submitted_at DESC` with no status filter,
-- which (status, submitted_at) cannot serve - it forced a parallel seq scan +
-- sort (81 ms on 150k rows, see BENCHMARKS.md).  This index makes the unfiltered
-- first page an index scan.
CREATE INDEX IF NOT EXISTS idx_claims_submitted ON claims (submitted_at DESC);
-- Covering index for the reconciliation expected-settlement scan:
--   WHERE status = 'APPROVED' AND amount_claimed > 0 AND load_notes = ''
CREATE INDEX IF NOT EXISTS idx_claims_approved_settlement_scan
    ON claims (claim_id) INCLUDE (amount_claimed, loss_date, policy_id, submitted_at)
    WHERE status = 'APPROVED';

-- Substring search (`q=` filter uses ILIKE '%term%') cannot use a btree; a
-- trigram GIN index turns the 181 ms parallel seq scan into a bitmap scan.
-- Requires the pg_trgm extension (bundled with PostgreSQL).
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE INDEX IF NOT EXISTS idx_claims_claim_id_trgm
    ON claims USING gin (claim_id gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_claims_policy_id_trgm
    ON claims USING gin (policy_id gin_trgm_ops);

-- ---------------------------------------------------------------------
-- Claim events: append-only status history (incl. invalid transitions
-- recorded by the legacy feed - triage validates them against
-- VALID_TRANSITIONS in the service layer).
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS claim_events (
    event_id        TEXT PRIMARY KEY,
    claim_id        TEXT NOT NULL REFERENCES claims (claim_id) ON DELETE CASCADE,
    from_status     TEXT,
    to_status       TEXT NOT NULL,
    occurred_at     TIMESTAMPTZ NOT NULL,
    actor           TEXT NOT NULL DEFAULT 'system',
    note            TEXT NOT NULL DEFAULT '',
    valid           BOOLEAN NOT NULL DEFAULT TRUE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_claim_events_claim_time ON claim_events (claim_id, occurred_at);

-- ---------------------------------------------------------------------
-- Settlement records: raw landing zone for incoming settlement batches.
-- Raw columns stay TEXT; parsed columns are strict (NULL when invalid) so
-- reconciliation math never touches a malformed value.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS settlement_records (
    id              BIGSERIAL PRIMARY KEY,
    settlement_id   TEXT        NOT NULL,
    claim_id        TEXT,
    batch_id        TEXT        NOT NULL,
    amount_paid     NUMERIC(18,2),                -- NULL when raw was invalid
    settled_at      TIMESTAMPTZ,                  -- NULL when raw was invalid
    payment_ref     TEXT,
    raw_amount      TEXT,                         -- exactly what the feed sent
    raw_settled_at  TEXT,
    load_status     TEXT        NOT NULL DEFAULT 'VALID'
                    CHECK (load_status IN ('VALID','INVALID')),
    load_error      TEXT,
    loaded_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (batch_id, settlement_id)
);

CREATE INDEX IF NOT EXISTS idx_settlements_claim  ON settlement_records (claim_id);
CREATE INDEX IF NOT EXISTS idx_settlements_batch  ON settlement_records (batch_id);
CREATE INDEX IF NOT EXISTS idx_settlements_loaded ON settlement_records (loaded_at);
-- Partial index used by the duplicate-payment detection query.
CREATE INDEX IF NOT EXISTS idx_settlements_claim_valid
    ON settlement_records (claim_id, settlement_id)
    WHERE load_status = 'VALID' AND claim_id IS NOT NULL;

-- ---------------------------------------------------------------------
-- Reconciliation runs: one row per batch execution + its metrics
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS reconciliation_runs (
    run_id              TEXT PRIMARY KEY,
    batch_id            TEXT,                       -- NULL = all staged batches
    status              TEXT NOT NULL DEFAULT 'RUNNING'
                        CHECK (status IN ('RUNNING','COMPLETED','FAILED')),
    started_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at         TIMESTAMPTZ,
    duration_ms         INTEGER,
    total_records       INTEGER NOT NULL DEFAULT 0,
    matched_records     INTEGER NOT NULL DEFAULT 0,
    mismatched_records  INTEGER NOT NULL DEFAULT 0,
    duplicate_claim_ids INTEGER NOT NULL DEFAULT 0,
    amount_discrepancies INTEGER NOT NULL DEFAULT 0,
    -- per-chunk latency samples (JSON array of ms) + derived percentiles
    chunk_latencies_ms  JSONB,
    p50_ms              INTEGER,
    p95_ms              INTEGER,
    p99_ms              INTEGER,
    phase_timings_ms    JSONB,                     -- {"stage":..,"match":..,"persist":..}
    triggered_by        TEXT NOT NULL DEFAULT 'api',
    error               TEXT
);

CREATE INDEX IF NOT EXISTS idx_runs_started ON reconciliation_runs (started_at DESC);

-- ---------------------------------------------------------------------
-- Discrepancies: one row per (record, discrepancy type). The raw table is
-- fully deterministic - the optional AI endpoint only *summarizes* it.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS reconciliation_discrepancies (
    id                BIGSERIAL PRIMARY KEY,
    run_id            TEXT NOT NULL REFERENCES reconciliation_runs (run_id) ON DELETE CASCADE,
    record_kind       TEXT NOT NULL DEFAULT 'SETTLEMENT'
                      CHECK (record_kind IN ('SETTLEMENT','CLAIM')),
    settlement_id     TEXT,
    claim_id          TEXT,
    batch_id          TEXT,
    discrepancy_type  TEXT NOT NULL
                      CHECK (discrepancy_type IN (
                          'DUPLICATE_SETTLEMENT','MISSING_CLAIM','MISSING_SETTLEMENT',
                          'ROUNDING_DRIFT','AMOUNT_MISMATCH','LATE_SETTLEMENT',
                          'POLICY_INACTIVE','NEGATIVE_AMOUNT','INVALID_RECORD')),
    expected_amount   NUMERIC(18,2),
    actual_amount     NUMERIC(18,2),
    delta             NUMERIC(18,2),
    detail            JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- a record cannot be flagged twice for the same type within one run
    CONSTRAINT uq_disc_unique UNIQUE NULLS NOT DISTINCT
        (run_id, settlement_id, claim_id, record_kind, discrepancy_type)
);

CREATE INDEX IF NOT EXISTS idx_disc_run_type ON reconciliation_discrepancies (run_id, discrepancy_type);
CREATE INDEX IF NOT EXISTS idx_disc_run      ON reconciliation_discrepancies (run_id);
CREATE INDEX IF NOT EXISTS idx_disc_claim    ON reconciliation_discrepancies (claim_id);

COMMIT;
