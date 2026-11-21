import { useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import {
  DndContext,
  PointerSensor,
  KeyboardSensor,
  closestCenter,
  useSensor,
  useSensors,
  type DragEndEvent,
} from '@dnd-kit/core';
import {
  SortableContext,
  arrayMove,
  sortableKeyboardCoordinates,
  useSortable,
  verticalListSortingStrategy,
} from '@dnd-kit/sortable';
import { CSS } from '@dnd-kit/utilities';
import { GripVertical, Trash2 } from 'lucide-react';
import { api, parseApiError } from '../lib/api';
import { useIsMobile } from '../lib/hooks';
import { useT } from '../lib/i18n';

type Account = {
  id: number;
  name: string;
  type: string;
  default_currency: string;
  notes?: string | null;
  number?: string | null;
  sort_order?: number | null;
  off_book?: boolean;
};

type BalanceRow = {
  account_id: number | string;
  account_name?: string;
  account_type?: string;
  default_currency?: string;
  balance: number | string;
  balance_currency?: string;
  off_book?: boolean;
};

function toNumber(value: unknown): number | null {
  if (value === null || value === undefined || value === '') return null;
  const n = typeof value === 'number' ? value : Number(value);
  return Number.isFinite(n) ? n : null;
}

function formatAmount(value: number, currency?: string | null): string {
  return currency ? `${value.toLocaleString()} ${currency}` : value.toLocaleString();
}

/** Display order: manually ordered rows (sort_order 1..N) first, then
 *  never-ordered rows (NULL) appended in pinyin-alphabetical order. */
function computeDisplayOrder(accounts: Account[]): Account[] {
  const manual = accounts
    .filter((a) => a.sort_order != null)
    .sort((x, y) => (x.sort_order as number) - (y.sort_order as number));
  const auto = accounts
    .filter((a) => a.sort_order == null)
    .sort((x, y) => x.name.localeCompare(y.name, 'zh'));
  return [...manual, ...auto];
}

/** One sortable account row — renders <tr> on desktop, card on mobile.
 *  Single useSortable per id (dnd-kit requires one registered node per id). */
function SortableAccountItem({
  account,
  balance,
  currency,
  onDelete,
  mobile,
}: {
  account: Account;
  balance: number | null;
  currency?: string;
  onDelete: (id: number) => void;
  mobile: boolean;
}) {
  const { attributes, listeners, setNodeRef, transform, transition, isDragging } = useSortable({
    id: account.id,
  });
  const tr = useT();

  const dragHandle = (className: string) => (
    <td
      className={className}
      title={tr('acct.dragReorder')}
      {...attributes}
      {...listeners}
    >
      <GripVertical className="w-4 h-4 mx-auto pointer-events-none" />
    </td>
  );

  if (!mobile) {
    return (
      <tr
        ref={setNodeRef}
        style={{ transform: CSS.Transform.toString(transform), transition }}
        className={`border-t border-border ${isDragging ? 'opacity-60 relative z-10 shadow-lg bg-surface-light' : ''}`}
      >
        {dragHandle('w-8 px-2 py-2 text-center text-gray-600 hover:text-gray-300 cursor-grab active:cursor-grabbing select-none')}
        <td className="px-3 py-2 truncate">
          <Link to={`/accounts/${account.id}`} className="text-blue-400 hover:text-blue-300 hover:underline" title={tr('acct.viewDetail')}>
            {account.name}
          </Link>
          {account.off_book && <span className="ml-1.5 px-1.5 py-0.5 rounded text-[10px] bg-amber-500/15 text-amber-400 border border-amber-500/30" title={tr('acct.offBookTitle')}>{tr('acct.offBookLabel')}</span>}
        </td>
        <td className="px-3 py-2">{account.type}</td>
        <td className="px-3 py-2">{account.default_currency}</td>
        <td className={`px-3 py-2 text-right tabular-nums truncate ${balance !== null && balance < 0 ? 'text-red-400' : ''}`}>
          {balance !== null ? formatAmount(balance, currency) : <span className="text-gray-500">—</span>}
        </td>
        <td className="px-3 py-2 break-words">{account.notes}</td>
        <td className="px-3 py-2"><button className="text-red-400 text-xs p-1" onClick={() => onDelete(account.id)}>🗑</button></td>
      </tr>
    );
  }

  return (
    <div
      ref={setNodeRef}
      style={{ transform: CSS.Transform.toString(transform), transition }}
      className={`flex items-center gap-2 px-3 py-3 border-b border-border last:border-b-0 ${
        isDragging ? 'opacity-70 rounded-lg shadow-lg bg-surface-muted' : ''
      }`}
    >
      <button
        className="p-1.5 -ml-1 text-gray-600 active:text-gray-300 cursor-grab active:cursor-grabbing select-none touch-none"
        title={tr('acct.dragReorder')}
        {...attributes}
        {...listeners}
      >
        <GripVertical className="w-4 h-4" />
      </button>
      <Link to={`/accounts/${account.id}`} className="flex-1 min-w-0" title={tr('acct.viewDetail')}>
        <p className="text-blue-400 truncate">
          {account.name}
          {account.off_book && <span className="ml-1.5 px-1.5 py-0.5 rounded text-[10px] bg-amber-500/15 text-amber-400 border border-amber-500/30">{tr('acct.offBookLabel')}</span>}
        </p>
        <p className="text-xs text-gray-500 truncate">
          {account.type} · {account.default_currency}
          {account.notes ? ` · ${account.notes}` : ''}
        </p>
      </Link>
      <span className={`flex-shrink-0 font-semibold tabular-nums ${balance !== null && balance < 0 ? 'text-red-400' : 'text-gray-100'}`}>
        {balance !== null ? formatAmount(balance, currency) : <span className="text-gray-500">—</span>}
      </span>
      <button
        className="p-2 -mr-1 text-gray-500 active:text-red-400"
        aria-label={tr('acct.deleteAria')}
        onClick={() => onDelete(account.id)}
      >
        <Trash2 className="w-4 h-4" />
      </button>
    </div>
  );
}

export function Accounts() {
  const qc = useQueryClient();
  const isMobile = useIsMobile();
  const tr = useT();
  const { data: accounts } = useQuery<Account[]>({ queryKey: ['accounts'], queryFn: () => api.get('/accounts/') });
  const { data } = useQuery<BalanceRow[]>({ queryKey: ['balances'], queryFn: () => api.get<BalanceRow[]>('/reports/balance') });
  const [form, setForm] = useState({ name: '', type: 'bank', default_currency: 'HKD', balance: '', notes: '', number: '', off_book: false });
  const [error, setError] = useState<string | null>(null);
  const nameInvalid = form.name.trim() === '';
  const balanceInvalid = form.balance.trim() !== '' && !Number.isFinite(Number(form.balance));

  const create = useMutation({
    mutationFn: (b: any) => api.post('/accounts/', b),
    onSuccess: () => {
      setError(null);
      qc.invalidateQueries({ queryKey: ['accounts'] });
      qc.invalidateQueries({ queryKey: ['balances'] });
      setForm({ name: '', type: 'bank', default_currency: 'HKD', balance: '', notes: '', number: '', off_book: false });
    },
    onError: (e) => setError(parseApiError(e)),
  });
  const del = useMutation({ mutationFn: (id: number) => api.del(`/accounts/${id}`), onSuccess: () => { qc.invalidateQueries({ queryKey: ['accounts'] }); qc.invalidateQueries({ queryKey: ['balances'] }); } });

  const reorder = useMutation({
    mutationFn: (accountIds: number[]) => api.post<Account[]>('/accounts/reorder', { account_ids: accountIds }),
    onSuccess: (data) => qc.setQueryData(['accounts'], data),
    onError: () => qc.invalidateQueries({ queryKey: ['accounts'] }),
  });

  const sensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 4 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }),
  );

  const ordered = useMemo(() => computeDisplayOrder(accounts ?? []), [accounts]);
  const hasManualOrder = (accounts ?? []).some((a: Account) => a.sort_order != null);

  const handleDragEnd = (event: DragEndEvent) => {
    const { active, over } = event;
    if (!over || active.id === over.id) return;
    const oldIndex = ordered.findIndex((a) => a.id === active.id);
    const newIndex = ordered.findIndex((a) => a.id === over.id);
    if (oldIndex === -1 || newIndex === -1) return;
    const next = arrayMove(ordered, oldIndex, newIndex);
    // Optimistic: renumber the full list 1..N before the server round-trip.
    qc.setQueryData(['accounts'], next.map((a, i) => ({ ...a, sort_order: i + 1 })));
    reorder.mutate(next.map((a) => a.id));
  };

  const resetToAlphabetical = () => {
    qc.setQueryData(['accounts'], (old: Account[] | undefined) =>
      old?.map((a) => ({ ...a, sort_order: null })),
    );
    reorder.mutate([]);
  };

  const types = ['bank', 'alipay', 'wechat', 'cash', 'credit_card', 'debit_card', 'savings_card', 'investment', 'other'];
  const currencies = ['HKD', 'CNY', 'JPY', 'TWD', 'USD', 'AUD'];

  const balanceRows: BalanceRow[] = Array.isArray(data) ? data : [];
  const balanceByAccount = new Map<string, { balance: number; currency?: string; offBook?: boolean }>();
  for (const row of balanceRows) {
    const balance = toNumber(row.balance);
    if (balance === null) continue;
    balanceByAccount.set(String(row.account_id), {
      balance, currency: row.balance_currency || undefined, offBook: !!row.off_book,
    });
  }

  // Totals per currency — balances are labeled with each account's own
  // default_currency, so summing across currencies would be meaningless.
  // Off-book accounts (not the user's funds) never enter the totals.
  const totalsByCurrency = new Map<string, number>();
  for (const { balance, currency, offBook } of balanceByAccount.values()) {
    if (offBook) continue;
    const key = currency || '—';
    totalsByCurrency.set(key, (totalsByCurrency.get(key) ?? 0) + balance);
  }

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <h2 className="text-2xl font-bold">{tr('acct.title')}</h2>
        {hasManualOrder && (
          <button
            className="px-3 py-2 border border-border rounded text-xs text-gray-300 hover:text-gray-100 hover:border-gray-500"
            title={tr('acct.resetOrderTitle')}
            onClick={resetToAlphabetical}
          >
            {tr('acct.resetOrder')}
          </button>
        )}
      </div>
      {totalsByCurrency.size > 0 && (
        <div className="flex flex-wrap gap-3">
          {[...totalsByCurrency.entries()].map(([currency, total]) => (
            <div key={currency} className="bg-surface-light border border-border rounded-lg p-4 w-fit min-w-[10rem]">
              <p className="text-sm text-gray-400">{tr('acct.total', { c: currency })}</p>
              <p className={`text-2xl font-bold ${total < 0 ? 'text-red-400' : 'text-gray-100'}`}>{formatAmount(total, currency)}</p>
            </div>
          ))}
        </div>
      )}

      <DndContext sensors={sensors} collisionDetection={closestCenter} onDragEnd={handleDragEnd}>
        {isMobile ? (
          /* Mobile: sortable card list */
          <div className="border border-border rounded-lg bg-surface-light overflow-hidden">
            <SortableContext items={ordered.map((a) => a.id)} strategy={verticalListSortingStrategy}>
              {ordered.map((a) => {
                const entry = balanceByAccount.get(String(a.id));
                return (
                  <SortableAccountItem
                    key={a.id}
                    account={a}
                    balance={entry ? entry.balance : null}
                    currency={entry?.currency}
                    onDelete={(id) => del.mutate(id)}
                    mobile
                  />
                );
              })}
            </SortableContext>
            {accounts && accounts.length === 0 && (
              <p className="px-4 py-3 text-gray-500">{tr('acct.none')}</p>
            )}
          </div>
        ) : (
          /* Desktop: sortable table — table-fixed + colgroup: column widths
           * are declared, not measured from content, so switching language
           * (labels 名称↔Name, 表外↔Off-book …) can't reflow the list.
           * Percent widths spread surplus space evenly instead of letting
           * one flex column absorb it all. */
          <div className="overflow-x-auto border border-border rounded-lg">
            <table className="w-full table-fixed min-w-[52rem] text-sm">
              <colgroup>
                <col className="w-10" />
                <col className="w-[26%]" />
                <col className="w-[13%]" />
                <col className="w-[10%]" />
                <col className="w-[15%]" />
                <col className="w-[21%]" />
                <col className="w-10" />
              </colgroup>
              <thead className="bg-surface-muted">
                <tr>
                  <th className="px-2 py-2" />
                  <th className="px-3 py-2 text-left text-gray-400">{tr('acct.colName')}</th>
                  <th className="px-3 py-2 text-left text-gray-400">{tr('acct.colType')}</th>
                  <th className="px-3 py-2 text-left text-gray-400">{tr('acct.colCurrency')}</th>
                  <th className="px-3 py-2 text-right text-gray-400">{tr('acct.colBalance')}</th>
                  <th className="px-3 py-2 text-left text-gray-400">{tr('acct.colNotes')}</th>
                  <th className="px-2 py-2" />
                </tr>
              </thead>
              <tbody>
                <SortableContext items={ordered.map((a) => a.id)} strategy={verticalListSortingStrategy}>
                  {ordered.map((a) => {
                    const entry = balanceByAccount.get(String(a.id));
                    return (
                      <SortableAccountItem
                        key={a.id}
                        account={a}
                        balance={entry ? entry.balance : null}
                        currency={entry?.currency}
                        onDelete={(id) => del.mutate(id)}
                        mobile={false}
                      />
                    );
                  })}
                </SortableContext>
                {accounts && accounts.length === 0 && (
                  <tr className="border-t border-border"><td colSpan={7} className="px-3 py-2 text-gray-500">{tr('acct.none')}</td></tr>
                )}
              </tbody>
            </table>
          </div>
        )}
      </DndContext>

      <details className="bg-surface-light border border-border rounded-lg p-4">
        <summary className="cursor-pointer font-medium">{tr('acct.addTitle')}</summary>
        <div className="mt-4 grid grid-cols-1 md:grid-cols-2 gap-3">
          <input className="bg-surface border border-border rounded px-3 py-2 md:py-1.5 text-sm" placeholder={tr('acct.namePh')} value={form.name} onChange={e => setForm(f => ({ ...f, name: e.target.value }))} />
          <select className="bg-surface border border-border rounded px-3 py-2 md:py-1.5 text-sm" value={form.type} onChange={e => setForm(f => ({ ...f, type: e.target.value }))}>{types.map(t => <option key={t} value={t}>{t}</option>)}</select>
          <select className="bg-surface border border-border rounded px-3 py-2 md:py-1.5 text-sm" value={form.default_currency} onChange={e => setForm(f => ({ ...f, default_currency: e.target.value }))}>
            {currencies.map(c => <option key={c} value={c}>{c}</option>)}
          </select>
          <input
            className={`bg-surface border rounded px-3 py-2 md:py-1.5 text-sm ${balanceInvalid ? 'border-red-500' : 'border-border'}`}
            type="number" step="0.01" placeholder={tr('acct.initialBalancePh')} value={form.balance}
            onChange={e => setForm(f => ({ ...f, balance: e.target.value }))}
          />
          <input className="bg-surface border border-border rounded px-3 py-2 md:py-1.5 text-sm" placeholder={tr('acct.notesPh')} value={form.notes} onChange={e => setForm(f => ({ ...f, notes: e.target.value }))} />
          <input className="bg-surface border border-border rounded px-3 py-2 md:py-1.5 text-sm" placeholder={tr('acct.numberPh')} value={form.number} onChange={e => setForm(f => ({ ...f, number: e.target.value }))} />
          <label className="flex items-center gap-2 text-sm text-gray-400 md:col-span-2">
            <input type="checkbox" checked={form.off_book} onChange={e => setForm(f => ({ ...f, off_book: e.target.checked }))} />
            {tr('acct.offBookHint')}
          </label>
        </div>
        <div className="mt-4 flex flex-wrap items-center gap-3">
          <button
            className={`px-4 py-2.5 md:py-2 rounded text-sm font-medium ${nameInvalid || balanceInvalid ? 'bg-blue-600/40 text-gray-300 cursor-not-allowed' : 'bg-blue-600 hover:bg-blue-500 active:bg-blue-700'}`}
            disabled={nameInvalid || balanceInvalid}
            onClick={() => {
              const { balance, ...rest } = form;
              create.mutate({ ...rest, balance: balance.trim() === '' ? 0 : Number(balance) });
            }}
          >
            {tr('common.create')}
          </button>
          {nameInvalid && <span className="text-xs text-gray-500">{tr('acct.nameRequired')}</span>}
          {balanceInvalid && <span className="text-xs text-gray-500">{tr('acct.balanceNumber')}</span>}
          {error && <span className="text-xs text-red-400">{error}</span>}
        </div>
      </details>
    </div>
  );
}
