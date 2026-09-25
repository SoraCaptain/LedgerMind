import { Link, useParams } from 'react-router-dom';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { Trash2 } from 'lucide-react';
import { api } from '../lib/api';
import { useUserId } from '../lib/auth';
import { fmtDateTime } from '../lib/utils';

type Account = {
  id: number;
  name: string;
  type: string;
  default_currency: string;
  notes?: string | null;
};

type BalanceRow = {
  account_id: number | string;
  balance: number | string;
  balance_currency?: string;
};

type Tx = {
  id: number;
  type: 'expense' | 'income' | 'transfer';
  account_id: number;
  to_account_id?: number | null;
  original_amount: number | string;
  currency: string;
  base_amount: number | string;
  base_currency: string;
  foreign_currency?: string | null;
  foreign_currency_rate?: number | string | null;
  category_id?: number | null;
  title?: string | null;
  merchant?: string | null;
  notes?: string | null;
  txn_date?: string | null;
  created_at: string;
};

function toNumber(value: unknown): number | null {
  if (value === null || value === undefined || value === '') return null;
  const n = typeof value === 'number' ? value : Number(value);
  return Number.isFinite(n) ? n : null;
}

function formatAmount(value: number, currency?: string | null): string {
  const amount = value.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  return currency ? `${amount} ${currency}` : amount;
}

/** Amount shown for this account's perspective: transfers out are negative. */
function signedAmount(t: Tx, accountId: number): number | null {
  const amt = toNumber(t.original_amount);
  if (amt === null) return null;
  if (t.type === 'transfer') return t.to_account_id === accountId ? amt : -amt;
  return t.type === 'expense' ? -amt : amt;
}

export function AccountDetail() {
  const { id } = useParams<{ id: string }>();
  const accountId = Number(id);
  const qc = useQueryClient();
  const userId = useUserId();

  const { data: account, error: accountError } = useQuery<Account>({
    queryKey: ['account', accountId],
    queryFn: () => api.get<Account>(`/accounts/${accountId}`),
    enabled: Number.isFinite(accountId),
  });

  const { data: balances } = useQuery<BalanceRow[]>({
    queryKey: ['balances'],
    queryFn: () => api.get<BalanceRow[]>('/reports/balance'),
  });
  const balanceRow = (balances ?? []).find((b: BalanceRow) => String(b.account_id) === String(accountId));
  const balance = toNumber(balanceRow?.balance);
  const balanceCurrency = balanceRow?.balance_currency ?? account?.default_currency;

  const { data: txs } = useQuery<Tx[]>({
    queryKey: ['txs', 'account', accountId],
    queryFn: () => api.get<Tx[]>(`/transactions/?account_id=${accountId}&limit=500`),
    enabled: Number.isFinite(accountId),
  });

  const { data: categories } = useQuery<any[]>({
    queryKey: ['categories'],
    queryFn: () => api.get(`/categories/?user_id=${userId}`),
  });
  const catMap = Object.fromEntries((categories ?? []).map((c: any) => [String(c.id), c.name]));

  const deleteTx = useMutation({
    mutationFn: (txId: number) => api.del(`/transactions/${txId}`),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['txs'] });
      qc.invalidateQueries({ queryKey: ['balances'] });
    },
  });

  const list = txs ?? [];
  // Income / expense totals in base currency (transfers excluded — they net to zero across accounts)
  let totalIn = 0;
  let totalOut = 0;
  for (const t of list) {
    const base = toNumber(t.base_amount);
    if (base === null) continue;
    if (t.type === 'income') totalIn += base;
    else if (t.type === 'expense') totalOut += base;
  }
  const baseCurrency = list[0]?.base_currency ?? balanceCurrency;

  if (accountError) {
    return (
      <div className="space-y-4">
        <Link to="/accounts" className="text-sm text-gray-400 hover:text-gray-200">← Accounts</Link>
        <p className="text-red-400">Account not found.</p>
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <div className="flex items-center gap-3">
        <Link to="/accounts" className="text-sm text-gray-400 hover:text-gray-200" title="返回账户列表">←</Link>
        <h2 className="text-xl md:text-2xl font-bold truncate">🏦 {account?.name ?? `Account #${accountId}`}</h2>
        {account && (
          <span className="px-2 py-0.5 border border-border rounded text-xs text-gray-400">{account.type}</span>
        )}
      </div>
      {account?.notes && <p className="text-sm text-gray-400">{account.notes}</p>}

      {/* Summary cards */}
      <div className="flex flex-wrap gap-3">
        <div className="bg-surface-light border border-border rounded-lg p-4 w-fit min-w-[10rem]">
          <p className="text-sm text-gray-400">Balance {balanceCurrency ? `(${balanceCurrency})` : ''}</p>
          <p className={`text-2xl font-bold ${balance !== null && balance < 0 ? 'text-red-400' : 'text-gray-100'}`}>
            {balance !== null ? formatAmount(balance, balanceCurrency) : '—'}
          </p>
        </div>
        <div className="bg-surface-light border border-border rounded-lg p-4 w-fit min-w-[10rem]">
          <p className="text-sm text-gray-400">Total In {baseCurrency ? `(${baseCurrency})` : ''}</p>
          <p className="text-2xl font-bold text-green-400">{totalIn.toLocaleString()}</p>
        </div>
        <div className="bg-surface-light border border-border rounded-lg p-4 w-fit min-w-[10rem]">
          <p className="text-sm text-gray-400">Total Out {baseCurrency ? `(${baseCurrency})` : ''}</p>
          <p className="text-2xl font-bold text-red-400">{totalOut.toLocaleString()}</p>
        </div>
      </div>

      {/* Transactions */}
      {/* Desktop: table */}
      <div className="hidden md:block overflow-x-auto border border-border rounded-lg">
        <table className="w-full text-sm">
          <thead className="bg-surface-muted">
            <tr>
              {['ID', 'Type', 'Amount', 'Base', 'Category', 'Title', 'Time', ''].map((c, i) => (
                <th key={i} className={`px-3 py-2 text-gray-400 ${c === 'Amount' || c === 'Base' ? 'text-right' : 'text-left'}`}>{c}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {list.map((t: Tx) => {
              const signed = signedAmount(t, accountId);
              const isOut = signed !== null && signed < 0;
              return (
                <tr key={t.id} className="border-t border-border hover:bg-surface-light/50">
                  <td className="px-3 py-2">{t.id}</td>
                  <td className="px-3 py-2">
                    {t.type === 'transfer' ? (isOut ? 'transfer →' : '← transfer') : t.type}
                  </td>
                  <td className={`px-3 py-2 tabular-nums text-right ${isOut ? 'text-red-400' : 'text-green-400'}`}>
                    {signed !== null ? formatAmount(Math.abs(signed), t.currency) : t.original_amount}
                    {t.foreign_currency && (
                      <span className="text-xs text-gray-500"> @ {String(t.foreign_currency_rate ?? '—')}</span>
                    )}
                  </td>
                  <td className="px-3 py-2 tabular-nums text-right text-gray-400">{formatAmount(Number(t.base_amount), t.base_currency)}</td>
                  <td className="px-3 py-2">{t.category_id ? (catMap[String(t.category_id)] ?? t.category_id) : '—'}</td>
                  <td className="px-3 py-2">{t.title || t.merchant || t.notes || ''}</td>
                  <td className="px-3 py-2 text-gray-400 whitespace-nowrap">{fmtDateTime(t.txn_date ?? t.created_at)}</td>
                  <td className="px-3 py-2">
                    <button className="text-red-400 hover:text-red-300 text-xs p-1" onClick={() => deleteTx.mutate(t.id)}>🗑</button>
                  </td>
                </tr>
              );
            })}
            {txs && list.length === 0 && (
              <tr className="border-t border-border">
                <td colSpan={8} className="px-3 py-2 text-gray-500">No transactions for this account.</td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
      {/* Mobile: card list */}
      <div className="md:hidden border border-border rounded-lg bg-surface-light">
        {list.map((t: Tx) => {
          const signed = signedAmount(t, accountId);
          const isOut = signed !== null && signed < 0;
          return (
            <MobileTxCard
              key={t.id}
              type={t.type === 'transfer' ? (isOut ? '转出' : '转入') : t.type}
              amount={signed !== null ? formatAmount(Math.abs(signed), t.currency) : String(t.original_amount)}
              rateNote={t.foreign_currency ? `@ ${String(t.foreign_currency_rate ?? '—')}` : undefined}
              base={formatAmount(Number(t.base_amount), t.base_currency)}
              category={t.category_id ? (catMap[String(t.category_id)] ?? String(t.category_id)) : undefined}
              title={t.title || t.merchant || ''}
              time={fmtDateTime(t.txn_date ?? t.created_at)}
              isOut={isOut}
              onDelete={() => deleteTx.mutate(t.id)}
            />
          );
        })}
        {txs && list.length === 0 && (
          <p className="px-4 py-3 text-gray-500">No transactions for this account.</p>
        )}
      </div>
    </div>
  );
}

function MobileTxCard({
  type, amount, rateNote, base, category, title, time, isOut, onDelete,
}: {
  type: string;
  amount: string;
  rateNote?: string;
  base: string;
  category?: string;
  title: string;
  time: string;
  isOut: boolean;
  onDelete: () => void;
}) {
  return (
    <div className="px-4 py-3 border-b border-border last:border-b-0">
      <div className="flex items-center justify-between gap-3">
        <div className="min-w-0 flex items-center gap-2">
          <span className={`px-1.5 py-0.5 rounded text-xs font-medium flex-shrink-0 ${isOut ? 'bg-red-500/15 text-red-400' : 'bg-green-500/15 text-green-400'}`}>{type}</span>
          <span className="truncate">{title}</span>
        </div>
        <div className="flex items-center gap-2 flex-shrink-0">
          <span className={`font-semibold tabular-nums ${isOut ? 'text-red-400' : 'text-green-400'}`}>{amount}</span>
          <button className="p-1.5 -m-1 text-gray-500 active:text-red-400" aria-label="删除" onClick={onDelete}>
            <Trash2 className="w-4 h-4" />
          </button>
        </div>
      </div>
      <div className="mt-1 text-xs text-gray-500 flex items-center justify-between gap-3">
        <span className="truncate">{[category, rateNote].filter(Boolean).join(' · ') || '—'}</span>
        <span className="flex-shrink-0">≈ {base} · {time}</span>
      </div>
    </div>
  );
}
