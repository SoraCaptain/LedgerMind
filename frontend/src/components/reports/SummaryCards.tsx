import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { api } from '../../lib/api';
import { useT } from '../../lib/i18n';

export const DISPLAY_CURRENCY_KEY = 'lm_summary_currency';
export const CONVERT_CURRENCY_KEY = 'lm_convert_currency';

export function initialDisplayCurrency(): string {
  return localStorage.getItem(DISPLAY_CURRENCY_KEY) ?? '';
}

export function initialConvertCurrency(): string {
  return localStorage.getItem(CONVERT_CURRENCY_KEY) ?? 'HKD';
}

function persist(key: string, v: string) {
  if (v) localStorage.setItem(key, v);
  else localStorage.removeItem(key);
}

export function StatCard({ label, value, color }: { label: string; value: string | number; color: string }) {
  return <div className="bg-surface-light border border-border rounded-lg p-3 md:p-4"><p className="text-xs md:text-sm text-gray-400">{label}</p><p className={`text-lg md:text-2xl font-bold ${color}`}>{value}</p></div>;
}

/**
 * Income/Expense/Net/Count cards over /reports/summary plus the currency
 * selector row. '' = per-currency groups (base_amount is booked in ledger
 * currency — cross-currency sums are meaningless); a specific currency asks
 * the backend to convert everything into it via live rates.
 *
 * Uncontrolled (dashboard) or controlled (reports page shares the selection
 * with the monthly/balance charts). On the reports page a "折算为" select
 * appears next to the main selector: freely pickable while 币种 = 所有
 * (convert-to target for the charts); when 币种 = a specific currency it
 * locks to that currency (no conversion — charts show native data).
 * Choices are persisted either way.
 */
export function SummaryCards({
  display,
  onDisplayChange,
  extraCurrencies = [],
  allLabel,
  convertTo,
  onConvertToChange,
  convertCurrencies,
}: {
  display?: string;
  onDisplayChange?: (v: string) => void;
  extraCurrencies?: string[];
  allLabel?: string;
  convertTo?: string;
  onConvertToChange?: (v: string) => void;
  convertCurrencies?: string[];
}) {
  const tr = useT();
  const [local, setLocal] = useState(initialDisplayCurrency);
  const value = display ?? local;

  // grouped response doubles as the option list; the converted query is only
  // fired when a display currency is picked
  const grouped = useQuery<any>({ queryKey: ['summary'], queryFn: () => api.get('/reports/summary') });
  const converted = useQuery<any>({
    queryKey: ['summary', value],
    queryFn: () => api.get(`/reports/summary?display_currency=${value}`),
    enabled: !!value,
  });

  const data = value ? converted.data : grouped.data;
  const options = Array.from(new Set([
    ...((grouped.data?.groups || []).map((g: any) => g.base_currency as string)),
    ...extraCurrencies,
    ...(value ? [value] : []),
  ]));
  const convertOptions = Array.from(new Set([
    ...(convertCurrencies || options),
    ...(convertTo ? [convertTo] : []),
    ...(value ? [value] : []),
  ]));

  const choose = (v: string) => {
    persist(DISPLAY_CURRENCY_KEY, v);
    if (onDisplayChange) onDisplayChange(v);
    else setLocal(v);
  };
  const chooseConvert = (v: string) => {
    if (!v) return; // empty target would 422 the display_currency queries
    persist(CONVERT_CURRENCY_KEY, v);
    onConvertToChange?.(v);
  };

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center justify-end gap-3">
        <span className="text-sm text-gray-400">{tr('report.currencyLabel')}</span>
        <select
          className="bg-surface-light border border-border text-sm rounded px-2 py-1.5 focus:outline-none focus:border-blue-500"
          value={value}
          onChange={(e) => choose(e.target.value)}
        >
          <option value="">{allLabel ?? tr('report.allByCurrency')}</option>
          {options.map((c) => <option key={c} value={c}>{c}</option>)}
        </select>
        {convertTo !== undefined && (
          <>
            <span className="text-sm text-gray-400">{tr('report.convertLabel')}</span>
            <select
              className="bg-surface-light border border-border text-sm rounded px-2 py-1.5 focus:outline-none focus:border-blue-500 disabled:opacity-60 disabled:cursor-not-allowed"
              value={value || convertTo}
              onChange={(e) => chooseConvert(e.target.value)}
              disabled={!!value}
            >
              {convertOptions.map((c) => <option key={c} value={c}>{c}</option>)}
            </select>
          </>
        )}
      </div>
      {converted.error && (
        <p className="text-red-400 text-sm">{extractDetail(converted.error as Error)}</p>
      )}
      {(data?.groups || []).map((g: any) => (
        <div key={g.base_currency} className="grid grid-cols-2 md:grid-cols-4 gap-3 md:gap-4">
          <StatCard label={`${tr('report.income')} · ${g.base_currency}`} value={parseFloat(g.total_income).toLocaleString()} color="text-green-400" />
          <StatCard label={`${tr('report.expense')} · ${g.base_currency}`} value={parseFloat(g.total_expense).toLocaleString()} color="text-red-400" />
          <StatCard label={`${tr('report.net')} · ${g.base_currency}`} value={parseFloat(g.net).toLocaleString()} color={parseFloat(g.net) >= 0 ? 'text-green-400' : 'text-red-400'} />
          <StatCard label={`${tr('report.count')} · ${g.base_currency}`} value={g.transaction_count} color="text-blue-400" />
        </div>
      ))}
    </div>
  );
}

/** FastAPI error bodies are JSON `{"detail": ...}`; raw text otherwise. */
export function extractDetail(err: Error): string {
  try {
    return JSON.parse(err.message).detail;
  } catch {
    return err.message;
  }
}
