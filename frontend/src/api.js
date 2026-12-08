/**
 * Thin API client. Money values arrive as JSON strings ("12450.05") from the
 * backend (Pydantic serializes Decimal that way) - we keep them as strings and
 * only format for display, so no float ever touches a currency value.
 */

const BASE = import.meta.env.VITE_API_BASE || '';

async function request(path, options = {}) {
  const resp = await fetch(`${BASE}${path}`, {
    headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
    ...options,
  });

  let body = null;
  try {
    body = await resp.json();
  } catch {
    body = null;
  }

  if (!resp.ok) {
    // uniform backend error envelope: {error:{code,message,details},request_id}
    const err = new Error(
      body?.error?.message || `Request failed (${resp.status})`,
    );
    err.code = body?.error?.code || 'UNKNOWN';
    err.status = resp.status;
    err.details = body?.error?.details || [];
    err.requestId = body?.request_id || null;
    throw err;
  }
  return body;
}

export const api = {
  // claims
  listClaims: ({ status, q, page = 1, limit = 50 } = {}) => {
    const params = new URLSearchParams();
    if (status) params.set('status', status);
    if (q) params.set('q', q);
    params.set('page', String(page));
    params.set('limit', String(limit));
    return request(`/api/v1/claims?${params}`);
  },
  getClaim: (id) => request(`/api/v1/claims/${encodeURIComponent(id)}`),
  createClaim: (payload, idempotencyKey) =>
    request('/api/v1/claims', {
      method: 'POST',
      body: JSON.stringify(payload),
      headers: idempotencyKey ? { 'Idempotency-Key': idempotencyKey } : {},
    }),
  triageClaim: (id) =>
    request(`/api/v1/claims/${encodeURIComponent(id)}/triage`, { method: 'POST' }),

  // reconciliations
  runReconciliation: (batchId) =>
    request('/api/v1/reconciliations/run', {
      method: 'POST',
      body: JSON.stringify(batchId ? { batch_id: batchId } : {}),
    }),
  listRuns: (limit = 20) => request(`/api/v1/reconciliations/runs?limit=${limit}`),
  getReport: ({ runId, ...filters }) => {
    const params = new URLSearchParams();
    Object.entries(filters).forEach(([k, v]) => {
      if (v !== undefined && v !== null && v !== '') params.set(k, String(v));
    });
    return request(`/api/v1/reconciliations/${encodeURIComponent(runId)}/report?${params}`);
  },
  summarize: (runId) =>
    request(`/api/v1/reconciliations/${encodeURIComponent(runId)}/summary`, {
      method: 'POST',
    }),
};
