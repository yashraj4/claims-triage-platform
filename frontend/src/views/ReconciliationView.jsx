import { useCallback, useEffect, useState } from 'react';
import { api } from '../api';
import {
  discrepancyMeta,
  formatDateTime,
  formatDelta,
  formatMoney,
} from '../lib/format';

function Stat({ label, value, tone }) {
  return (
    <div className={`stat ${tone ? `stat--${tone}` : ''}`}>
      <span className="stat__label">{label}</span>
      <span className="stat__value">{value}</span>
    </div>
  );
}

function SummaryCard({ runId }) {
  const [state, setState] = useState({ loading: false, error: null, data: null });

  async function generate() {
    setState((s) => ({ ...s, loading: true, error: null }));
    try {
      const data = await api.summarize(runId);
      setState({ loading: false, error: null, data });
    } catch (e) {
      setState({ loading: false, error: e, data: null });
    }
  }

  useEffect(() => {
    setState({ loading: false, error: null, data: null });
  }, [runId]);

  return (
    <div className="summary-card">
      <div className="summary-card__head">
        <h4>Shift summary</h4>
        <button className="btn btn--primary" onClick={generate} disabled={state.loading}>
          {state.loading ? 'Generating…' : 'Generate'}
        </button>
      </div>
      <p className="muted">
        Optional AI summary. The discrepancy table above is always produced by
        deterministic SQL — this only rephrases aggregates and never sees raw
        PII.
      </p>
      {state.error && (
        <div className="alert alert--error">
          <strong>{state.error.code}</strong>
          <p>{state.error.message}</p>
        </div>
      )}
      {state.data && (
        <>
          <div className="summary-meta">
            <span className={`badge badge--${state.data.source === 'llm' ? 'ok' : 'muted'}`}>
              {state.data.source === 'llm'
                ? `LLM · ${state.data.model}`
                : 'deterministic fallback'}
            </span>
            <span className="muted">{state.data.word_count} words</span>
          </div>
          <p className="summary-text">{state.data.summary_text}</p>
          {state.data.warnings.map((w) => (
            <p key={w} className="warn-text">
              {w}
            </p>
          ))}
        </>
      )}
    </div>
  );
}

export default function ReconciliationView() {
  const [runs, setRuns] = useState([]);
  const [runId, setRunId] = useState(null);
  const [report, setReport] = useState(null);
  const [running, setRunning] = useState(false);
  const [runError, setRunError] = useState(null);
  const [loading, setLoading] = useState(true);
  const [reportError, setReportError] = useState(null);

  const [typeFilter, setTypeFilter] = useState('');
  const [claimFilter, setClaimFilter] = useState('');
  const [minDelta, setMinDelta] = useState('');
  const [page, setPage] = useState(1);
  const limit = 50;

  const loadRuns = useCallback(async (preferId) => {
    try {
      const res = await api.listRuns(20);
      setRuns(res.items);
      const next = preferId || res.items[0]?.run_id || null;
      setRunId(next);
      return next;
    } catch (e) {
      setRunError(e);
      return null;
    }
  }, []);

  const loadReport = useCallback(
    async (id, filters) => {
      if (!id) {
        setReport(null);
        setLoading(false);
        return;
      }
      setLoading(true);
      setReportError(null);
      try {
        const res = await api.getReport({
          runId: id,
          discrepancy_type: filters.type || undefined,
          claim_id: filters.claim || undefined,
          min_abs_delta: filters.minDelta || undefined,
          limit,
          offset: (filters.page - 1) * limit,
        });
        setReport(res);
      } catch (e) {
        setReportError(e);
      } finally {
        setLoading(false);
      }
    },
    [],
  );

  useEffect(() => {
    (async () => {
      const id = await loadRuns();
      await loadReport(id, { type: '', claim: '', minDelta: '', page: 1 });
    })();
  }, [loadRuns, loadReport]);

  useEffect(() => {
    if (runId) loadReport(runId, { type: typeFilter, claim: claimFilter, minDelta, page });
  }, [runId, typeFilter, claimFilter, minDelta, page, loadReport]);

  async function triggerRun() {
    setRunning(true);
    setRunError(null);
    try {
      const result = await api.runReconciliation(null); // unscoped: full sweep
      await loadRuns(result.run_id);
      setTypeFilter('');
      setClaimFilter('');
      setMinDelta('');
      setPage(1);
    } catch (e) {
      setRunError(e);
    } finally {
      setRunning(false);
    }
  }

  const run = report?.run;
  const counts = report?.summary?.counts_by_type || {};
  const totalDisc = report?.discrepancies?.total ?? 0;
  const totalPages = Math.max(1, Math.ceil(totalDisc / limit));

  return (
    <div className="view">
      <section className="panel">
        <div className="panel__head">
          <h3>Settlement reconciliation</h3>
          <div className="actions">
            <select
              value={runId || ''}
              onChange={(e) => {
                setPage(1);
                setRunId(e.target.value);
              }}
            >
              {runs.length === 0 && <option value="">No runs yet</option>}
              {runs.map((r) => (
                <option key={r.run_id} value={r.run_id}>
                  {r.run_id} · {formatDateTime(r.started_at)} ·{' '}
                  {r.mismatched_records}/{r.total_records} mismatched
                </option>
              ))}
            </select>
            <button
              className="btn btn--primary"
              onClick={triggerRun}
              disabled={running}
            >
              {running ? 'Running…' : 'Run reconciliation'}
            </button>
          </div>
        </div>

        {runError && (
          <div className="alert alert--error">
            <strong>{runError.code}</strong>
            <p>{runError.message}</p>
          </div>
        )}
        {!runId && !running && (
          <p className="muted pad">
            No reconciliation runs yet. Click <strong>Run reconciliation</strong>{' '}
            to sweep every staged settlement batch.
          </p>
        )}
      </section>

      {run && (
        <>
          <section className="stats">
            <Stat label="Records checked" value={run.total_records.toLocaleString()} />
            <Stat
              label="Matched"
              value={run.matched_records.toLocaleString()}
              tone="ok"
            />
            <Stat
              label="Mismatched"
              value={run.mismatched_records.toLocaleString()}
              tone={
                run.mismatched_records > 0
                  ? run.mismatched_records / (run.total_records || 1) > 0.05
                    ? 'bad'
                    : 'warn'
                  : 'ok'
              }
            />
            <Stat
              label="Duplicate claim IDs"
              value={run.duplicate_claim_ids.toLocaleString()}
              tone={run.duplicate_claim_ids > 0 ? 'bad' : undefined}
            />
            <Stat
              label="Amount discrepancies"
              value={run.amount_discrepancies.toLocaleString()}
              tone={run.amount_discrepancies > 0 ? 'warn' : undefined}
            />
            <Stat
              label="p95 chunk"
              value={run.p95_ms != null ? `${run.p95_ms} ms` : '—'}
            />
            <Stat label="Duration" value={`${(run.duration_ms / 1000).toFixed(2)} s`} />
          </section>

          {run.status === 'FAILED' && (
            <div className="alert alert--error">
              <strong>Run failed</strong>
              <p>{run.error}</p>
            </div>
          )}

          <section className="panel">
            <div className="panel__head">
              <h3>Discrepancy breakdown</h3>
              <span className="muted">
                {totalDisc.toLocaleString()} matching rows
              </span>
            </div>
            <div className="breakdown">
              {Object.keys(counts).length === 0 && (
                <p className="muted">No discrepancies found in this run. ✅</p>
              )}
              {Object.entries(counts).map(([type, n]) => {
                const meta = discrepancyMeta(type);
                return (
                  <button
                    key={type}
                    className={`breakdown__item breakdown__item--${meta.tone} ${
                      typeFilter === type ? 'breakdown__item--on' : ''
                    }`}
                    onClick={() => {
                      setPage(1);
                      setTypeFilter(typeFilter === type ? '' : type);
                    }}
                  >
                    <span className="breakdown__count">{n.toLocaleString()}</span>
                    <span className="breakdown__label">{meta.label}</span>
                  </button>
                );
              })}
            </div>
          </section>

          <section className="panel">
            <div className="panel__head">
              <h3>Discrepancy table</h3>
              <div className="filters">
                <input
                  value={claimFilter}
                  onChange={(e) => {
                    setPage(1);
                    setClaimFilter(e.target.value);
                  }}
                  placeholder="Filter by claim ID…"
                />
                <input
                  value={minDelta}
                  onChange={(e) => {
                    setPage(1);
                    setMinDelta(e.target.value);
                  }}
                  placeholder="Min |delta| e.g. 100"
                  inputMode="decimal"
                />
                {(typeFilter || claimFilter || minDelta) && (
                  <button
                    className="chip chip--clear"
                    onClick={() => {
                      setPage(1);
                      setTypeFilter('');
                      setClaimFilter('');
                      setMinDelta('');
                    }}
                  >
                    clear filters
                  </button>
                )}
              </div>
            </div>

            {loading && <p className="muted pad">Loading report…</p>}
            {reportError && (
              <div className="alert alert--error pad">
                <strong>{reportError.code}</strong>
                <p>{reportError.message}</p>
              </div>
            )}

            {!loading && !reportError && report && (
              <>
                {report.discrepancies.items.length === 0 ? (
                  <p className="muted pad">
                    No discrepancies match these filters.
                  </p>
                ) : (
                  <table className="table">
                    <thead>
                      <tr>
                        <th>Type</th>
                        <th>Record</th>
                        <th>Claim</th>
                        <th>Batch</th>
                        <th className="num">Expected</th>
                        <th className="num">Actual</th>
                        <th className="num">Delta</th>
                        <th>Detail</th>
                      </tr>
                    </thead>
                    <tbody>
                      {report.discrepancies.items.map((d) => {
                        const meta = discrepancyMeta(d.discrepancy_type);
                        return (
                          <tr key={d.id}>
                            <td>
                              <span className={`tag tag--${meta.tone}`}>
                                {meta.label}
                              </span>
                            </td>
                            <td className="mono">
                              {d.settlement_id || d.claim_id}
                              {d.record_kind === 'CLAIM' && (
                                <span className="muted"> (claim)</span>
                              )}
                            </td>
                            <td className="mono">{d.claim_id || '—'}</td>
                            <td className="mono">{d.batch_id || '—'}</td>
                            <td className="num">{formatMoney(d.expected_amount)}</td>
                            <td className="num">{formatMoney(d.actual_amount)}</td>
                            <td
                              className={`num ${
                                d.delta && Number(d.delta) !== 0 ? 'warn-text' : ''
                              }`}
                            >
                              {formatDelta(d.delta)}
                            </td>
                            <td className="detail-cell">
                              {Object.entries(d.detail || {}).map(([k, v]) => (
                                <span key={k} title={k}>
                                  {k}: {String(v)}
                                </span>
                              ))}
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                )}

                <div className="pager">
                  <span className="muted">
                    {totalDisc.toLocaleString()} rows · page {page} of {totalPages}
                  </span>
                  <div>
                    <button
                      className="btn btn--ghost"
                      disabled={page <= 1}
                      onClick={() => setPage((p) => p - 1)}
                    >
                      ← Prev
                    </button>
                    <button
                      className="btn btn--ghost"
                      disabled={page >= totalPages}
                      onClick={() => setPage((p) => p + 1)}
                    >
                      Next →
                    </button>
                  </div>
                </div>
              </>
            )}
          </section>

          <SummaryCard runId={runId} />
        </>
      )}
    </div>
  );
}
