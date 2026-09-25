// No clsx installed — use a simple cn replacement
export function cn(...inputs: (string | undefined | null | false)[]): string {
  return inputs.filter(Boolean).join(' ');
}

/** Format a monetary value (string | number from API) with exactly 2 decimals. */
export function fmtAmount(value: unknown): string {
  const n = typeof value === 'number' ? value : Number(value);
  return Number.isFinite(n)
    ? n.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })
    : String(value ?? '—');
}

/** Backend stores naive-UTC timestamps; append Z so Date parses them as UTC
 *  and we can render in the browser's local timezone. */
export function toLocalDate(iso?: string | null): Date | null {
  if (!iso) return null;
  const hasTz = /(?:Z|[+-]\d{2}:?\d{2})$/i.test(iso);
  const d = new Date(hasTz ? iso : `${iso}Z`);
  return Number.isNaN(d.getTime()) ? null : d;
}

const p2 = (n: number) => String(n).padStart(2, '0');

/** Local date part 'YYYY-MM-DD' of a backend ISO datetime. */
export function fmtDate(iso?: string | null): string {
  const d = toLocalDate(iso);
  return d ? `${d.getFullYear()}-${p2(d.getMonth() + 1)}-${p2(d.getDate())}` : '—';
}

/** Local time-of-day 'HH:MM:SS' of a backend ISO datetime. */
export function fmtTime(iso?: string | null): string {
  const d = toLocalDate(iso);
  return d ? `${p2(d.getHours())}:${p2(d.getMinutes())}:${p2(d.getSeconds())}` : '—';
}

/** Local 'YYYY-MM-DD HH:MM:SS' of a backend ISO datetime. */
export function fmtDateTime(iso?: string | null): string {
  const d = toLocalDate(iso);
  return d ? `${fmtDate(iso)} ${fmtTime(iso)}` : '—';
}
