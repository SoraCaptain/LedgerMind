import { useQuery } from '@tanstack/react-query';
import { api } from '../lib/api';
import { fmtDateTime, fmtAmount } from '../lib/utils';
import { StatCard, SummaryCards } from '../components/reports/SummaryCards';
import { useT } from '../lib/i18n';
import type { TfKey } from '../lib/i18n';

export function Dashboard() {
  const tr = useT();
  const { data: balances } = useQuery<any[]>({ queryKey: ['balances'], queryFn: () => api.get('/reports/balance') });
  const { data: txs } = useQuery<any[]>({ queryKey: ['recent-txs'], queryFn: () => api.get('/transactions/?limit=10') });
  const { data: jetson } = useQuery<any>({ queryKey: ['jetson'], queryFn: () => api.get('/metrics/jetson') });
  // raw txn-type enums for the mobile card's badge/colors — the table cell
  // itself carries the translated label, so the enum can't travel in `rows`
  const rawTypeById = new Map((txs ?? []).map((t: any) => [t.id, t.type]));

  return (
    <div className="space-y-6">
      <h2 className="text-2xl font-bold">{tr('dash.title')}</h2>
      <SummaryCards />
      <Section title={tr('dash.balances')}>
        <InfoTable
          columns={[tr('dash.colAccount'), tr('dash.colType'), tr('dash.colBalance'), tr('dash.colCurrency')]}
          colWidths={['', 'w-28', 'w-32', 'w-20']}
          rows={(balances || []).map((b: any) => [b.off_book ? `${b.account_name} ${tr('dash.offBookSuffix')}` : b.account_name, b.account_type, b.balance.toLocaleString(), b.balance_currency])}
          mobileItem={([name, type, balance, currency]) => (
            <MobileRow
              left={<span className="font-medium text-gray-200">{name}</span>}
              sub={<span className="text-gray-500">{type}</span>}
              right={<span className={`font-semibold tabular-nums ${Number(String(balance).replace(/,/g, '')) < 0 ? 'text-red-400' : 'text-gray-100'}`}>{balance} <span className="text-xs text-gray-500">{currency}</span></span>}
            />
          )}
        />
      </Section>
      <Section title={tr('dash.recent', { n: txs?.length ?? 0 })}>
        <InfoTable
          columns={[tr('dash.colId'), tr('dash.colType'), tr('dash.colAmount'), tr('dash.colCurrency'), tr('dash.colBase'), tr('dash.colTime')]}
          colWidths={['w-14', 'w-24', 'w-28', 'w-16', 'w-28', 'w-36']}
          rows={(txs || []).map((t: any) => [t.id, typeLabel(tr, t.type), fmtAmount(t.original_amount), t.currency, fmtAmount(t.base_amount), fmtDateTime(t.txn_date ?? t.created_at)])}
          mobileItem={([id, type, amount, currency, base, time]) => {
            const raw = String(rawTypeById.get(Number(id)) ?? type);
            return (
              <MobileRow
                left={<><span className="text-xs text-gray-500 mr-1.5">#{id}</span><TypeBadge type={raw} /></>}
                right={<span className={`font-semibold tabular-nums ${raw === 'expense' ? 'text-red-400' : raw === 'income' ? 'text-green-400' : raw === 'adjustment' ? 'text-amber-400' : raw === 'refund' ? 'text-indigo-300' : raw === 'proxy_out' ? 'text-teal-300' : raw === 'proxy_in' ? 'text-cyan-300' : 'text-blue-400'}`}>{amount} <span className="text-xs text-gray-500">{currency}</span></span>}
                sub={<span className="text-gray-500">≈ {base} · {time}</span>}
              />
            );
          }}
        />
      </Section>
      {jetson?.available && (
        <Section title={tr('dash.jetson')}>
          <div className="grid grid-cols-2 md:grid-cols-4 gap-3 md:gap-4">
            <StatCard label="CPU" value={`${jetson.cpu_percent}%`} color="text-blue-400" />
            <StatCard label="GPU" value={`${jetson.gpu_percent}%`} color="text-purple-400" />
            <StatCard label={tr('dash.temp')} value={`${jetson.temperature_c}°C`} color="text-orange-400" />
            <StatCard label={tr('dash.ram')} value={`${jetson.ram_percent}%`} color="text-yellow-400" />
          </div>
        </Section>
      )}
    </div>
  );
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

const TYPE_LABEL_KEYS: Record<string, TfKey> = {
  expense: 'type.expense',
  income: 'type.income',
  transfer: 'type.transfer',
  adjustment: 'type.adjustment',
  refund: 'type.refund',
  proxy_out: 'type.proxy_out',
  proxy_in: 'type.proxy_in',
};

/** Translated label for a txn type enum; unknown values pass through raw. */
export function typeLabel(tr: (key: TfKey) => string, type: string): string {
  const key = TYPE_LABEL_KEYS[type];
  return key ? tr(key) : type;
}

export function TypeBadge({ type }: { type: string }) {
  const tr = useT();
  const style =
    type === 'expense' ? 'bg-red-500/15 text-red-400'
    : type === 'income' ? 'bg-green-500/15 text-green-400'
    : type === 'adjustment' ? 'bg-amber-500/15 text-amber-400'
    : type === 'refund' ? 'bg-indigo-500/15 text-indigo-300'
    : type === 'proxy_out' ? 'bg-teal-500/15 text-teal-300'
    : type === 'proxy_in' ? 'bg-cyan-500/15 text-cyan-300'
    : 'bg-blue-500/15 text-blue-400';
  const label = TYPE_LABEL_KEYS[type] ? tr(TYPE_LABEL_KEYS[type]) : type;
  return <span className={`px-1.5 py-0.5 rounded text-xs font-medium ${style}`}>{label}</span>;
}

export function InfoTable({
  columns,
  colWidths,
  rows,
  mobileItem,
}: {
  columns: string[];
  /** Per-column width classes for a fixed layout — the declared widths keep
   *  columns put when the UI language changes label widths ('' = flex). */
  colWidths?: string[];
  rows: (string | number | undefined)[][];
  mobileItem?: (row: (string | number | undefined)[]) => React.ReactNode;
}) {
  const tr = useT();
  if (rows.length === 0) return <p className="text-gray-500 text-sm">{tr('common.noData')}</p>;
  return (
    <>
      {/* Desktop: table */}
      <div className="hidden md:block overflow-x-auto border border-border rounded-lg">
        <table className={colWidths ? 'w-full table-fixed text-sm' : 'w-full text-sm'}>
          {colWidths && (
            <colgroup>
              {colWidths.map((w, i) => <col key={i} className={w || undefined} />)}
            </colgroup>
          )}
          <thead className="bg-surface-muted">
            <tr>{columns.map((c, i) => <th key={i} className="text-left px-4 py-2 text-gray-400 font-medium">{c}</th>)}</tr>
          </thead>
          <tbody>
            {rows.map((row, i) => (
              <tr key={i} className="border-t border-border hover:bg-surface-light/50">
                <td className="px-4 py-2 truncate">{row[0]}</td>
                {row.slice(1).map((cell, j) => <td key={j} className="px-4 py-2 text-gray-300 truncate">{cell ?? ''}</td>)}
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
