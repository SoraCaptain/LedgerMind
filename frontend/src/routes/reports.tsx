import { useMemo } from 'react';
import { useQuery } from '@tanstack/react-query';
import { BarChart, Bar, XAxis, YAxis, CartesianGrid, Tooltip, ResponsiveContainer } from 'recharts';
import { api } from '../lib/api';
import { useIsMobile } from '../lib/hooks';
import { useTheme } from '../lib/theme';

export function Reports() {
  const isMobile = useIsMobile();
  const { mode: resolvedTheme } = useTheme();
  const { data: summary } = useQuery<any>({ queryKey: ['report-summary'], queryFn: () => api.get('/reports/summary') });
  const { data: monthly } = useQuery<any>({ queryKey: ['report-monthly'], queryFn: () => api.get('/reports/monthly?year=2026') });
  const { data: balances } = useQuery<any[]>({ queryKey: ['report-balances'], queryFn: () => api.get('/reports/balance') });

  const monthData = (monthly?.months || []).map((m: any) => ({ name: `M${m.month}`, income: m.income, expense: m.expense }));
  const chartHeight = isMobile ? 240 : 300;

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

  return (
    <div className="space-y-6">
      <h2 className="text-2xl font-bold">📈 Reports</h2>
      {summary && (
        <div className="grid grid-cols-2 md:grid-cols-4 gap-3 md:gap-4">
          <div className="bg-surface-light border border-border rounded-lg p-3 md:p-4"><p className="text-xs md:text-sm text-gray-400">Income</p><p className="text-base md:text-xl font-bold text-green-400">{parseFloat(summary.total_income).toLocaleString()} {summary.base_currency}</p></div>
          <div className="bg-surface-light border border-border rounded-lg p-3 md:p-4"><p className="text-xs md:text-sm text-gray-400">Expense</p><p className="text-base md:text-xl font-bold text-red-400">{parseFloat(summary.total_expense).toLocaleString()} {summary.base_currency}</p></div>
          <div className="bg-surface-light border border-border rounded-lg p-3 md:p-4"><p className="text-xs md:text-sm text-gray-400">Net</p><p className={`text-base md:text-xl font-bold ${summary.net >= 0 ? 'text-green-400' : 'text-red-400'}`}>{parseFloat(summary.net).toLocaleString()} {summary.base_currency}</p></div>
          <div className="bg-surface-light border border-border rounded-lg p-3 md:p-4"><p className="text-xs md:text-sm text-gray-400">Count</p><p className="text-base md:text-xl font-bold text-blue-400">{summary.transaction_count}</p></div>
        </div>
      )}
      <div className="bg-surface-light border border-border rounded-lg p-3 md:p-4">
        <h3 className="text-base md:text-lg font-semibold mb-4">Monthly Breakdown</h3>
        <ResponsiveContainer width="100%" height={chartHeight}>
          <BarChart data={monthData} margin={isMobile ? { left: -12, right: 4 } : undefined}>
            <CartesianGrid strokeDasharray="3 3" stroke={chart.grid} />
            <XAxis dataKey="name" tick={tickStyle} />
            <YAxis tick={tickStyle} width={isMobile ? 44 : 60} />
            <Tooltip contentStyle={chart.tooltip} />
            <Bar dataKey="income" fill="#22C55E" name="Income" />
            <Bar dataKey="expense" fill="#EF4444" name="Expense" />
          </BarChart>
        </ResponsiveContainer>
      </div>
      {balances && (
        <div className="bg-surface-light border border-border rounded-lg p-3 md:p-4">
          <h3 className="text-base md:text-lg font-semibold mb-4">Account Balances</h3>
          <ResponsiveContainer width="100%" height={isMobile ? 200 : 200}>
            <BarChart data={balances.filter((b: any) => !b.off_book).map((b: any) => ({ name: b.account_name, balance: b.balance }))} margin={isMobile ? { left: -12, right: 4 } : undefined}>
              <CartesianGrid strokeDasharray="3 3" stroke={chart.grid} />
              <XAxis dataKey="name" tick={{ ...tickStyle, fontSize: 9 }} interval={0} angle={isMobile ? -30 : 0} textAnchor={isMobile ? 'end' : 'middle'} height={isMobile ? 40 : 30} />
              <YAxis tick={tickStyle} width={isMobile ? 44 : 60} />
              <Tooltip contentStyle={chart.tooltip} />
              <Bar dataKey="balance" fill={balances[0]?.balance >= 0 ? '#22C55E' : '#EF4444'} name="Balance" />
            </BarChart>
          </ResponsiveContainer>
        </div>
      )}
    </div>
  );
}
