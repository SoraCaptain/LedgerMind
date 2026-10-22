import { Fragment, useEffect, useMemo, useState } from 'react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { Trash2, SlidersHorizontal } from 'lucide-react';
import { api, parseApiError } from '../lib/api';
import { fmtAmount, fmtDate, fmtTime } from '../lib/utils';
import { MobileRow, TypeBadge } from './dashboard';
import { Input, Select, EditTxDialog, RateFields, useRateInput } from '../components/ui/TxDialogs';
import { useT } from '../lib/i18n';

/** Rate display: up to 6 decimals, trailing zeros trimmed (7.8123 → not 7.81). */
const fmtRate = (v: unknown) => {
  const n = Number(v);
  return Number.isFinite(n) ? n.toLocaleString(undefined, { maximumFractionDigits: 6 }) : String(v ?? '—');
};

export function Transactions() {
  const qc = useQueryClient();
  const tr = useT();
  const now = new Date();
  const [filters, setFilters] = useState({
    ledger_id: '',
    type: '',
    account_id: '',
    year: String(now.getFullYear()),
    month: String(now.getMonth() + 1), // '' = whole year
  });

  // Year/month → inclusive from_date/to_date range for the API
  const y = Number(filters.year);
  const m = Number(filters.month);
  const fromDate = filters.year ? `${filters.year}-${String(m || 1).padStart(2, '0')}-01` : '';
  const toDate = filters.year
    ? `${filters.year}-${String(m || 12).padStart(2, '0')}-${new Date(y, m || 12, 0).getDate()}`
    : '';

  const q: Record<string, string> = { limit: '500' };
  if (filters.ledger_id) q.ledger_id = filters.ledger_id;
  if (filters.type) q.tx_type = filters.type; // API param is tx_type — a bare `type` is silently dropped
  if (filters.account_id) q.account_id = filters.account_id;
  if (fromDate) q.from_date = fromDate;
  if (toDate) q.to_date = toDate;
  const params = new URLSearchParams(q).toString();
  const { data: txs } = useQuery<any[]>({ queryKey: ['txs', params], queryFn: () => api.get(`/transactions/?${params}`) });

  const [form, setForm] = useState({ type: 'expense', ledger_id: '', account_id: '', category_id: '', original_amount: '', currency: 'HKD', title: '', merchant: '', notes: '', txn_date: new Date().toISOString().slice(0, 10) });
  const { data: accounts } = useQuery<any[]>({ queryKey: ['accounts'], queryFn: () => api.get('/accounts/') });
  const { data: categories } = useQuery<any[]>({ queryKey: ['categories'], queryFn: () => api.get('/categories/') });
  const { data: ledgers } = useQuery<any[]>({ queryKey: ['ledgers'], queryFn: () => api.get('/ledgers/') });

  // Default the add-form ledger to the first ledger once loaded (was hardcoded '1')
  useEffect(() => {
    if (ledgers?.length && !form.ledger_id) {
      setForm(f => ({ ...f, ledger_id: String(ledgers[0].id), currency: ledgers[0].currency?.toUpperCase() ?? f.currency }));
    }
  }, [ledgers]);

  // Selectable currencies from the maintained list; keep the current pick as
  // an option even when missing from the list
  const [currencyCodes, setCurrencyCodes] = useState<string[]>([]);
  useEffect(() => {
    api.get<{ code: string }[]>('/currencies/').then(l => setCurrencyCodes(l.map(c => c.code.toUpperCase()))).catch(() => {});
  }, []);
  const currencyOpts = Array.from(new Set([form.currency, ...currencyCodes])).map(c => ({ value: c, label: c }));
  const ledgerCurrencyById = Object.fromEntries((ledgers || []).map((l: any) => [String(l.id), String(l.currency || '').toUpperCase()]));

  // cross-currency add: the same three rate modes as the edit dialog (auto /
  // manual / dual amounts), against the picked ledger's currency
  const addLedgerCur = ledgerCurrencyById[form.ledger_id] ?? '';
  const addNeedsRate = !!addLedgerCur && form.currency !== addLedgerCur;
  const addRate = useRateInput({ active: addNeedsRate, from: form.currency, to: addLedgerCur, date: form.txn_date, amount: form.original_amount });
  const onAddAmount = (v: string) => { setForm(f => ({ ...f, original_amount: v })); addRate.onForeignAmt(v); };

  const createTx = useMutation({
    mutationFn: (body: any) => api.post('/transactions/', body),
    onSuccess: () => { qc.invalidateQueries({ queryKey: ['txs'] }); setForm(f => ({ ...f, original_amount: '', title: '', merchant: '', notes: '', txn_date: new Date().toISOString().slice(0, 10) })); },
  });

  const deleteTx = useMutation({
    mutationFn: (id: number) => api.del(`/transactions/${id}`),
    onSuccess: () => { qc.invalidateQueries({ queryKey: ['txs'] }) },
  });

  // Click-a-row edit dialog (title / amount / date)
  const [editing, setEditing] = useState<any | null>(null);

  // a linked row's ↩ chip (refund → original expense, proxy_in → the advance)
  // opens the linked original for editing — the link target is server-enforced
  // immutable on the linking row itself
  const openLinkedOriginal = (e: React.MouseEvent, id: number) => {
    e.stopPropagation();
    api.get(`/transactions/${id}`).then((tx: any) => setEditing(tx)).catch(() => {});
  };
  const updateTx = useMutation({
    mutationFn: ({ id, body }: { id: number; body: any }) => api.put(`/transactions/${id}`, body),
    onSuccess: () => { qc.invalidateQueries({ queryKey: ['txs'] }); setEditing(null); },
  });

  const accMap = Object.fromEntries((accounts || []).map((a: any) => [String(a.id), a.name]));
  const catMap = Object.fromEntries((categories || []).map((c: any) => [String(c.id), c.name]));
  const ledgerMap = Object.fromEntries((ledgers || []).map((l: any) => [String(l.id), l.name]));

  const ledgerOpts = (ledgers || []).map((l: any) => ({ value: String(l.id), label: `${l.name} (${l.currency})` }));
  const yearOpts = Array.from({ length: new Date().getFullYear() - 2022 }, (_, i) => String(new Date().getFullYear() - i))
    .map(yv => ({ value: yv, label: yv }));

  // ── Group transactions by local date (desc) ──
  const groups = useMemo(() => {
    const map = new Map<string, any[]>();
    for (const t of txs ?? []) {
      const key = fmtDate(t.txn_date ?? t.created_at);
      const arr = map.get(key);
      if (arr) arr.push(t);
      else map.set(key, [t]);
    }
    return [...map.entries()].sort((a, b) => b[0].localeCompare(a[0]));
  }, [txs]);

  // Today's group is open by default; when today isn't in view (browsing another
  // month), fall back to the most recent date so the list isn't fully collapsed.
  const todayKey = fmtDate(new Date().toISOString());
  const defaultOpen = groups.some(([k]) => k === todayKey) ? todayKey : groups[0]?.[0];
  const [openOverrides, setOpenOverrides] = useState<Record<string, boolean>>({});
  const isOpen = (key: string) => openOverrides[key] ?? key === defaultOpen;
  const toggle = (key: string) => setOpenOverrides(o => ({ ...o, [key]: !(o[key] ?? key === defaultOpen) }));

  const daySummary = (rows: any[]) => {
    let income = 0;
    let expense = 0;
    let cur = '';
    for (const t of rows) {
      cur = cur || t.base_currency;
      const v = Number(t.base_amount) || 0;
      if (t.type === 'income') income += v;
      else if (t.type === 'expense') expense += v;
    }
    return { income, expense, cur };
  };

  // Shared filter controls (rendered both in desktop bar and mobile collapsible)
  const typeOpts: { value: string; label: string }[] = [
    { value: '', label: tr('common.all') },
    { value: 'expense', label: tr('type.expense') },
    { value: 'income', label: tr('type.income') },
    { value: 'transfer', label: tr('type.transfer') },
    { value: 'refund', label: tr('type.refund') },
    { value: 'proxy_out', label: tr('type.proxy_out') },
    { value: 'proxy_in', label: tr('type.proxy_in') },
    { value: 'adjustment', label: tr('type.adjustment') },
  ];
  const filterControls = (
    <>
      <Select label={tr('tx.filterLedger')} value={filters.ledger_id} onChange={(v) => setFilters(f => ({ ...f, ledger_id: v }))} options={[{ value: '', label: tr('common.all') }, ...ledgerOpts]} />
      <Select label={tr('tx.filterType')} value={filters.type} onChange={(v) => setFilters(f => ({ ...f, type: v }))} options={typeOpts} />
      <Select label={tr('tx.filterYear')} value={filters.year} onChange={(v) => setFilters(f => ({ ...f, year: v }))} options={yearOpts} />
      <Select label={tr('tx.filterMonth')} value={filters.month} onChange={(v) => setFilters(f => ({ ...f, month: v }))} options={[{ value: '', label: tr('common.all') }, ...Array.from({ length: 12 }, (_, i) => ({ value: String(i + 1), label: tr('tx.monthOpt', { n: i + 1 }) }))]} />
    </>
  );

  // Date-group header — shared by desktop table and mobile card list
  const dateHeader = (date: string, open: boolean, rows: any[]) => {
    const { income, expense, cur } = daySummary(rows);
    const weekday = tr('chat.weekdayLabel', { d: tr('chat.weekdays').split(',')[new Date(`${date}T00:00:00`).getDay()] });
    return (
      <>
        <span className="font-medium text-gray-200">{open ? '▾' : '▸'} {date} {weekday}</span>
        {date === todayKey && <span className="ml-2 px-1.5 py-0.5 rounded bg-blue-600/30 text-blue-300 text-xs">{tr('common.today')}</span>}
        <span className="ml-3 text-xs text-gray-500">
          {tr('tx.dayCount', { n: rows.length })}
          {expense > 0 && <> · {tr('tx.dayExpense', { amount: fmtAmount(expense) })}{cur && ` ${cur}`}</>}
          {income > 0 && <> · {tr('tx.dayIncome', { amount: fmtAmount(income) })}{cur && ` ${cur}`}</>}
        </span>
      </>
    );
  };

  return (
    <div className="space-y-6">
      <h2 className="text-2xl font-bold">{tr('tx.title')}</h2>

      {/* Filters — desktop: inline bar; mobile: collapsible */}
      <div className="hidden md:flex gap-4 flex-wrap">
        {filterControls}
      </div>
      <details className="md:hidden">
        <summary className="flex items-center gap-2 px-3 py-2.5 bg-surface-light border border-border rounded-lg text-sm text-gray-300 cursor-pointer select-none active:bg-surface-muted">
          <SlidersHorizontal className="w-4 h-4 text-gray-500" />
          {tr('tx.filters')}
          {(filters.ledger_id || filters.type) && <span className="w-1.5 h-1.5 rounded-full bg-blue-500" />}
        </summary>
        <div className="grid grid-cols-2 gap-3 px-3 py-3 bg-surface-light border border-t-0 border-border rounded-b-lg">
          {filterControls}
        </div>
      </details>

      {/* Desktop: transaction table grouped by date — table-fixed + colgroup
         * keeps columns put when the UI language changes label widths. */}
      <div className="hidden md:block overflow-x-auto border border-border rounded-lg">
        <table className="w-full table-fixed min-w-[70rem] text-sm">
          <colgroup>
            <col className="w-24" />
            <col className="w-28" />
            <col className="w-16" />
            <col className="w-28" />
            <col className="w-24" />
            <col className="w-32" />
            <col className="w-36" />
            <col className="w-28" />
            <col />
            <col className="w-24" />
            <col className="w-10" />
          </colgroup>
          <thead className="bg-surface-muted"><tr>
            <th className="px-3 py-2 text-left text-gray-400">{tr('tx.labelType')}</th>
            <th className="px-3 py-2 text-right text-gray-400">{tr('tx.labelAmount')}</th>
            <th className="px-3 py-2 text-left text-gray-400">{tr('tx.labelCurrency')}</th>
            <th className="px-3 py-2 text-right text-gray-400">{tr('dash.colBase')}</th>
            <th className="px-3 py-2 text-right text-gray-400">{tr('tx.colRate')}</th>
            <th className="px-3 py-2 text-left text-gray-400">{tr('tx.labelLedger')}</th>
            <th className="px-3 py-2 text-left text-gray-400">{tr('tx.labelAccount')}</th>
            <th className="px-3 py-2 text-left text-gray-400">{tr('tx.labelCategory')}</th>
            <th className="px-3 py-2 text-left text-gray-400">{tr('tx.labelTitle')}</th>
            <th className="px-3 py-2 text-left text-gray-400">{tr('tx.labelTime')}</th>
            <th className="px-3 py-2" />
          </tr></thead>
          <tbody>
            {groups.map(([date, rows]) => {
              const open = isOpen(date);
              return (
                <Fragment key={date}>
                  <tr
                    className="bg-surface-muted/60 border-t border-border cursor-pointer select-none hover:bg-surface-muted"
                    onClick={() => toggle(date)}
                    title={open ? tr('tx.clickCollapse') : tr('tx.clickExpand')}
                  >
                    <td colSpan={11} className="px-3 py-2">{dateHeader(date, open, rows)}</td>
                  </tr>
                  {open && rows.map((t: any) => (
                    <tr key={t.id} className="border-t border-border hover:bg-surface-light/50 cursor-pointer" onClick={() => setEditing(t)} title={tr('tx.clickEdit')}>
                      <td className="px-3 py-2"><TypeBadge type={t.type} />{t.type === 'proxy_out' && t.proxy_closed && <span className="ml-1 px-1.5 py-0.5 rounded bg-amber-500/15 text-amber-400 text-xs font-medium">{tr('tx.proxyClosed')}</span>}</td><td className="px-3 py-2 tabular-nums text-right whitespace-nowrap">{fmtAmount(t.original_amount)}</td><td className="px-3 py-2">{t.currency}</td><td className="px-3 py-2 tabular-nums text-right whitespace-nowrap">{fmtAmount(t.base_amount)}</td><td className="px-3 py-2 tabular-nums text-right text-gray-300 whitespace-nowrap">{fmtRate(t.exchange_rate ?? 1)}</td><td className="px-3 py-2 text-gray-300 truncate">{t.ledger_id == null ? '—' : ledgerMap[t.ledger_id] ?? `#${t.ledger_id}`}</td><td className="px-3 py-2 truncate">{accMap[t.account_id] || t.account_id}{t.type === 'transfer' && t.to_account_id != null && <> → {accMap[t.to_account_id] ?? `#${t.to_account_id}`}</>}</td><td className="px-3 py-2 text-gray-300 truncate">{catMap[t.category_id] || '—'}</td><td className="px-3 py-2 truncate">{t.refunded_txn_id != null && <button className="text-indigo-300 hover:text-indigo-200 text-xs mr-1" onClick={(e) => openLinkedOriginal(e, t.refunded_txn_id)} title={tr('tx.openOriginal')}>↩ #{t.refunded_txn_id}</button>}{t.proxy_txn_id != null && <button className="text-cyan-300 hover:text-cyan-200 text-xs mr-1" onClick={(e) => openLinkedOriginal(e, t.proxy_txn_id)} title={tr('tx.openProxyAdvance')}>↩ #{t.proxy_txn_id}</button>}{t.title || t.merchant || ''}</td><td className="px-3 py-2 text-gray-400 whitespace-nowrap">{fmtTime(t.txn_date ?? t.created_at)}</td><td className="px-3 py-2"><button className="text-red-400 hover:text-red-300 text-xs p-1" onClick={(e) => { e.stopPropagation(); deleteTx.mutate(t.id); }}>🗑</button></td>
                    </tr>
                  ))}
                </Fragment>
              );
            })}
            {txs && groups.length === 0 && (
              <tr className="border-t border-border"><td colSpan={11} className="px-3 py-2 text-gray-500">{tr('tx.none')}</td></tr>
            )}
          </tbody>
        </table>
      </div>

      {/* Mobile: date-grouped card list */}
      <div className="md:hidden space-y-3">
        {groups.map(([date, rows]) => {
          const open = isOpen(date);
          return (
            <div key={date} className="border border-border rounded-lg overflow-hidden bg-surface-light">
              <button
                className="w-full text-left px-4 py-3 bg-surface-muted/60 active:bg-surface-muted select-none"
                onClick={() => toggle(date)}
              >
                {dateHeader(date, open, rows)}
              </button>
              {open && rows.map((t: any) => (
                <MobileRow
                  key={t.id}
                  onClick={() => setEditing(t)}
                  left={<>
                    <TypeBadge type={t.type} />
                    {t.type === 'proxy_out' && t.proxy_closed && <span className="ml-1 px-1.5 py-0.5 rounded bg-amber-500/15 text-amber-400 text-xs font-medium">{tr('tx.proxyClosed')}</span>}
                    {t.refunded_txn_id != null && <button className="ml-1.5 text-indigo-300 active:text-indigo-200 text-xs" onClick={(e) => openLinkedOriginal(e, t.refunded_txn_id)}>↩ #{t.refunded_txn_id}</button>}
                    {t.proxy_txn_id != null && <button className="ml-1.5 text-cyan-300 active:text-cyan-200 text-xs" onClick={(e) => openLinkedOriginal(e, t.proxy_txn_id)}>↩ #{t.proxy_txn_id}</button>}
                    <span className="ml-2 truncate">{t.title || t.merchant || accMap[t.account_id] || '—'}</span>
                  </>}
                  right={
                    <div className="flex items-center gap-2">
                      <span className={`font-semibold tabular-nums ${t.type === 'expense' ? 'text-red-400' : t.type === 'income' ? 'text-green-400' : t.type === 'adjustment' ? 'text-amber-400' : t.type === 'refund' ? 'text-indigo-300' : t.type === 'proxy_out' ? 'text-teal-300' : t.type === 'proxy_in' ? 'text-cyan-300' : 'text-blue-400'}`}>
                        {fmtAmount(t.original_amount)} <span className="text-xs text-gray-500 font-normal">{t.currency}</span>
                      </span>
                      <button
                        className="p-1.5 -m-1 text-gray-500 active:text-red-400"
                        aria-label={tr('acct.deleteAria')}
                        onClick={(e) => { e.stopPropagation(); deleteTx.mutate(t.id); }}
                      >
                        <Trash2 className="w-4 h-4" />
                      </button>
                    </div>
                  }
                  sub={
                    <span className="text-gray-500">
                      {ledgerMap[t.ledger_id] && <>{ledgerMap[t.ledger_id]}{' · '}</>}
                      {catMap[t.category_id] && <><span className="text-blue-300/90">{catMap[t.category_id]}</span>{' · '}</>}
                      {accMap[t.account_id] || t.account_id}
                      {t.type === 'transfer' && t.to_account_id != null && <> → {accMap[t.to_account_id] ?? `#${t.to_account_id}`}</>}
                      {' · '}@{fmtRate(t.exchange_rate ?? 1)}
                      {t.currency !== t.base_currency && t.base_amount != null && <> · {tr('tx.converted', { amount: fmtAmount(t.base_amount), currency: t.base_currency })}</>}
                      {' · '}{fmtTime(t.txn_date ?? t.created_at)}
                    </span>
                  }
                />
              ))}
            </div>
          );
        })}
        {txs && groups.length === 0 && (
          <p className="text-gray-500 text-sm py-4 text-center">{tr('tx.none')}</p>
        )}
      </div>

      {/* Edit dialog */}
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
      {/* Add form */}
      <details className="bg-surface-light border border-border rounded-lg p-4">
        <summary className="cursor-pointer font-medium">{tr('tx.addTitle')}</summary>
        <div className="mt-4 grid grid-cols-1 md:grid-cols-2 gap-3">
          <Select label={tr('tx.labelType')} value={form.type} onChange={(v) => setForm(f => ({ ...f, type: v, category_id: '' }))} options={[{ value: 'expense', label: tr('type.expense') }, { value: 'income', label: tr('type.income') }]} />
          <Select label={tr('tx.labelLedger')} value={form.ledger_id} onChange={(v) => { setForm(f => ({ ...f, ledger_id: v, currency: ledgerCurrencyById[v] ?? f.currency })); addRate.goAuto(); }} options={ledgerOpts} />
          <Input label={tr('tx.labelAmount')} value={form.original_amount} onChange={onAddAmount} type="number" />
          <Select label={tr('tx.labelCurrency')} value={form.currency} onChange={(v) => { setForm(f => ({ ...f, currency: v })); addRate.goAuto(); }} options={currencyOpts} />
          {addNeedsRate && (
            <div className="md:col-span-2 space-y-3">
              <RateFields
                input={addRate}
                amount={form.original_amount}
                onAmountChange={onAddAmount}
                label={tr('tx.rateLabel', { from: form.currency, to: addLedgerCur })}
                caption={tr('tx.dualCaption')}
                foreignAria={tr('tx.foreignAria', { c: form.currency })}
                pairedAria={tr('tx.pairedAria', { c: addLedgerCur })}
                from={form.currency}
                to={addLedgerCur}
              />
            </div>
          )}
          <Select label={tr('tx.labelAccount')} value={form.account_id} onChange={(v) => setForm(f => ({ ...f, account_id: v }))} options={[{ value: '', label: '--' }, ...(accounts || []).map((a: any) => ({ value: String(a.id), label: a.name }))]} />
          <Select label={tr('tx.labelCategory')} value={form.category_id} onChange={(v) => setForm(f => ({ ...f, category_id: v }))} options={[{ value: '', label: '--' }, ...(categories || []).filter((c: any) => c.type === form.type).map((c: any) => ({ value: String(c.id), label: c.name }))]} />
          <Input label={tr('tx.labelTitle')} value={form.title} onChange={(v) => setForm(f => ({ ...f, title: v }))} />
          <Input label={tr('tx.labelMerchant')} value={form.merchant} onChange={(v) => setForm(f => ({ ...f, merchant: v }))} />
          <Input label={tr('tx.labelDate')} value={form.txn_date} onChange={(v) => setForm(f => ({ ...f, txn_date: v }))} type="date" />
          <Input label={tr('tx.labelNotes')} value={form.notes} onChange={(v) => setForm(f => ({ ...f, notes: v }))} />
        </div>
        <button className="mt-4 w-full md:w-auto px-4 py-2.5 md:py-2 bg-blue-600 hover:bg-blue-500 active:bg-blue-700 rounded text-sm font-medium disabled:opacity-50" disabled={!form.ledger_id || !form.account_id} onClick={() => createTx.mutate({ ...form, category_id: form.category_id || undefined, txn_date: form.txn_date || undefined, exchange_rate: addNeedsRate && addRate.rateN != null ? addRate.rateN : undefined })}>{tr('tx.record')}</button>
      </details>
    </div>
  );
}
