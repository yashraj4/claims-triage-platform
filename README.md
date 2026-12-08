# Claims Triage & Settlement Reconciliation Platform

A claims-intake, deterministic-triage, and settlement-reconciliation system:

* **React frontend** — claims queue + intake, claim detail with per-check
  triage results, reconciliation report with discrepancy breakdown, filters,
  and an optional AI shift summary.
* **FastAPI + PostgreSQL backend** — idempotent claim intake, deterministic
  rule-based triage, SQL-driven settlement reconciliation, synthetic messy-data
  generator, pytest suite, and Locust load tests.
* **AI is used twice, never with authority over money**: as a build
  accelerator (scaffolding, tests, edge-case data) and as an optional
  `POST /api/v1/reconciliations/{run_id}/summary` shift summary that sees only
  aggregates — never raw PII, never the discrepancy table.

> **Money is `NUMERIC(18,2)` / Python `Decimal` end-to-end.** Amounts travel as
> JSON strings (`"12450.05"`), the frontend keeps them as strings, and display
> formatting never goes through `parseFloat`.

---

## Quick start

Prerequisites: Python 3.10+, PostgreSQL 17 running on `127.0.0.1:5432`
(trust auth for local dev), Node 20+.

```bash
# 1. backend deps
pip install -r requirements.txt

# 2. create schema + generate + load the synthetic dataset (602k rows, ~40 s)
python scripts/init_db.py
python scripts/generate_claims.py --claims 150000 --policies 2000 --seed 42 --out data
python scripts/load_data.py --data data

# 3. run the API
cd backend && python -m uvicorn app.main:app --host 127.0.0.1 --port 8000

# 4. run the UI (separate terminal) - proxies /api and /health to :8000
cd frontend && npm install && npm run dev      # http://localhost:5173
```

Verify:

```bash
python backend/tests/verify_ground_truth.py   # every planted anomaly found, no extras
cd backend && python -m pytest tests/ -q --ignore=tests/verify_ground_truth.py   # 107 passed
```

---

## API

Base path `/api/v1`. Errors always use the envelope
`{"error": {"code", "message", "details"}, "request_id"}`.

| Method | Path | Notes |
|---|---|---|
| `POST` | `/claims` | Idempotent intake. `Idempotency-Key` header (or body field). `201` first time, `200` + `idempotent_replay: true` on replay, `409 IDEMPOTENCY_KEY_CONFLICT` if the same key is reused with a different body. |
| `GET` | `/claims` | `page`, `limit`, `status` (comma-separated), `q` (substring on claim/policy id). |
| `GET` | `/claims/{id}` | Claim + last triage + full status history (invalid legacy transitions included). |
| `POST` | `/claims/{id}/triage` | Deterministic triage. `409 INVALID_STATUS_TRANSITION` on `APPROVED`/`REJECTED`. |
| `GET` | `/claims/{id}/triage` | Stored triage result. |
| `POST` | `/reconciliations/run` | Full sweep of staged settlement batches → `201`. Optional `{batch_id}` scopes to one batch. |
| `POST` | `/reconciliations/upload` | CSV settlement upload (50 MB cap); malformed rows become `INVALID_RECORD`, never dropped. |
| `GET` | `/reconciliations/runs` | Recent runs. |
| `GET` | `/reconciliations/{run_id}/report` | Filters: `discrepancy_type`, `claim_id`, `batch_id`, `min_abs_delta`, `limit`, `offset`. |
| `POST` | `/reconciliations/{run_id}/summary` | **Optional AI summary.** PII-free aggregate payload; falls back to a deterministic template when no usable key. |
| `GET` | `/health`, `/api/v1/health` | Liveness. |

### Triage rules

Every rule runs (never short-circuits), each returns `PASS` / `FLAG` / `FAIL`
with a message, and the decision is derived mechanically:

```
any FAIL  -> REJECTED
any FLAG  -> UNDER_REVIEW   (never downgrades a claim already UNDER_REVIEW)
else      -> VALIDATED
```

Checks: `POLICY_EXISTS`, `LOSS_DATE_VALID`, `POLICY_ACTIVE_AT_LOSS`,
`FILING_WINDOW`, `AMOUNT_VALID`, `COVERAGE_LIMIT`, `DUPLICATE_CLAIM`,
`INTAKE_DATA_QUALITY`.

### Reconciliation discrepancy types

`DUPLICATE_SETTLEMENT`, `MISSING_CLAIM`, `MISSING_SETTLEMENT`,
`ROUNDING_DRIFT` (|Δ| ≤ 0.05), `AMOUNT_MISMATCH`, `LATE_SETTLEMENT` (> 30-day
SLA), `POLICY_INACTIVE`, `NEGATIVE_AMOUNT`, `INVALID_RECORD`.

`delta` is computed in SQL as `NUMERIC`, and classification
(`classify_settlement_row`) is a pure Python function over exact decimals —
so the same row always classifies the same way, and the report is reproducible.

---

## Repository layout

```
scripts/            generate_claims.py, init_db.py, load_data.py
backend/sql/        001_schema.sql (NUMERIC money, partial/trigram indexes)
backend/app/        config, db, errors, models, schemas, bootstrap
backend/app/api/    claims.py, reconciliations.py
backend/app/services/  rules, triage, staging, reconciliation, ai_summary
backend/tests/      107 fast pytest tests + opt-in slow ground-truth test
                    (test_ground_truth_slow.py, RUN_SLOW_TESTS=1) and the
                    verify_ground_truth.py CLI, sharing tests/ground_truth.py
frontend/src/       App.jsx, views/{ClaimsView,ReconciliationView}.jsx,
                    api.js, lib/format.js (string-only money formatting)
loadtest/           run_locust.py (gevent-safe wrapper), locustfile.py, compare.py
data/               generated CSVs + anomalies_manifest.json  (git-ignored)
BENCHMARKS.md       real before/after numbers and the bugs caught
```

---

## Testing

```bash
cd backend
python -m pytest tests/ -q --ignore=tests/verify_ground_truth.py   # fast: 107 passed, 4 skipped, ~15 s
python tests/verify_ground_truth.py                                # slow: full sweep vs manifest

# the same ground-truth check as an opt-in test (skipped by default):
RUN_SLOW_TESTS=1 python -m pytest tests/test_ground_truth_slow.py -v
```

The fixture reconciliation asserts **exact** discrepancy counts for 14 planted
rows, so any change to classification or SQL that shifts a single row fails the
suite. Summary tests pin `Settings` so no test ever touches the network. The
slow ground-truth test shares its comparison logic with
`verify_ground_truth.py` (`tests/ground_truth.py`), so the CLI and the test
cannot drift apart.

### Load test

```bash
python loadtest/run_locust.py --headless -u 40 -t 60s -r 8 \
    --csv loadtest/results/final --html loadtest/results/final.html
python loadtest/compare.py loadtest/results/baseline_stats.csv loadtest/results/final_stats.csv
```

`run_locust.py` exists because importing `locust` directly crashes here —
gevent must monkey-patch the stdlib first. Measured results and the full
tuning log are in [BENCHMARKS.md](BENCHMARKS.md):

> **41.5 → 75.8 req/s, p95 2,100 → 480 ms, p99 3,800 → 620 ms, 0 failures**
> (40 users, 60 s). Reconciliation sweep: **2,339 ms** over 52,519 rows with
> p95 chunk latency 327 ms.

---

## Configuration

| Env var | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | `postgresql+psycopg2://postgres@127.0.0.1:5432/claims_qa` | DB connection |
| `RECONCILIATION_CHUNK_SIZE` | `10000` | Rows fetched per reconciliation chunk |
| `SETTLEMENT_SLA_DAYS` | `30` | Late-settlement threshold |
| `ROUNDING_TOLERANCE` | `0.05` | \|Δ\| at or below ⇒ `ROUNDING_DRIFT` |
| `AMOUNT_SANITY_CAP` | `100000000.00` | Above ⇒ flagged, not rejected |
| `DB_PARALLEL_WORKERS` | `0` | Per-connection `max_parallel_workers_per_gather`. `0` wins on this workload (Windows process-launch cost); set `-1` for the server default on Linux. See BENCHMARKS §4.3 |
| `AI_API_KEY` / `OPENAI_API_KEY` | *(empty)* | Enables the LLM summary; without it the endpoint uses the deterministic fallback |
| `AI_BASE_URL` / `AI_MODEL` / `AI_TIMEOUT_SECONDS` | `https://api.openai.com/v1` / `gpt-4o-mini` / `20` | LLM endpoint tuning |

---

## Design decisions

* **Rules and SQL own all money math.** AI-generated code was reviewed, never
  trusted blind: every `DECIMAL`/`NUMERIC` path, every `EXPLAIN ANALYZE`, every
  classification boundary (0.05 vs 0.06) is asserted by tests.
* **Idempotency before throughput.** Intake is keyed on a content hash, so a
  retried POST cannot double-create a claim.
* **Reconciliation is chunked and bounded.** 10k rows per chunk keeps memory
  flat and gives real p50/p95/p99 chunk latency instead of one opaque number.
* **The AI summary is opt-in and PII-free.** It receives counts, totals, and
  bucket names — no claim ids, no claimant refs, no raw amounts per record. If
  it fails, the report is still complete and correct.
* **Ground truth is machine-checked.** The generator emits
  `anomalies_manifest.json` with expected counts per discrepancy type, and
  `verify_ground_truth.py` fails loudly on any mismatch — which is how the two
  generator bugs in BENCHMARKS §3.2/§3.3 were found.
