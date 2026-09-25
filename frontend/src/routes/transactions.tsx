import { Fragment, useEffect, useMemo, useState } from 'react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { Trash2, SlidersHorizontal, Pencil } from 'lucide-react';
import { api, parseApiError } from '../lib/api';
import { useUserId } from '../lib/auth';
import { fmtAmount, fmtDate, fmtTime } from '../lib/utils';
import { MobileRow, TypeBadge } from './dashboard';

const WEEKDAYS = '日一二三四五六';

/** Rate display: up to 6 decimals, trailing zeros trimmed (7.8123 → not 7.81). */
const fmtRate = (v: unknown) => {
  const n = Number(v);
  return Number.isFinite(n) ? n.toLocaleString(undefined, { maximumFractionDigits: 6 }) : String(v ?? '—');
};

export function Transactions() {
  const qc = useQueryClient();
  const userId = useUserId();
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
  if (filters.type) q.type = filters.type;
  if (filters.account_id) q.account_id = filters.account_id;
  if (fromDate) q.from_date = fromDate;
  if (toDate) q.to_date = toDate;
  const params = new URLSearchParams(q).toString();
  const { data: txs } = useQuery<any[]>({ queryKey: ['txs', params], queryFn: () => api.get(`/transactions/?${params}`) });

  const [form, setForm] = useState({ type: 'expense', ledger_id: '', account_id: '', category_id: '', original_amount: '', currency: 'HKD', title: '', merchant: '', notes: '', txn_date: new Date().toISOString().slice(0, 10) });
  const { data: accounts } = useQuery<any[]>({ queryKey: ['accounts'], queryFn: () => api.get('/accounts/') });
  const { data: categories } = useQuery<any[]>({ queryKey: ['categories'], queryFn: () => api.get(`/categories/?user_id=${userId}`) });
  const { data: ledgers } = useQuery<any[]>({ queryKey: ['ledgers'], queryFn: () => api.get(`/ledgers/?user_id=${userId}`) });

  // Default the add-form ledger to the first ledger once loaded (was hardcoded '1')
  useEffect(() => {
    if (ledgers?.length && !form.ledger_id) {
      setForm(f => ({ ...f, ledger_id: String(ledgers[0].id) }));
    }
  }, [ledgers]);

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
  const updateTx = useMutation({
    mutationFn: ({ id, body }: { id: number; body: any }) => api.put(`/transactions/${id}`, body),
    onSuccess: () => { qc.invalidateQueries({ queryKey: ['txs'] }); setEditing(null); },
  });

  const accMap = Object.fromEntries((accounts || []).map((a: any) => [String(a.id), a.name]));
  const catMap = Object.fromEntries((categories || []).map((c: any) => [String(c.id), c.name]));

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
  const filterControls = (
    <>
      <Select label="Ledger" value={filters.ledger_id} onChange={(v) => setFilters(f => ({ ...f, ledger_id: v }))} options={[{ value: '', label: 'All' }, ...ledgerOpts]} />
      <Select label="Type" value={filters.type} onChange={(v) => setFilters(f => ({ ...f, type: v }))} options={[{ value: '', label: 'All' }, { value: 'expense', label: 'Expense' }, { value: 'income', label: 'Income' }, { value: 'transfer', label: 'Transfer' }]} />
      <Select label="Year" value={filters.year} onChange={(v) => setFilters(f => ({ ...f, year: v }))} options={yearOpts} />
      <Select label="Month" value={filters.month} onChange={(v) => setFilters(f => ({ ...f, month: v }))} options={[{ value: '', label: 'All' }, ...Array.from({ length: 12 }, (_, i) => ({ value: String(i + 1), label: `${i + 1} 月` }))]} />
    </>
  );

  // Date-group header — shared by desktop table and mobile card list
  const dateHeader = (date: string, open: boolean, rows: any[]) => {
    const { income, expense, cur } = daySummary(rows);
    const weekday = `周${WEEKDAYS[new Date(`${date}T00:00:00`).getDay()]}`;
    return (
      <>
        <span className="font-medium text-gray-200">{open ? '▾' : '▸'} {date} {weekday}</span>
        {date === todayKey && <span className="ml-2 px-1.5 py-0.5 rounded bg-blue-600/30 text-blue-300 text-xs">今天</span>}
        <span className="ml-3 text-xs text-gray-500">
          {rows.length} 笔
          {expense > 0 && <> · 支出 {fmtAmount(expense)}{cur && ` ${cur}`}</>}
          {income > 0 && <> · 收入 {fmtAmount(income)}{cur && ` ${cur}`}</>}
        </span>
      </>
    );
  };

  return (
    <div className="space-y-6">
      <h2 className="text-2xl font-bold">💳 Transactions</h2>

      {/* Filters — desktop: inline bar; mobile: collapsible */}
      <div className="hidden md:flex gap-4 flex-wrap">
        {filterControls}
      </div>
      <details className="md:hidden">
        <summary className="flex items-center gap-2 px-3 py-2.5 bg-surface-light border border-border rounded-lg text-sm text-gray-300 cursor-pointer select-none active:bg-surface-muted">
          <SlidersHorizontal className="w-4 h-4 text-gray-500" />
          筛选
          {(filters.ledger_id || filters.type) && <span className="w-1.5 h-1.5 rounded-full bg-blue-500" />}
        </summary>
        <div className="grid grid-cols-2 gap-3 px-3 py-3 bg-surface-light border border-t-0 border-border rounded-b-lg">
          {filterControls}
        </div>
      </details>

      {/* Desktop: transaction table grouped by date */}
      <div className="hidden md:block overflow-x-auto border border-border rounded-lg">
        <table className="w-full text-sm">
          <thead className="bg-surface-muted"><tr>{['Type', 'Amount', 'Currency', 'Base', 'Rate', 'Account', 'Category', 'Title', 'Time', ''].map((c, i) => <th key={i} className={`px-3 py-2 text-gray-400 ${c === 'Amount' || c === 'Base' || c === 'Rate' ? 'text-right' : 'text-left'}`}>{c}</th>)}</tr></thead>
          <tbody>
            {groups.map(([date, rows]) => {
              const open = isOpen(date);
              return (
                <Fragment key={date}>
                  <tr
                    className="bg-surface-muted/60 border-t border-border cursor-pointer select-none hover:bg-surface-muted"
                    onClick={() => toggle(date)}
                    title={open ? '点击折叠' : '点击展开'}
                  >
                    <td colSpan={10} className="px-3 py-2">{dateHeader(date, open, rows)}</td>
                  </tr>
                  {open && rows.map((t: any) => (
                    <tr key={t.id} className="border-t border-border hover:bg-surface-light/50 cursor-pointer" onClick={() => setEditing(t)} title="点击编辑">
                      <td className="px-3 py-2">{t.type}</td><td className="px-3 py-2 tabular-nums text-right">{fmtAmount(t.original_amount)}</td><td className="px-3 py-2">{t.currency}</td><td className="px-3 py-2 tabular-nums text-right">{fmtAmount(t.base_amount)}</td><td className="px-3 py-2 tabular-nums text-right text-gray-300">{fmtRate(t.exchange_rate ?? 1)}</td><td className="px-3 py-2">{accMap[t.account_id] || t.account_id}</td><td className="px-3 py-2 text-gray-300">{catMap[t.category_id] || '—'}</td><td className="px-3 py-2">{t.title || t.merchant || ''}</td><td className="px-3 py-2 text-gray-400 whitespace-nowrap">{fmtTime(t.txn_date ?? t.created_at)}</td><td className="px-3 py-2"><button className="text-red-400 hover:text-red-300 text-xs p-1" onClick={(e) => { e.stopPropagation(); deleteTx.mutate(t.id); }}>🗑</button></td>
                    </tr>
                  ))}
                </Fragment>
              );
            })}
            {txs && groups.length === 0 && (
              <tr className="border-t border-border"><td colSpan={10} className="px-3 py-2 text-gray-500">No transactions.</td></tr>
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
                    <span className="ml-2 truncate">{t.title || t.merchant || accMap[t.account_id] || '—'}</span>
                  </>}
                  right={
                    <div className="flex items-center gap-2">
                      <span className={`font-semibold tabular-nums ${t.type === 'expense' ? 'text-red-400' : t.type === 'income' ? 'text-green-400' : 'text-blue-400'}`}>
                        {fmtAmount(t.original_amount)} <span className="text-xs text-gray-500 font-normal">{t.currency}</span>
                      </span>
                      <button
                        className="p-1.5 -m-1 text-gray-500 active:text-red-400"
                        aria-label="删除"
                        onClick={(e) => { e.stopPropagation(); deleteTx.mutate(t.id); }}
                      >
                        <Trash2 className="w-4 h-4" />
                      </button>
                    </div>
                  }
                  sub={
                    <span className="text-gray-500">
                      {catMap[t.category_id] && <><span className="text-blue-300/90">{catMap[t.category_id]}</span>{' · '}</>}
                      {accMap[t.account_id] || t.account_id}
                      {' · '}@{fmtRate(t.exchange_rate ?? 1)}
                      {t.currency !== t.base_currency && t.base_amount != null && <> · 折合 {fmtAmount(t.base_amount)} {t.base_currency}</>}
                      {' · '}{fmtTime(t.txn_date ?? t.created_at)}
                    </span>
                  }
                />
              ))}
            </div>
          );
        })}
        {txs && groups.length === 0 && (
          <p className="text-gray-500 text-sm py-4 text-center">No transactions.</p>
        )}
      </div>

      {/* Edit dialog */}
      {editing && (
        <EditTxDialog
          tx={editing}
          saving={updateTx.isPending}
          error={updateTx.isError ? parseApiError(updateTx.error) : null}
          onSave={(body) => updateTx.mutate({ id: editing.id, body })}
          onClose={() => setEditing(null)}
        />
      )}

      {/* Add form */}
      <details className="bg-surface-light border border-border rounded-lg p-4">
        <summary className="cursor-pointer font-medium">➕ Add Transaction</summary>
        <div className="mt-4 grid grid-cols-1 md:grid-cols-2 gap-3">
          <Select label="Type" value={form.type} onChange={(v) => setForm(f => ({ ...f, type: v }))} options={[{ value: 'expense', label: 'Expense' }, { value: 'income', label: 'Income' }]} />
          <Select label="Ledger" value={form.ledger_id} onChange={(v) => setForm(f => ({ ...f, ledger_id: v }))} options={ledgerOpts} />
          <Input label="Amount" value={form.original_amount} onChange={(v) => setForm(f => ({ ...f, original_amount: v }))} type="number" />
          <Input label="Currency" value={form.currency} onChange={(v) => setForm(f => ({ ...f, currency: v }))} />
          <Select label="Account" value={form.account_id} onChange={(v) => setForm(f => ({ ...f, account_id: v }))} options={[{ value: '', label: '--' }, ...(accounts || []).map((a: any) => ({ value: String(a.id), label: a.name }))]} />
          <Select label="Category" value={form.category_id} onChange={(v) => setForm(f => ({ ...f, category_id: v }))} options={[{ value: '', label: '--' }, ...(categories || []).map((c: any) => ({ value: String(c.id), label: c.name }))]} />
          <Input label="Title" value={form.title} onChange={(v) => setForm(f => ({ ...f, title: v }))} />
          <Input label="Merchant" value={form.merchant} onChange={(v) => setForm(f => ({ ...f, merchant: v }))} />
          <Input label="Date" value={form.txn_date} onChange={(v) => setForm(f => ({ ...f, txn_date: v }))} type="date" />
          <Input label="Notes" value={form.notes} onChange={(v) => setForm(f => ({ ...f, notes: v }))} />
        </div>
        <button className="mt-4 w-full md:w-auto px-4 py-2.5 md:py-2 bg-blue-600 hover:bg-blue-500 active:bg-blue-700 rounded text-sm font-medium disabled:opacity-50" disabled={!form.ledger_id || !form.account_id} onClick={() => createTx.mutate({ ...form, txn_date: form.txn_date || undefined })}>Record</button>
      </details>
    </div>
  );
}

function Input({ label, value, onChange, type = 'text' }: { label: string; value: string; onChange: (v: string) => void; type?: string }) {
  return <label className="flex flex-col gap-1 text-sm"><span className="text-gray-400">{label}</span><input className="bg-surface border border-border rounded px-3 py-2 md:py-1.5 text-sm focus:outline-none focus:border-blue-500" type={type} value={value} onChange={(e) => onChange(e.target.value)} /></label>;
}

function Select({ label, value, onChange, options }: { label: string; value: string; onChange: (v: string) => void; options: { value: string; label: string }[] }) {
  return <label className="flex flex-col gap-1 text-sm"><span className="text-gray-400">{label}</span><select className="bg-surface border border-border rounded px-3 py-2 md:py-1.5 text-sm focus:outline-none focus:border-blue-500" value={value} onChange={(e) => onChange(e.target.value)}>{options.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}</select></label>;
}

/** Backend ISO (naive UTC) → value for <input type="datetime-local"> in local time. */
function toDatetimeLocal(iso?: string | null): string {
  return iso ? `${fmtDate(iso)}T${fmtTime(iso).slice(0, 5)}` : '';
}

/** datetime-local value (local) → naive-UTC ISO string the backend expects. */
function fromDatetimeLocal(v: string): string | undefined {
  const d = new Date(v); // parsed as browser-local
  return Number.isNaN(d.getTime()) ? undefined : d.toISOString().slice(0, 19);
}

/** Modal to edit a transaction's title / amount / date (partial PUT). */
function EditTxDialog({ tx, saving, error, onSave, onClose }: {
  tx: any;
  saving: boolean;
  error: string | null;
  onSave: (body: { title: string; original_amount: string; txn_date?: string }) => void;
  onClose: () => void;
}) {
  const [title, setTitle] = useState(tx.title || '');
  const [amount, setAmount] = useState(tx.original_amount != null ? String(tx.original_amount) : '');
  const [dt, setDt] = useState(toDatetimeLocal(tx.txn_date ?? tx.created_at));

  const amountOk = amount.trim() !== '' && Number.isFinite(Number(amount)) && Number(amount) >= 0;
  const valid = amountOk && dt !== '';

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4" onClick={() => !saving && onClose()}>
      <div className="bg-surface border border-border rounded-lg p-5 w-full max-w-sm shadow-xl" onClick={(e) => e.stopPropagation()}>
        <div className="flex items-center gap-2 mb-4">
          <Pencil size={18} className="text-blue-400" />
          <h3 className="font-bold">编辑交易</h3>
          <TypeBadge type={tx.type} />
        </div>
        <div className="space-y-3">
          <Input label="标题" value={title} onChange={setTitle} />
          <Input label={`金额 (${tx.currency})`} value={amount} onChange={setAmount} type="number" />
          <Input label="时间" value={dt} onChange={setDt} type="datetime-local" />
        </div>
        {error && <p className="mt-3 text-sm text-red-400">{error}</p>}
        <div className="flex justify-end gap-2 mt-5">
          <button className="px-4 py-1.5 rounded text-sm border border-border hover:bg-surface-muted disabled:opacity-50" onClick={onClose} disabled={saving}>取消</button>
          <button
            className="px-4 py-1.5 rounded text-sm text-white bg-blue-600 hover:bg-blue-500 disabled:opacity-50"
            disabled={!valid || saving}
            onClick={() => onSave({ title, original_amount: amount, txn_date: fromDatetimeLocal(dt) })}
          >
            {saving ? '保存中…' : '保存'}
          </button>
        </div>
      </div>
    </div>
  );
}
