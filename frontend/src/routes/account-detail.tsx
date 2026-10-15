import { useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { Trash2, Plus } from 'lucide-react';
import { api, parseApiError } from '../lib/api';
import { fmtDateTime } from '../lib/utils';
import { EditTxDialog, AddTxDialog } from '../components/ui/TxDialogs';
import { useT } from '../lib/i18n';
import { typeLabel } from './dashboard';

type Account = {
  id: number;
  name: string;
  type: string;
  default_currency: string;
  notes?: string | null;
  number?: string | null;
  off_book?: boolean;
};

type BalanceRow = {
  account_id: number | string;
  balance: number | string;
  balance_currency?: string;
};

// Income/expense totals in the account's own currency (server-side conversion —
// txns may sit in ledgers whose base currency differs from the account's)
type AccountSummary = {
  currency: string;
  total_income: number | string;
  total_expense: number | string;
};

type Tx = {
  id: number;
  type: 'expense' | 'income' | 'transfer' | 'adjustment';
  account_id: number;
  to_account_id?: number | null;
  to_amount?: number | string | null;
  to_currency?: string | null;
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

/** Amount shown for this account's perspective: transfers out are negative.
 * adjustment amounts are already signed (positive=increase, negative=decrease). */
function signedAmount(t: Tx, accountId: number): number | null {
  const amt = toNumber(t.original_amount);
  if (amt === null) return null;
  if (t.type === 'transfer') return t.to_account_id === accountId ? toNumber(t.to_amount) ?? amt : -amt;
  if (t.type === 'adjustment') return amt;
  return t.type === 'expense' ? -amt : amt;
}

/** Currency label for this account's perspective: the destination snapshot
 * for the inbound side of a cross-currency transfer, else the txn currency. */
function displayCurrency(t: Tx, accountId: number): string {
  return t.type === 'transfer' && t.to_account_id === accountId && t.to_currency
    ? t.to_currency
    : t.currency;
}

export function AccountDetail() {
  const { id } = useParams<{ id: string }>();
  const accountId = Number(id);
  const qc = useQueryClient();
  const tr = useT();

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

  const { data: summary } = useQuery<AccountSummary>({
    queryKey: ['account-summary', accountId],
    queryFn: () => api.get<AccountSummary>(`/accounts/${accountId}/summary`),
    enabled: Number.isFinite(accountId),
  });
  const summaryCurrency = summary?.currency ?? account?.default_currency;

  const { data: categories } = useQuery<any[]>({
    queryKey: ['categories'],
    queryFn: () => api.get('/categories/'),
  });
  const catMap = Object.fromEntries((categories ?? []).map((c: any) => [String(c.id), c.name]));

  const { data: accounts } = useQuery<any[]>({
    queryKey: ['accounts'],
    queryFn: () => api.get('/accounts/'),
  });
  const { data: ledgers } = useQuery<any[]>({
    queryKey: ['ledgers'],
    queryFn: () => api.get('/ledgers/'),
  });

  const refreshTx = () => {
    qc.invalidateQueries({ queryKey: ['txs'] });
    qc.invalidateQueries({ queryKey: ['balances'] });
    qc.invalidateQueries({ queryKey: ['account-summary'] });
    qc.invalidateQueries({ queryKey: ['account', accountId] });
  };

  const deleteTx = useMutation({
    mutationFn: (txId: number) => api.del(`/transactions/${txId}`),
    onSuccess: refreshTx,
  });

  // Click-a-row edit dialog (title / amount / date) — same as the Transactions page
  const [editing, setEditing] = useState<Tx | null>(null);
  const updateTx = useMutation({
    mutationFn: ({ id, body }: { id: number; body: any }) => api.put(`/transactions/${id}`, body),
    onSuccess: () => { refreshTx(); setEditing(null); },
  });

  // 表外/普通切换 — stats membership of this account's txns flips with it
  const toggleOffBook = useMutation({
    mutationFn: (offBook: boolean) => api.put(`/accounts/${accountId}`, { off_book: offBook }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['account', accountId] });
      qc.invalidateQueries({ queryKey: ['accounts'] });
      qc.invalidateQueries({ queryKey: ['balances'] });
    },
  });

  // 卡号编辑 — 月结单自动匹配的 key
  const [editingNumber, setEditingNumber] = useState(false);
  const [numberDraft, setNumberDraft] = useState('');
  const saveNumber = useMutation({
    mutationFn: (number: string) => api.put(`/accounts/${accountId}`, { number }),
    onSuccess: () => {
      setEditingNumber(false);
      qc.invalidateQueries({ queryKey: ['account', accountId] });
      qc.invalidateQueries({ queryKey: ['accounts'] });
    },
  });

  // “添加交易” modal
  const [adding, setAdding] = useState(false);
  const createTx = useMutation({
    mutationFn: (body: any) => api.post('/transactions/', body),
    onSuccess: () => { refreshTx(); setAdding(false); },
  });

  const list = txs ?? [];

  if (accountError) {
    return (
      <div className="space-y-4">
        <Link to="/accounts" className="text-sm text-gray-400 hover:text-gray-200">{tr('acctd.back')}</Link>
        <p className="text-red-400">{tr('acctd.notFound')}</p>
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <div className="flex items-center gap-3">
        <Link to="/accounts" className="text-sm text-gray-400 hover:text-gray-200" title={tr('acctd.backTitle')}>←</Link>
        <h2 className="text-xl md:text-2xl font-bold truncate">🏦 {account?.name ?? tr('acctd.fallbackName', { id: accountId })}</h2>
        {account && (
          <span className="px-2 py-0.5 border border-border rounded text-xs text-gray-400">{account.type}</span>
        )}
        {account && !editingNumber && (
          <span
            className="px-2 py-0.5 border border-border rounded text-xs text-gray-400 cursor-pointer hover:text-gray-200 hover:border-gray-500"
            title={tr('acctd.numberTitle')}
            onClick={() => { setNumberDraft(account.number ?? ''); setEditingNumber(true); }}
          >
            {account.number ? `··${account.number.slice(-4)}` : tr('acctd.numberUnset')}
          </span>
        )}
        {account && editingNumber && (
          <span className="flex items-center gap-1">
            <input
              autoFocus
              className="bg-surface border border-border rounded px-2 py-1 text-xs w-44"
              placeholder={tr('acctd.numberPh')}
              value={numberDraft}
              onChange={e => setNumberDraft(e.target.value)}
              onKeyDown={e => {
                if (e.key === 'Enter') saveNumber.mutate(numberDraft);
                if (e.key === 'Escape') setEditingNumber(false);
              }}
            />
            <button
              className="px-2 py-1 rounded text-xs bg-blue-600 hover:bg-blue-500 disabled:opacity-50"
              disabled={saveNumber.isPending}
              onClick={() => saveNumber.mutate(numberDraft)}
            >{tr('common.save')}</button>
            <button
              className="px-2 py-1 rounded text-xs text-gray-400 hover:text-gray-200"
              onClick={() => setEditingNumber(false)}
            >{tr('common.cancel')}</button>
          </span>
        )}
        {account?.off_book && (
          <span className="px-2 py-0.5 rounded text-xs bg-amber-500/15 text-amber-400 border border-amber-500/30" title={tr('acct.offBookTitle')}>
            {tr('acct.offBookLabel')}
          </span>
        )}
        {account && (
          <button
            className="px-2.5 py-1 border border-border rounded text-xs text-gray-300 hover:text-gray-100 hover:border-gray-500 disabled:opacity-50"
            disabled={toggleOffBook.isPending}
            title={account.off_book ? tr('acctd.turnOnTitle') : tr('acctd.turnOffTitle')}
            onClick={() => {
              const turningOff = !account.off_book;
              const n = txs?.length ?? 0;
              const ok = window.confirm(turningOff
                ? tr('acctd.turnOffConfirm', { n })
                : tr('acctd.turnOnConfirm', { n }));
              if (ok) toggleOffBook.mutate(turningOff);
            }}
          >
            {account.off_book ? tr('acctd.turnOnBook') : tr('acctd.turnOffBook')}
          </button>
        )}
        <span className="flex-1" />
        <button
          className="flex items-center gap-1.5 px-3 py-1.5 bg-blue-600 hover:bg-blue-500 active:bg-blue-700 rounded text-sm font-medium"
          onClick={() => setAdding(true)}
        >
          <Plus size={16} />
          {tr('acctd.addTx')}
        </button>
      </div>
      {account?.notes && <p className="text-sm text-gray-400">{account.notes}</p>}

      {/* Summary cards */}
      <div className="flex flex-wrap gap-3">
        <div className="bg-surface-light border border-border rounded-lg p-4 w-fit min-w-[10rem]">
          <p className="text-sm text-gray-400">{tr('acctd.balance')} {balanceCurrency ? `(${balanceCurrency})` : ''}</p>
          <p className={`text-2xl font-bold ${balance !== null && balance < 0 ? 'text-red-400' : 'text-gray-100'}`}>
            {balance !== null ? formatAmount(balance, balanceCurrency) : '—'}
          </p>
        </div>
        <div className="bg-surface-light border border-border rounded-lg p-4 w-fit min-w-[10rem]">
          <p className="text-sm text-gray-400">{tr('acctd.totalIn')} {summaryCurrency ? `(${summaryCurrency})` : ''}</p>
          <p className="text-2xl font-bold text-green-400">{summary ? formatAmount(toNumber(summary.total_income) ?? 0, summary.currency) : '—'}</p>
        </div>
        <div className="bg-surface-light border border-border rounded-lg p-4 w-fit min-w-[10rem]">
          <p className="text-sm text-gray-400">{tr('acctd.totalOut')} {summaryCurrency ? `(${summaryCurrency})` : ''}</p>
          <p className="text-2xl font-bold text-red-400">{summary ? formatAmount(toNumber(summary.total_expense) ?? 0, summary.currency) : '—'}</p>
        </div>
      </div>

      {/* Transactions */}
      {/* Desktop: table */}
      {/* Desktop: table — table-fixed + percent colgroup keeps columns put
          across language switches and spreads surplus width evenly. */}
      <div className="hidden md:block overflow-x-auto border border-border rounded-lg">
        <table className="w-full table-fixed min-w-[62rem] text-sm">
          <colgroup>
            <col className="w-14" />
            <col className="w-[13%]" />
            <col className="w-[13%]" />
            <col className="w-[13%]" />
            <col className="w-[12%]" />
            <col className="w-[22%]" />
            <col className="w-[17%]" />
            <col className="w-10" />
          </colgroup>
          <thead className="bg-surface-muted">
            <tr>
              <th className="px-3 py-2 text-left text-gray-400">{tr('dash.colId')}</th>
              <th className="px-3 py-2 text-left text-gray-400">{tr('tx.labelType')}</th>
              <th className="px-3 py-2 text-right text-gray-400">{tr('tx.labelAmount')}</th>
              <th className="px-3 py-2 text-right text-gray-400">{tr('dash.colBase')}</th>
              <th className="px-3 py-2 text-left text-gray-400">{tr('tx.labelCategory')}</th>
              <th className="px-3 py-2 text-left text-gray-400">{tr('tx.labelTitle')}</th>
              <th className="px-3 py-2 text-left text-gray-400">{tr('tx.labelTime')}</th>
              <th className="px-3 py-2" />
            </tr>
          </thead>
          <tbody>
            {list.map((t: Tx) => {
              const signed = signedAmount(t, accountId);
              const isOut = signed !== null && signed < 0;
              return (
                <tr key={t.id} className="border-t border-border hover:bg-surface-light/50 cursor-pointer" onClick={() => setEditing(t)} title={tr('tx.clickEdit')}>
                  <td className="px-3 py-2">{t.id}</td>
                  <td className="px-3 py-2 whitespace-nowrap">
                    {t.type === 'transfer' ? (isOut ? tr('acctd.transferOut') : tr('acctd.transferIn')) : typeLabel(tr, t.type)}
                  </td>
                  <td className={`px-3 py-2 tabular-nums text-right whitespace-nowrap ${isOut ? 'text-red-400' : 'text-green-400'}`}>
                    {signed !== null ? formatAmount(Math.abs(signed), displayCurrency(t, accountId)) : t.original_amount}
                    {t.foreign_currency && (
                      <span className="text-xs text-gray-500"> @ {String(t.foreign_currency_rate ?? '—')}</span>
                    )}
                  </td>
                  <td className="px-3 py-2 tabular-nums text-right text-gray-400 whitespace-nowrap">{formatAmount(Number(t.base_amount), t.base_currency)}</td>
                  <td className="px-3 py-2 truncate">{t.category_id ? (catMap[String(t.category_id)] ?? t.category_id) : '—'}</td>
                  <td className="px-3 py-2 truncate">{t.title || t.merchant || t.notes || ''}</td>
                  <td className="px-3 py-2 text-gray-400 whitespace-nowrap">{fmtDateTime(t.txn_date ?? t.created_at)}</td>
                  <td className="px-3 py-2">
                    <button className="text-red-400 hover:text-red-300 text-xs p-1" onClick={(e) => { e.stopPropagation(); deleteTx.mutate(t.id); }}>🗑</button>
                  </td>
                </tr>
              );
            })}
            {txs && list.length === 0 && (
              <tr className="border-t border-border">
                <td colSpan={8} className="px-3 py-2 text-gray-500">{tr('acctd.none')}</td>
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
              type={t.type === 'transfer' ? (isOut ? tr('acctd.transferOut') : tr('acctd.transferIn')) : typeLabel(tr, t.type)}
              amount={signed !== null ? formatAmount(Math.abs(signed), displayCurrency(t, accountId)) : String(t.original_amount)}
              rateNote={t.foreign_currency ? `@ ${String(t.foreign_currency_rate ?? '—')}` : undefined}
              base={formatAmount(Number(t.base_amount), t.base_currency)}
              category={t.category_id ? (catMap[String(t.category_id)] ?? String(t.category_id)) : undefined}
              title={t.title || t.merchant || ''}
              time={fmtDateTime(t.txn_date ?? t.created_at)}
              isOut={isOut}
              onClick={() => setEditing(t)}
              onDelete={() => deleteTx.mutate(t.id)}
            />
          );
        })}
        {txs && list.length === 0 && (
          <p className="px-4 py-3 text-gray-500">{tr('acctd.none')}</p>
        )}
      </div>

      {/* Edit dialog (same as Transactions page) */}
      {editing && (
        <EditTxDialog
          tx={editing}
          ledgers={ledgers ?? []}
          categories={categories ?? []}
          accounts={accounts ?? []}
          saving={updateTx.isPending}
          error={updateTx.isError ? parseApiError(updateTx.error) : null}
          onSave={(body) => updateTx.mutate({ id: editing.id, body })}
          onClose={() => setEditing(null)}
        />
      )}

      {/* Add-transaction modal */}
      {adding && (
        <AddTxDialog
          accounts={accounts ?? []}
          categories={categories ?? []}
          ledgers={ledgers ?? []}
          defaultAccountId={String(accountId)}
          defaultCurrency={account?.default_currency}
          saving={createTx.isPending}
          error={createTx.isError ? parseApiError(createTx.error) : null}
          onSave={(body) => createTx.mutate(body)}
          onClose={() => setAdding(false)}
        />
      )}
    </div>
  );
}

function MobileTxCard({
  type, amount, rateNote, base, category, title, time, isOut, onDelete, onClick,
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
  onClick?: () => void;
}) {
  const tr = useT();
  return (
    <div className="px-4 py-3 border-b border-border last:border-b-0 cursor-pointer active:bg-surface-muted" onClick={onClick}>
      <div className="flex items-center justify-between gap-3">
        <div className="min-w-0 flex items-center gap-2">
          <span className={`px-1.5 py-0.5 rounded text-xs font-medium flex-shrink-0 ${isOut ? 'bg-red-500/15 text-red-400' : 'bg-green-500/15 text-green-400'}`}>{type}</span>
          <span className="truncate">{title}</span>
        </div>
        <div className="flex items-center gap-2 flex-shrink-0">
          <span className={`font-semibold tabular-nums ${isOut ? 'text-red-400' : 'text-green-400'}`}>{amount}</span>
          <button className="p-1.5 -m-1 text-gray-500 active:text-red-400" aria-label={tr('acct.deleteAria')} onClick={(e) => { e.stopPropagation(); onDelete(); }}>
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
