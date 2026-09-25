import { useQuery } from '@tanstack/react-query';
import { api } from '../lib/api';
import { fmtDateTime, fmtAmount } from '../lib/utils';

export function Dashboard() {
  const { data: balances } = useQuery<any[]>({ queryKey: ['balances'], queryFn: () => api.get('/reports/balance') });
  const { data: summary } = useQuery<any>({ queryKey: ['summary'], queryFn: () => api.get('/reports/summary') });
  const { data: txs } = useQuery<any[]>({ queryKey: ['recent-txs'], queryFn: () => api.get('/transactions/?limit=10') });
  const { data: jetson } = useQuery<any>({ queryKey: ['jetson'], queryFn: () => api.get('/metrics/jetson') });

  return (
    <div className="space-y-6">
      <h2 className="text-2xl font-bold">📊 Dashboard</h2>
      {summary && (
        <div className="grid grid-cols-4 gap-4">
          <StatCard label="Income" value={`${parseFloat(summary.total_income).toLocaleString()} ${summary.base_currency}`} color="text-green-400" />
          <StatCard label="Expense" value={`${parseFloat(summary.total_expense).toLocaleString()} ${summary.base_currency}`} color="text-red-400" />
          <StatCard label="Net" value={`${parseFloat(summary.net).toLocaleString()} ${summary.base_currency}`} color={summary.net >= 0 ? 'text-green-400' : 'text-red-400'} />
          <StatCard label="Count" value={summary.transaction_count} color="text-blue-400" />
        </div>
      )}
      <Section title="Account Balances">
        <InfoTable columns={['Account', 'Type', 'Balance', 'Currency']} rows={(balances || []).map((b: any) => [b.account_name, b.account_type, b.balance.toLocaleString(), b.balance_currency])} />
      </Section>
      <Section title={`Recent Transactions (${txs?.length ?? 0})`}>
        <InfoTable columns={['ID', 'Type', 'Amount', 'Currency', 'Base', 'Time']} rows={(txs || []).map((t: any) => [t.id, t.type, fmtAmount(t.original_amount), t.currency, fmtAmount(t.base_amount), fmtDateTime(t.txn_date ?? t.created_at)])} />
      </Section>
      {jetson?.available && (
        <Section title="🖥 Jetson Stats">
          <div className="grid grid-cols-4 gap-4">
            <StatCard label="CPU" value={`${jetson.cpu_percent}%`} color="text-blue-400" />
            <StatCard label="GPU" value={`${jetson.gpu_percent}%`} color="text-purple-400" />
            <StatCard label="Temp" value={`${jetson.temperature_c}°C`} color="text-orange-400" />
            <StatCard label="RAM" value={`${jetson.ram_percent}%`} color="text-yellow-400" />
          </div>
        </Section>
      )}
    </div>
  );
}

function StatCard({ label, value, color }: { label: string; value: string | number; color: string }) {
  return <div className="bg-surface-light border border-border rounded-lg p-4"><p className="text-sm text-gray-400">{label}</p><p className={`text-2xl font-bold ${color}`}>{value}</p></div>;
}

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return <div><h3 className="text-lg font-semibold mb-3">{title}</h3>{children}</div>;
}

function InfoTable({ columns, rows }: { columns: string[]; rows: (string | number | undefined)[][] }) {
  if (rows.length === 0) return <p className="text-gray-500 text-sm">No data.</p>;
  return <div className="overflow-x-auto border border-border rounded-lg"><table className="w-full text-sm"><thead className="bg-surface-muted"><tr>{columns.map((c, i) => <th key={i} className="text-left px-4 py-2 text-gray-400 font-medium">{c}</th>)}</tr></thead><tbody>{rows.map((row, i) => <tr key={i} className="border-t border-border hover:bg-surface-light/50"><td className="px-4 py-2">{row[0]}</td>{row.slice(1).map((cell, j) => <td key={j} className="px-4 py-2 text-gray-300">{cell ?? ''}</td>)}</tr>)}</tbody></table></div>;
}
