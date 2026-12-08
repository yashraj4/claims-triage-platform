/** Formatting helpers. Money stays a string end-to-end (never parseFloat). */

/** Format an INR money string ("12450.05") for display. */
export function formatMoney(value) {
  if (value === null || value === undefined || value === '') return '—';
  const negative = String(value).startsWith('-');
  const digits = String(value).replace(/^-/, '');
  const [int, frac = ''] = digits.split('.');
  const grouped = int.replace(/\B(?=(\d{3})+(?!\d))/g, ',');
  return `${negative ? '−' : ''}₹${grouped}.${frac.padEnd(2, '0').slice(0, 2)}`;
}

/** Format a delta with an explicit sign. */
export function formatDelta(value) {
  if (value === null || value === undefined || value === '') return '—';
  const n = Number(value);
  const sign = n > 0 ? '+' : n < 0 ? '−' : '';
  return `${sign}₹${formatMoney(String(value).replace(/^-/, '')).replace('₹', '')}`;
}

/** ISO timestamp -> local display string. */
export function formatDateTime(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString(undefined, {
    year: 'numeric',
    month: 'short',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  });
}

/** Claim status -> CSS modifier class. */
export function statusClass(status) {
  return `badge badge--${String(status || '').toLowerCase().replace(/_/g, '-')}`;
}

/** Discrepancy type -> short label + tone. */
export const DISCREPANCY_META = {
  DUPLICATE_SETTLEMENT: { label: 'Duplicate payment', tone: 'danger' },
  MISSING_CLAIM: { label: 'Orphan settlement', tone: 'danger' },
  MISSING_SETTLEMENT: { label: 'Unpaid claim', tone: 'warn' },
  ROUNDING_DRIFT: { label: 'Rounding drift', tone: 'info' },
  AMOUNT_MISMATCH: { label: 'Amount mismatch', tone: 'danger' },
  LATE_SETTLEMENT: { label: 'Late settlement', tone: 'warn' },
  POLICY_INACTIVE: { label: 'Policy inactive', tone: 'warn' },
  NEGATIVE_AMOUNT: { label: 'Negative payment', tone: 'warn' },
  INVALID_RECORD: { label: 'Invalid record', tone: 'muted' },
};

export function discrepancyMeta(type) {
  return DISCREPANCY_META[type] || { label: type, tone: 'muted' };
}
