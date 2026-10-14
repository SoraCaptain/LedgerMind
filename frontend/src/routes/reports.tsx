import { useMemo, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { BarChart, Bar, XAxis, YAxis, CartesianGrid, Tooltip, ResponsiveContainer } from 'recharts';
import { api } from '../lib/api';
import { useIsMobile } from '../lib/hooks';
import { useTheme } from '../lib/theme';
import { useT } from '../lib/i18n';
import {
  SummaryCards,
  initialDisplayCurrency,
  initialConvertCurrency,
  extractDetail,
} from '../components/reports/SummaryCards';

const YEAR = new Date().getFullYear();

/**
 * Currency selection drives both charts:
 * - 所有 (display='')  : one chart each, every currency converted into
 *   `convertTo` (default HKD) via live rates — the conversion target is
 *   switchable next to the main selector.
 * - a specific currency: one chart each, only that currency's data
 *   (monthly = its series; balances = its accounts), no conversion
 *   (折算为 locks to the selected currency).
 */
export function Reports() {
  const isMobile = useIsMobile();
  const { mode: resolvedTheme } = useTheme();
  const tr = useT();
  const [display, setDisplay] = useState(initialDisplayCurrency);
  const [convertTo, setConvertTo] = useState(initialConvertCurrency);
  const showAll = display === '';
  const chartCurrency = showAll ? convertTo : display;

  const { data: monthly, error: monthlyError } = useQuery<any>({
    queryKey: ['report-monthly', display, showAll ? convertTo : ''],
    queryFn: () =>
      api.get(`/reports/monthly?year=${YEAR}${showAll ? `&display_currency=${convertTo}` : ''}`),
  });
  const { data: balances, error: balancesError } = useQuery<any[]>({
    queryKey: ['report-balances', display, showAll ? convertTo : ''],
    queryFn: () =>
      api.get(`/reports/balance?${showAll ? `display_currency=${convertTo}` : `currency=${display}`}`),
  });

  // Recharts needs concrete color strings — read them from the CSS vars that
  // flip with the theme. `resolvedTheme` in deps forces recompute on toggle.
  const chart = useMemo(() => {
    const s = getComputedStyle(document.documentElement);
    const rgb = (name: string) => `rgb(${s.getPropertyValue(name).trim()})`;
    return {
      tick: rgb('--chart-tick'),
      grid: rgb('--chart-grid'),
      tooltip: {
        background: rgb('--chart-tooltip-bg'),
        border: `1px solid ${rgb('--chart-tooltip-border')}`,
        borderRadius: 8,
        color: rgb('--chart-tooltip-text'),
        fontSize: 12,
      },
    };
  }, [resolvedTheme]);
  const tickStyle = { fontSize: isMobile ? 10 : 12, fill: chart.tick };

  // specific-currency mode: backend returns every currency's series, keep
  // only the selected one; all-mode already came back as a single series
  const monthSeries: any[] = (monthly?.series || []).filter((s: any) => s.currency === chartCurrency);
  const onBook = (balances || []).filter((b: any) => !b.off_book);
  const currencyOptions = Array.from(new Set([
    'HKD',
    ...((monthly?.series || []).map((s: any) => s.currency as string)),
    // default_currency (native) not balance_currency: in all-mode every balance
    // is converted into `convertTo`, so the latter collapses the 折算为 options
    // to a single entry and the convert target becomes unswitchable
    ...onBook.map((b: any) => b.default_currency as string),
  ]));

  return (
    <div className="space-y-6">
      <h2 className="text-2xl font-bold">{tr('report.title')}</h2>
      <SummaryCards
        display={display}
        onDisplayChange={setDisplay}
        extraCurrencies={currencyOptions}
        allLabel={tr('report.all')}
        convertTo={convertTo}
        onConvertToChange={setConvertTo}
        convertCurrencies={currencyOptions}
      />
      {monthlyError && <p className="text-red-400 text-sm">{extractDetail(monthlyError as Error)}</p>}
      {balancesError && <p className="text-red-400 text-sm">{extractDetail(balancesError as Error)}</p>}
      {monthSeries.length === 0 && !monthlyError && <p className="text-gray-500 text-sm">{tr('common.noData')}</p>}
      {monthSeries.map((s: any) => (
        <ChartCard key={s.currency} title={`${tr('report.monthly', { c: s.currency })}${showAll ? tr('report.convertedSuffix') : ''}`} height={isMobile ? 240 : 300}>
          <MonthlyBars months={s.months} chart={chart} tickStyle={tickStyle} isMobile={isMobile} />
        </ChartCard>
      ))}
      {onBook.length > 0 && (
        <ChartCard key={chartCurrency} title={`${tr('report.balancesChart', { c: chartCurrency })}${showAll ? tr('report.convertedSuffix') : ''}`} height={200}>
          <BalanceBars rows={onBook} chart={chart} tickStyle={tickStyle} isMobile={isMobile} />
        </ChartCard>
      )}
    </div>
  );
}

function ChartCard({ title, height, children }: { title: string; height: number; children: React.ReactElement }) {
  return (
    <div className="bg-surface-light border border-border rounded-lg p-3 md:p-4">
      <h3 className="text-base md:text-lg font-semibold mb-4">{title}</h3>
      <ResponsiveContainer width="100%" height={height}>{children}</ResponsiveContainer>
    </div>
  );
}

function MonthlyBars({ months, chart, tickStyle, isMobile, width, height }: {
  months: any[];
  chart: { tick: string; grid: string; tooltip: Record<string, unknown> };
  tickStyle: Record<string, unknown>;
  isMobile: boolean;
  // injected by ResponsiveContainer — it cloneElement()s width/height onto its
  // DIRECT child, so the wrapper must forward them to the BarChart itself,
  // otherwise validateWidthHeight() fails and the chart renders nothing.
  width?: number;
  height?: number;
}) {
  const tr = useT();
  const data = months.map((m: any) => ({ name: `M${m.month}`, income: m.income, expense: m.expense }));
  return (
    <BarChart data={data} width={width} height={height} margin={isMobile ? { left: -12, right: 4 } : undefined}>
      <CartesianGrid strokeDasharray="3 3" stroke={chart.grid} />
      <XAxis dataKey="name" tick={tickStyle as any} />
      <YAxis tick={tickStyle as any} width={isMobile ? 44 : 60} />
      <Tooltip contentStyle={chart.tooltip as any} />
      <Bar dataKey="income" fill="#22C55E" name={tr('report.income')} />
      <Bar dataKey="expense" fill="#EF4444" name={tr('report.expense')} />
    </BarChart>
  );
}

function BalanceBars({ rows, chart, tickStyle, isMobile, width, height }: {
  rows: any[];
  chart: { tick: string; grid: string; tooltip: Record<string, unknown> };
  tickStyle: Record<string, unknown>;
  isMobile: boolean;
  // injected by ResponsiveContainer — see MonthlyBars
  width?: number;
  height?: number;
}) {
  const tr = useT();
  const data = rows.map((b: any) => ({ name: b.account_name, balance: b.balance }));
  return (
    <BarChart data={data} width={width} height={height} margin={isMobile ? { left: -12, right: 4 } : undefined}>
      <CartesianGrid strokeDasharray="3 3" stroke={chart.grid} />
      <XAxis dataKey="name" tick={{ ...tickStyle, fontSize: 9 } as any} interval={0} angle={isMobile ? -30 : 0} textAnchor={isMobile ? 'end' : 'middle'} height={isMobile ? 40 : 30} />
      <YAxis tick={tickStyle as any} width={isMobile ? 44 : 60} />
      <Tooltip contentStyle={chart.tooltip as any} />
      <Bar dataKey="balance" fill={rows[0]?.balance >= 0 ? '#22C55E' : '#EF4444'} name={tr('report.balance')} />
    </BarChart>
  );
}
