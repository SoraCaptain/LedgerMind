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
        <div className="grid grid-cols-2 md:grid-cols-4 gap-3 md:gap-4">
          <StatCard label="Income" value={`${parseFloat(summary.total_income).toLocaleString()} ${summary.base_currency}`} color="text-green-400" />
          <StatCard label="Expense" value={`${parseFloat(summary.total_expense).toLocaleString()} ${summary.base_currency}`} color="text-red-400" />
          <StatCard label="Net" value={`${parseFloat(summary.net).toLocaleString()} ${summary.base_currency}`} color={summary.net >= 0 ? 'text-green-400' : 'text-red-400'} />
          <StatCard label="Count" value={summary.transaction_count} color="text-blue-400" />
        </div>
      )}
      <Section title="Account Balances">
        <InfoTable
          columns={['Account', 'Type', 'Balance', 'Currency']}
          rows={(balances || []).map((b: any) => [b.off_book ? `${b.account_name} ·表外` : b.account_name, b.account_type, b.balance.toLocaleString(), b.balance_currency])}
          mobileItem={([name, type, balance, currency]) => (
            <MobileRow
              left={<span className="font-medium text-gray-200">{name}</span>}
              sub={<span className="text-gray-500">{type}</span>}
              right={<span className={`font-semibold tabular-nums ${Number(String(balance).replace(/,/g, '')) < 0 ? 'text-red-400' : 'text-gray-100'}`}>{balance} <span className="text-xs text-gray-500">{currency}</span></span>}
            />
          )}
        />
      </Section>
      <Section title={`Recent Transactions (${txs?.length ?? 0})`}>
        <InfoTable
          columns={['ID', 'Type', 'Amount', 'Currency', 'Base', 'Time']}
          rows={(txs || []).map((t: any) => [t.id, t.type, fmtAmount(t.original_amount), t.currency, fmtAmount(t.base_amount), fmtDateTime(t.txn_date ?? t.created_at)])}
          mobileItem={([id, type, amount, currency, base, time]) => (
            <MobileRow
              left={<><span className="text-xs text-gray-500 mr-1.5">#{id}</span><TypeBadge type={String(type)} /></>}
              right={<span className={`font-semibold tabular-nums ${type === 'expense' ? 'text-red-400' : type === 'income' ? 'text-green-400' : type === 'adjustment' ? 'text-amber-400' : 'text-blue-400'}`}>{amount} <span className="text-xs text-gray-500">{currency}</span></span>}
              sub={<span className="text-gray-500">≈ {base} · {time}</span>}
            />
          )}
        />
      </Section>
      {jetson?.available && (
        <Section title="🖥 Jetson Stats">
          <div className="grid grid-cols-2 md:grid-cols-4 gap-3 md:gap-4">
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
  return <div className="bg-surface-light border border-border rounded-lg p-3 md:p-4"><p className="text-xs md:text-sm text-gray-400">{label}</p><p className={`text-lg md:text-2xl font-bold ${color}`}>{value}</p></div>;
}

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return <div><h3 className="text-lg font-semibold mb-3">{title}</h3>{children}</div>;
}

/** Generic two-line mobile list row: main line (left/right) + optional sub line. */
export function MobileRow({ left, right, sub, onClick }: { left?: React.ReactNode; right?: React.ReactNode; sub?: React.ReactNode; onClick?: () => void }) {
  return (
    <div className={`px-4 py-3 border-b border-border last:border-b-0${onClick ? ' cursor-pointer active:bg-surface-muted' : ''}`} onClick={onClick}>
      <div className="flex items-center justify-between gap-3">
        <div className="min-w-0 truncate flex items-center">{left}</div>
        <div className="flex-shrink-0 text-right">{right}</div>
      </div>
      {sub && <div className="mt-1 text-xs flex items-center">{sub}</div>}
    </div>
  );
}

export function TypeBadge({ type }: { type: string }) {
  const style =
    type === 'expense' ? 'bg-red-500/15 text-red-400'
    : type === 'income' ? 'bg-green-500/15 text-green-400'
    : type === 'adjustment' ? 'bg-amber-500/15 text-amber-400'
    : 'bg-blue-500/15 text-blue-400';
  const label = type === 'adjustment' ? '调整' : type;
  return <span className={`px-1.5 py-0.5 rounded text-xs font-medium ${style}`}>{label}</span>;
}

function InfoTable({
  columns,
  rows,
  mobileItem,
}: {
  columns: string[];
  rows: (string | number | undefined)[][];
  mobileItem?: (row: (string | number | undefined)[]) => React.ReactNode;
}) {
  if (rows.length === 0) return <p className="text-gray-500 text-sm">No data.</p>;
  return (
    <>
      {/* Desktop: table */}
      <div className="hidden md:block overflow-x-auto border border-border rounded-lg">
        <table className="w-full text-sm">
          <thead className="bg-surface-muted">
            <tr>{columns.map((c, i) => <th key={i} className="text-left px-4 py-2 text-gray-400 font-medium">{c}</th>)}</tr>
          </thead>
          <tbody>
            {rows.map((row, i) => (
              <tr key={i} className="border-t border-border hover:bg-surface-light/50">
                <td className="px-4 py-2">{row[0]}</td>
                {row.slice(1).map((cell, j) => <td key={j} className="px-4 py-2 text-gray-300">{cell ?? ''}</td>)}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {/* Mobile: card list */}
      {mobileItem && (
        <div className="md:hidden border border-border rounded-lg bg-surface-light">
          {rows.map((row, i) => <div key={i}>{mobileItem(row)}</div>)}
        </div>
      )}
    </>
  );
}
