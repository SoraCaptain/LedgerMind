import { Fragment, useEffect, useMemo, useState } from 'react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { api } from '../lib/api';
import { fmtAmount, fmtDate, fmtTime } from '../lib/utils';

const WEEKDAYS = '日一二三四五六';

export function Transactions() {
  const qc = useQueryClient();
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
  const { data: categories } = useQuery<any[]>({ queryKey: ['categories'], queryFn: () => api.get('/categories/?user_id=1') });
  const { data: ledgers } = useQuery<any[]>({ queryKey: ['ledgers'], queryFn: () => api.get('/ledgers/?user_id=1') });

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

  return (
    <div className="space-y-6">
      <h2 className="text-2xl font-bold">💳 Transactions</h2>

      {/* Filters */}
      <div className="flex gap-4 flex-wrap">
        <Select label="Ledger" value={filters.ledger_id} onChange={(v) => setFilters(f => ({ ...f, ledger_id: v }))} options={[{ value: '', label: 'All' }, ...ledgerOpts]} />
        <Select label="Type" value={filters.type} onChange={(v) => setFilters(f => ({ ...f, type: v }))} options={[{ value: '', label: 'All' }, { value: 'expense', label: 'Expense' }, { value: 'income', label: 'Income' }, { value: 'transfer', label: 'Transfer' }]} />
        <Select label="Year" value={filters.year} onChange={(v) => setFilters(f => ({ ...f, year: v }))} options={yearOpts} />
        <Select label="Month" value={filters.month} onChange={(v) => setFilters(f => ({ ...f, month: v }))} options={[{ value: '', label: 'All' }, ...Array.from({ length: 12 }, (_, i) => ({ value: String(i + 1), label: `${i + 1} 月` }))]} />
      </div>

      {/* Transaction list — grouped by date, click a date row to expand/collapse */}
      <div className="overflow-x-auto border border-border rounded-lg">
        <table className="w-full text-sm">
          <thead className="bg-surface-muted"><tr>{['Type', 'Amount', 'Currency', 'Base', 'Account', 'Title', 'Time', ''].map((c, i) => <th key={i} className={`px-3 py-2 text-gray-400 ${c === 'Amount' || c === 'Base' ? 'text-right' : 'text-left'}`}>{c}</th>)}</tr></thead>
          <tbody>
            {groups.map(([date, rows]) => {
              const open = isOpen(date);
              const { income, expense, cur } = daySummary(rows);
              const weekday = `周${WEEKDAYS[new Date(`${date}T00:00:00`).getDay()]}`;
              return (
                <Fragment key={date}>
                  <tr
                    className="bg-surface-muted/60 border-t border-border cursor-pointer select-none hover:bg-surface-muted"
                    onClick={() => toggle(date)}
                    title={open ? '点击折叠' : '点击展开'}
                  >
                    <td colSpan={8} className="px-3 py-2">
                      <span className="font-medium text-gray-200">{open ? '▾' : '▸'} {date} {weekday}</span>
                      {date === todayKey && <span className="ml-2 px-1.5 py-0.5 rounded bg-blue-600/30 text-blue-300 text-xs">今天</span>}
                      <span className="ml-3 text-xs text-gray-500">
                        {rows.length} 笔
                        {expense > 0 && <> · 支出 {fmtAmount(expense)}{cur && ` ${cur}`}</>}
                        {income > 0 && <> · 收入 {fmtAmount(income)}{cur && ` ${cur}`}</>}
                      </span>
                    </td>
                  </tr>
                  {open && rows.map((t: any) => (
                    <tr key={t.id} className="border-t border-border hover:bg-surface-light/50">
                      <td className="px-3 py-2">{t.type}</td><td className="px-3 py-2 tabular-nums text-right">{fmtAmount(t.original_amount)}</td><td className="px-3 py-2">{t.currency}</td><td className="px-3 py-2 tabular-nums text-right">{fmtAmount(t.base_amount)}</td><td className="px-3 py-2">{accMap[t.account_id] || t.account_id}</td><td className="px-3 py-2">{t.title || t.merchant || ''}</td><td className="px-3 py-2 text-gray-400 whitespace-nowrap">{fmtTime(t.txn_date ?? t.created_at)}</td><td className="px-3 py-2"><button className="text-red-400 hover:text-red-300 text-xs" onClick={() => deleteTx.mutate(t.id)}>🗑</button></td>
                    </tr>
                  ))}
                </Fragment>
              );
            })}
            {txs && groups.length === 0 && (
              <tr className="border-t border-border"><td colSpan={8} className="px-3 py-2 text-gray-500">No transactions.</td></tr>
            )}
          </tbody>
        </table>
      </div>

      {/* Add form */}
      <details className="bg-surface-light border border-border rounded-lg p-4">
        <summary className="cursor-pointer font-medium">➕ Add Transaction</summary>
        <div className="mt-4 grid grid-cols-2 gap-3">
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
        <button className="mt-4 px-4 py-2 bg-blue-600 hover:bg-blue-500 rounded text-sm font-medium disabled:opacity-50" disabled={!form.ledger_id || !form.account_id} onClick={() => createTx.mutate({ ...form, txn_date: form.txn_date || undefined })}>Record</button>
      </details>
    </div>
  );
}

function Input({ label, value, onChange, type = 'text' }: { label: string; value: string; onChange: (v: string) => void; type?: string }) {
  return <label className="flex flex-col gap-1 text-sm"><span className="text-gray-400">{label}</span><input className="bg-surface border border-border rounded px-3 py-1.5 text-sm focus:outline-none focus:border-blue-500" type={type} value={value} onChange={(e) => onChange(e.target.value)} /></label>;
}

function Select({ label, value, onChange, options }: { label: string; value: string; onChange: (v: string) => void; options: { value: string; label: string }[] }) {
  return <label className="flex flex-col gap-1 text-sm"><span className="text-gray-400">{label}</span><select className="bg-surface border border-border rounded px-3 py-1.5 text-sm focus:outline-none focus:border-blue-500" value={value} onChange={(e) => onChange(e.target.value)}>{options.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}</select></label>;
}
