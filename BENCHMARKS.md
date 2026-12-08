# BENCHMARKS & Debugging Log

Every number below was measured on this machine (Windows, PostgreSQL 17,
local 127.0.0.1, `claims_qa` loaded with 602,330 rows). Nothing is estimated.

Reproduce with:

```bash
python scripts/init_db.py
python scripts/load_data.py --data data
python backend/tests/verify_ground_truth.py        # correctness
python loadtest/run_locust.py --headless -u 40 -t 60s -r 8 \
    --csv loadtest/results/final --html loadtest/results/final.html
python loadtest/compare.py loadtest/results/baseline_stats.csv loadtest/results/final_stats.csv
```

Raw evidence: `loadtest/results/*_stats.csv` (baseline / tuned / final runs).

---

## 1. Dataset & load

| Table | Rows | Load time |
|---|---:|---:|
| policies | 2,000 | 0.08 s |
| claims | 150,060 | 12.36 s |
| claim_events | 397,751 | 21.93 s |
| settlement_records | 52,519 | 3.97 s |
| **total** | **602,330** | **38.35 s** (15,674 rows/s) + `ANALYZE` |

Generator: `python scripts/generate_claims.py --claims 150000 --policies 2000 --seed 42`
(deterministic — same seed, same bytes, same manifest).

---

## 2. Correctness gate (the number that matters)

`python backend/tests/verify_ground_truth.py` — full unscoped reconciliation over
52,519 settlement rows compared against `data/anomalies_manifest.json`:

```
type                      expected    actual  ok
AMOUNT_MISMATCH                150       150  YES
DUPLICATE_SETTLEMENT            75        75  YES
INVALID_RECORD                 113       113  YES
LATE_SETTLEMENT                150       150  YES
MISSING_CLAIM                   68        68  YES
MISSING_SETTLEMENT             135       135  YES
NEGATIVE_AMOUNT                 22        22  YES
POLICY_INACTIVE                 45        45  YES
ROUNDING_DRIFT                 180       180  YES

total      expected  52519  actual  52519  YES
matched    expected  51716  actual  51716  YES
mismatched expected    803  actual    803  YES

GROUND TRUTH VERIFIED: every planted anomaly found, no extras.
```

Test suite: **107 passed, 4 skipped in ~14.5 s**
(`cd backend; python -m pytest tests/ -q --ignore=tests/verify_ground_truth.py`;
the 4 skipped are the opt-in ground-truth tests — enable with `RUN_SLOW_TESTS=1`,
they then pass in 2.9 s).

---

## 3. Bugs actually caught while building (with the evidence)

### 3.1 `COPY` died on `load_notes NOT NULL`

```
psycopg2.errors.NotNullViolation: null value in column "load_notes" ... violates not-null constraint
DETAIL:  COPY claims, line 1: "CLM-00000001,...,SUBMITTED,API,"
```

`COPY ... NULL ''` maps the empty `load_notes` field to SQL `NULL`, but the
column is `NOT NULL` — and the post-COPY `UPDATE ... SET load_notes = ''`
normalization never ran because the COPY aborted first.

**Fix** (`scripts/load_data.py`): write a sentinel `__NO_NOTES__` during COPY,
normalize it back to `''` immediately afterwards. Rows with real ETL notes are
untouched.

### 3.2 Planted `LATE_SETTLEMENT` anomalies silently vanished (138 vs 150)

First ground-truth run reported `LATE_SETTLEMENT expected 150 actual 138`.

Cause: `clamp_settlement_date()` caps settlement dates at the data cutoff
(2026-12-07). 12 "late" rows were planted on claims submitted less than 31
days before the cutoff, so the clamp pulled them *inside* the 30-day SLA —
the planted anomaly was no longer anomalous.

**Fix** (`scripts/generate_claims.py`): late rows are only assigned to claims
submitted ≥ 31 days before the cutoff, so `submitted + 31d ≤ cutoff` always
holds. Caught by the manifest assertion, not by eyeballing.

### 3.3 `MISSING_SETTLEMENT` under-counted (135 vs 105)

30 settlement rows are planted with an empty `claim_id` (invalid-record
anomaly). The claim they were meant to pay therefore has **no identifiable
settlement**, so the platform correctly flags it as `MISSING_SETTLEMENT` too —
but the manifest only counted the 105 never-paid claims.

**Fix**: `expected MISSING_SETTLEMENT = planted never-paid + settlement_missing_claim_id_claims`
(105 + 30 = 135). Pre-checked against the CSVs before reloading:

```
planted missing not eligible: 0 []
miss-cid claims not eligible: 0 []
overlap missing/misscid: set()
misscid claims with another settlement row: 0 []
```

### 3.4 Frontend summary card stuck on "Generating…"

`useState({ loading: true })` with no request fired on mount → the button was
permanently disabled. Fixed to `loading: false` in both the initial state and
the `runId` reset effect. Verified in the browser: button reads `Generate`,
click returns `deterministic fallback · 77 words`.

### 3.5 The AI key in this environment is dead (not a code bug)

```
401 {"error": {"message": "Incorrect API key provided: sk-proj-****...K6kA"}}
```

Verified independently with a raw `urllib` call to `api.openai.com` — same 401.
The endpoint behaved exactly as designed: returned a deterministic fallback
summary (77 words, all aggregates correct) with
`warnings: ["llm_unavailable: HTTPStatusError: ... 401 Unauthorized ..."]`,
and the UI shows the `deterministic fallback` badge. The raw discrepancy table
never depended on the LLM. Tests monkeypatch `ai_summary.settings`, so no test
touches the network.

### 3.6 Load-test harness bugs (mine, not the server's)

* `import locust` directly → `RecursionError` on this machine. gevent must
  monkey-patch the stdlib first. **Fix**: `loadtest/run_locust.py` does
  `from gevent import monkey; monkey.patch_all()` before anything else.
* Locust has **no positional locustfile argument** — only `-f/--locustfile`.
  Passing a path as a bare argument gives `Could not find 'locustfile.py'`.
* Baseline run reported **8 failures** on `POST /reconciliations/run`. Those
  were my assertion expecting `200` while the API correctly returns `201
  Created`. Harness fixed to accept the real contract (201 new run, 200
  idempotent replay with `idempotent_replay: true`) — the final run has **0
  failures**.

---

## 4. Query tuning — `EXPLAIN ANALYZE` before/after

### 4.1 `q=` substring search: **181.5 ms → 8.0 ms (22.7×)**

`ILIKE '%term%'` cannot use a btree. Before:

```
Parallel Seq Scan on claims  (actual rows=1 loops=3)
  Filter: ((claim_id ~~* '%00025756%') OR (policy_id ~~* '%00025756%'))
  Rows Removed by Filter: 50048
  Buffers: shared hit=5566
Execution Time: 181.545 ms
```

After `CREATE EXTENSION pg_trgm` + GIN indexes on `claim_id`/`policy_id`:

```
Bitmap Heap Scan on claims  (actual rows=1 loops=1)
  -> BitmapOr
       -> Bitmap Index Scan on idx_claims_claim_id_trgm
       -> Bitmap Index Scan on idx_claims_policy_id_trgm
  Buffers: shared hit=66
Execution Time: 8.002 ms
```

### 4.2 Unfiltered queue page: **81.5 ms → 4.4 ms (18.6×)**

`ORDER BY submitted_at DESC LIMIT 25 OFFSET 1050` could not use
`idx_claims_status_submitted` (leading column is `status`) — it did a parallel
seq scan + top-N sort (`Execution Time: 81.475 ms`, 5,640 buffers).

Added `idx_claims_submitted ON claims (submitted_at DESC)`:

```
Index Scan using idx_claims_submitted on claims
  Buffers: shared hit=987 read=5
Execution Time: 4.383 ms
```

### 4.3 Exact `count(*)`: stale visibility map, then a bad parallel plan

After the `COPY` load, `count(*)` showed **941 heap fetches** (visibility map
not set) — `VACUUM (VERBOSE, ANALYZE) claims` → **0 heap fetches**, buffers
1,241 → 310.

It was still 63 ms, though. The planner chose a *parallel* plan:

| Plan | Execution Time |
|---|---:|
| Parallel index-only (2 workers), 310 buffers | 63.453 ms |
| Serial index-only, same 310 buffers, 0 heap fetches | **16.820 ms** |

On Windows the per-query backend process-launch cost dominates and the hot
queries are small index scans that do not parallelize well. Measured the same
for the reconciliation window query — parallel 428.3 ms vs serial 435.8 ms
(noise, i.e. parallelism was never helping there either):

```
EXPLAIN (ANALYZE) SELECT ... ROW_NUMBER() OVER (PARTITION BY claim_id ...)
  parallel: Execution Time: 428.317 ms
  serial  : Execution Time: 435.825 ms
```

**Fix**: `DB_PARALLEL_WORKERS` (default `0`, set per connection in
`backend/app/db.py`). Override with e.g. `DB_PARALLEL_WORKERS=-1` to restore
the server default — the trade-off reverses on Linux, so it is configurable
rather than hard-coded.

### 4.4 Deep report offsets are *not* a problem

Concern raised by the load test (reads at `offset=9250` showed 830–1,400 ms
under load). Measured in isolation:

```
EXPLAIN (ANALYZE) ... WHERE run_id = (...) ORDER BY abs(delta) DESC LIMIT 50 OFFSET 9000
  Bitmap Heap Scan on reconciliation_discrepancies
  Execution Time: 2.054 ms
```

The spikes were contention with concurrently-triggered reconciliation runs,
not the offset. Documented rather than "fixed" — no change made.

---

## 5. Reconciliation run performance

Full unscoped sweep over 52,519 settlement rows, 6 chunks of 10,000:

| Stage of work | duration | p50/p95/p99 chunk | phases (duplicates / chunked / missing / summary) |
|---|---:|---|---|
| First full run (cold) | 3,370 ms | 395/734/734 ms | 581 / 2,546 / 200 / 17 ms |
| After generator fixes + reload | 2,713 ms | 351/367/367 ms | 532 / 1,977 / 163 / 19 ms |
| After `VACUUM` + `DB_PARALLEL_WORKERS=0` | **2,339 ms** | **313/327/327 ms** | 434 / 1,754 / 123 / 13 ms |

Chunk size 10,000 (`RECONCILIATION_CHUNK_SIZE`) is the default; per-row SQL
fetch keeps `delta` computed in `NUMERIC`, never float.

---

## 6. End-to-end load test (40 users, 60 s, ramp 8/s)

Identical workload mix for all runs: 6 parts claims reads, 3 parts
intake+triage, 1 part reconciliation (report reads + rare full runs).

### Headline

| | baseline | tuned (indexes) | **final** |
|---|---:|---:|---:|
| requests | 2,516 | 2,951 | **4,529** |
| failures | 8 † | 0 | **0** |
| throughput | 41.5 req/s | 50.0 req/s | **75.8 req/s** |
| avg latency | 660 ms | 504 ms | **248 ms** |
| p50 | 360 ms | 460 ms | **210 ms** |
| p95 | 2,100 ms | 930 ms | **480 ms** |
| p99 | 3,800 ms | 1,400 ms | **620 ms** |

† the 8 baseline failures were the harness 200-vs-201 bug described in §3.6,
not server errors.

**41.5 → 75.8 req/s (+83%), p95 2,100 → 480 ms (−77%), p99 3,800 → 620 ms (−84%).**

### Per endpoint category (avg / p95, ms)

| Category | baseline | final |
|---|---|---|
| search `q=` | 2,596 / 5,700 | **262 / 700** |
| claims page | 581 / 3,700 | **248 / 750** |
| claims list | 433 / 1,300 | **227 / 470** |
| claim detail | 409 / 2,200 | **232 / 750** |
| report read | 455 / 2,000 | **241 / 630** |
| triage | 377 / 2,200 | **233 / 710** |
| runs list | 237 / 550 | 247 / 500 |
| run trigger | 12,020 / 17,000 | **5,308 / 5,900** |

`run trigger` is a full 52,519-row sweep executed *concurrently* with other
work — a single idle run is 2,339 ms (§5).

### Single-user sequential probe (no contention, 12 samples each)

| Endpoint | after indexes | **after `DB_PARALLEL_WORKERS=0`** |
|---|---:|---:|
| `/claims?page=1` (unfiltered) | 92.4 ms p50 | **26.0 ms p50** |
| `/claims?page=100` | 90.3 ms p50 | **26.4 ms p50** |
| `/claims?status=UNDER_REVIEW` | 17.5 ms p50 | 17.3 ms p50 |
| `/claims?q=CLM-00025756` | 32.4 ms p50 | **19.5 ms p50** |
| `/claims/CLM-00086815` | 23.4 ms p50 | **8.9 ms p50** |

---

## 7. What was *not* changed (and why)

* **Deep `OFFSET` pagination** — measured 2 ms in isolation (§4.4); the
  observed latency was contention, so no keyset-pagination rewrite.
* **Exact `count(*)` on every page** — kept for correct "page N of M" display;
  with §4.3 applied it costs ~17 ms.
* **Chunked reconciliation → single set-based SQL** — the chunked design is a
  spec requirement (bounded memory, per-chunk percentiles) and already runs in
  2.3 s.
* **No AI in the money path** — the LLM sees only aggregate counts; every
  discrepancy row, delta, and pass/fail decision is SQL + `Decimal`.
