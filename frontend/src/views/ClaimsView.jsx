import { useCallback, useEffect, useState } from 'react';
import { api } from '../api';
import { formatDateTime, formatMoney, statusClass } from '../lib/format';

const STATUSES = [
  'SUBMITTED',
  'VALIDATED',
  'UNDER_REVIEW',
  'APPROVED',
  'REJECTED',
];

function triageFlags(claim) {
  const t = claim.last_triage;
  if (!t) return [];
  return t.checks.filter((c) => c.outcome === 'FLAG' || c.outcome === 'FAIL');
}

function TriagePanel({ claim, onRan }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const terminal = ['APPROVED', 'REJECTED'].includes(claim.status);

  async function run() {
    setBusy(true);
    setError(null);
    try {
      await api.triageClaim(claim.claim_id);
      await onRan();
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  }

  const t = claim.last_triage;

  return (
    <div className="triage-panel">
      <div className="triage-panel__head">
        <h4>Triage</h4>
        <button
          className="btn btn--primary"
          onClick={run}
          disabled={busy || terminal}
          title={
            terminal
              ? `Claim is ${claim.status} (terminal) - cannot be re-triaged`
              : 'Run deterministic triage'
          }
        >
          {busy ? 'Running…' : terminal ? 'Terminal' : 'Run triage'}
        </button>
      </div>
      {error && <p className="error-text">{error}</p>}
      {!t && (
        <p className="muted">
          No triage has been run on this claim yet. Triage evaluates every rule
          (never short-circuits) and derives the decision deterministically.
        </p>
      )}
      {t && (
        <>
          <div className="triage-decision">
            <span className={`badge ${statusClass(t.status_after)}`}>
              {t.status_before} → {t.status_after}
            </span>
            <strong>{t.decision}</strong>
            {t.estimated_payable != null && (
              <span className="muted">
                est. payable {formatMoney(t.estimated_payable)}
              </span>
            )}
          </div>
          <ul className="check-list">
            {t.checks.map((c) => (
              <li key={c.code} className={`check check--${c.outcome.toLowerCase()}`}>
                <span className="check__outcome">{c.outcome}</span>
                <span className="check__code">{c.code}</span>
                <span className="check__msg">{c.message}</span>
              </li>
            ))}
          </ul>
        </>
      )}
    </div>
  );
}

function IntakeForm({ onCreated }) {
  const [form, setForm] = useState({
    policy_id: '',
    amount_claimed: '',
    loss_date: '',
    status: 'SUBMITTED',
    source: 'WEB',
  });
  const [idemKey, setIdemKey] = useState('');
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState(null);
  const [error, setError] = useState(null);

  function set(field) {
    return (e) => setForm((f) => ({ ...f, [field]: e.target.value }));
  }

  async function submit(e) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    setResult(null);
    try {
      const payload = {
        policy_id: form.policy_id || null,
        amount_claimed: form.amount_claimed || null,
        loss_date: form.loss_date || null,
        status: form.status,
        source: form.source,
      };
      const key = idemKey || `ui-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
      const created = await api.createClaim(payload, key);
      setResult(created);
      onCreated();
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  }

  return (
    <form className="intake-form" onSubmit={submit}>
      <h3>Intake a claim</h3>
      <div className="form-grid">
        <label>
          Policy ID
          <input
            value={form.policy_id}
            onChange={set('policy_id')}
            placeholder="POL-000001"
          />
        </label>
        <label>
          Amount claimed (INR)
          <input
            value={form.amount_claimed}
            onChange={set('amount_claimed')}
            placeholder="12450.05"
            inputMode="decimal"
          />
        </label>
        <label>
          Loss date
          <input type="date" value={form.loss_date} onChange={set('loss_date')} />
        </label>
        <label>
          Status
          <select value={form.status} onChange={set('status')}>
            {STATUSES.map((s) => (
              <option key={s}>{s}</option>
            ))}
          </select>
        </label>
        <label>
          Source
          <select value={form.source} onChange={set('source')}>
            {['WEB', 'MOBILE', 'AGENT', 'API'].map((s) => (
              <option key={s}>{s}</option>
            ))}
          </select>
        </label>
        <label>
          Idempotency key (optional)
          <input
            value={idemKey}
            onChange={(e) => setIdemKey(e.target.value)}
            placeholder="auto-generated when blank"
          />
        </label>
      </div>
      <button className="btn btn--primary" disabled={busy}>
        {busy ? 'Submitting…' : 'Create claim'}
      </button>

      {error && (
        <div className="alert alert--error">
          <strong>
            {error.code || 'ERROR'} (HTTP {error.status})
          </strong>
          <p>{error.message}</p>
          {error.details?.length > 0 && (
            <ul>
              {error.details.map((d, i) => (
                <li key={i}>
                  {d.field ? `${d.field}: ` : ''}
                  {d.message}
                </li>
              ))}
            </ul>
          )}
          {error.requestId && (
            <p className="muted">request_id: {error.requestId}</p>
          )}
        </div>
      )}

      {result && (
        <div className="alert alert--ok">
          <strong>
            {result.idempotent_replay ? 'Idempotent replay' : 'Created'}:{' '}
            {result.claim_id}
          </strong>
          <p>
            amount {formatMoney(result.amount_claimed)} · status {result.status}
          </p>
        </div>
      )}
    </form>
  );
}

export default function ClaimsView() {
  const [statusFilter, setStatusFilter] = useState([]);
  const [query, setQuery] = useState('');
  const [page, setPage] = useState(1);
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [selected, setSelected] = useState(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await api.listClaims({
        status: statusFilter.join(',') || undefined,
        q: query || undefined,
        page,
        limit: 25,
      });
      setData(res);
    } catch (e) {
      setError(e);
    } finally {
      setLoading(false);
    }
  }, [statusFilter, query, page]);

  useEffect(() => {
    load();
  }, [load]);

  function toggleStatus(s) {
    setPage(1);
    setStatusFilter((prev) =>
      prev.includes(s) ? prev.filter((x) => x !== s) : [...prev, s],
    );
  }

  const totalPages = data ? Math.max(1, Math.ceil(data.total / data.limit)) : 1;

  return (
    <div className="view">
      <IntakeForm onCreated={load} />

      <section className="panel">
        <div className="panel__head">
          <h3>Adjuster queue</h3>
          <div className="filters">
            <input
              className="search"
              value={query}
              onChange={(e) => {
                setQuery(e.target.value);
                setPage(1);
              }}
              placeholder="Search claim or policy ID…"
            />
          </div>
        </div>

        <div className="status-chips">
          {STATUSES.map((s) => (
            <button
              key={s}
              className={`chip ${statusFilter.includes(s) ? 'chip--on' : ''}`}
              onClick={() => toggleStatus(s)}
            >
              {s.replace('_', ' ')}
            </button>
          ))}
          {statusFilter.length > 0 && (
            <button
              className="chip chip--clear"
              onClick={() => {
                setStatusFilter([]);
                setPage(1);
              }}
            >
              clear
            </button>
          )}
        </div>

        {loading && <p className="muted pad">Loading claims…</p>}
        {error && (
          <div className="alert alert--error pad">
            <strong>{error.code}</strong>
            <p>{error.message}</p>
          </div>
        )}

        {!loading && !error && data && data.items.length === 0 && (
          <p className="muted pad">
            No claims match these filters. Clear the filters or intake a claim
            above.
          </p>
        )}

        {!loading && !error && data && data.items.length > 0 && (
          <>
            <table className="table">
              <thead>
                <tr>
                  <th>Claim</th>
                  <th>Policy</th>
                  <th className="num">Amount</th>
                  <th>Status</th>
                  <th>Submitted</th>
                  <th>Flags</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {data.items.map((c) => {
                  const flags = triageFlags(c);
                  return (
                    <tr
                      key={c.claim_id}
                      className={selected?.claim_id === c.claim_id ? 'row--on' : ''}
                    >
                      <td className="mono">{c.claim_id}</td>
                      <td className="mono">{c.policy_id || '—'}</td>
                      <td className="num">{formatMoney(c.amount_claimed)}</td>
                      <td>
                        <span className={statusClass(c.status)}>{c.status}</span>
                      </td>
                      <td>{formatDateTime(c.submitted_at)}</td>
                      <td>
                        {flags.length === 0 ? (
                          <span className="muted">
                            {c.last_triage ? 'clean' : 'not triaged'}
                          </span>
                        ) : (
                          <span
                            className={`flag flag--${
                              flags.some((f) => f.outcome === 'FAIL')
                                ? 'fail'
                                : 'flag'
                            }`}
                            title={flags.map((f) => `${f.code}: ${f.message}`).join('\n')}
                          >
                            {flags.length} {flags.some((f) => f.outcome === 'FAIL')
                              ? 'fail'
                              : 'flag'}
                            {flags.length > 1 ? 's' : ''}
                          </span>
                        )}
                      </td>
                      <td>
                        <button
                          className="btn btn--ghost"
                          onClick={async () => {
                            try {
                              setSelected(await api.getClaim(c.claim_id));
                            } catch {
                              /* ignore */
                            }
                          }}
                        >
                          Open
                        </button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>

            <div className="pager">
              <span className="muted">
                {data.total.toLocaleString()} claims · page {page} of {totalPages}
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

      {selected && (
        <section className="panel panel--detail">
          <div className="panel__head">
            <h3>
              {selected.claim_id}{' '}
              <span className={statusClass(selected.status)}>{selected.status}</span>
            </h3>
            <button className="btn btn--ghost" onClick={() => setSelected(null)}>
              Close
            </button>
          </div>

          <div className="detail-grid">
            <div>
              <h4>Claim</h4>
              <dl>
                <dt>Policy</dt>
                <dd className="mono">{selected.policy_id || '—'}</dd>
                <dt>Claimant ref</dt>
                <dd className="mono">{selected.claimant_ref}</dd>
                <dt>Amount claimed</dt>
                <dd>{formatMoney(selected.amount_claimed)}</dd>
                <dt>Loss date</dt>
                <dd>{selected.loss_date || '—'}</dd>
                <dt>Submitted</dt>
                <dd>{formatDateTime(selected.submitted_at)}</dd>
                <dt>Source</dt>
                <dd>{selected.source}</dd>
                {selected.load_notes && (
                  <>
                    <dt>Load notes</dt>
                    <dd className="warn-text">{selected.load_notes}</dd>
                  </>
                )}
              </dl>
            </div>
            <TriagePanel
              claim={selected}
              onRan={async () => setSelected(await api.getClaim(selected.claim_id))}
            />
          </div>

          <h4>Status history</h4>
          {selected.events.length === 0 && (
            <p className="muted">No events recorded.</p>
          )}
          <ul className="timeline">
            {selected.events.map((e) => (
              <li key={e.event_id} className={e.valid ? '' : 'timeline__invalid'}>
                <span className="mono">
                  {e.from_status ? `${e.from_status} → ` : ''}
                  {e.to_status}
                </span>
                <span className="muted">{formatDateTime(e.occurred_at)}</span>
                <span className="muted">{e.actor}</span>
                {!e.valid && <span className="flag flag--fail">invalid transition</span>}
                <span className="muted">{e.note}</span>
              </li>
            ))}
          </ul>
        </section>
      )}
    </div>
  );
}
