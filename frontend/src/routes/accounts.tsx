import { useState } from 'react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { api } from '../lib/api';

type BalanceRow = {
  account_id: number | string;
  account_name?: string;
  account_type?: string;
  default_currency?: string;
  balance: number | string;
  balance_currency?: string;
};

function toNumber(value: unknown): number | null {
  if (value === null || value === undefined || value === '') return null;
  const n = typeof value === 'number' ? value : Number(value);
  return Number.isFinite(n) ? n : null;
}

function formatAmount(value: number, currency?: string | null): string {
  return currency ? `${value.toLocaleString()} ${currency}` : value.toLocaleString();
}

export function Accounts() {
  const qc = useQueryClient();
  const { data: accounts } = useQuery<any[]>({ queryKey: ['accounts'], queryFn: () => api.get('/accounts/') });
  const { data } = useQuery<BalanceRow[]>({ queryKey: ['balances'], queryFn: () => api.get<BalanceRow[]>('/reports/balance') });
  const [form, setForm] = useState({ name: '', type: 'bank', default_currency: 'HKD', notes: '' });

  const create = useMutation({ mutationFn: (b: any) => api.post('/accounts/', b), onSuccess: () => { qc.invalidateQueries({ queryKey: ['accounts'] }); qc.invalidateQueries({ queryKey: ['balances'] }); setForm({ name: '', type: 'bank', default_currency: 'HKD', notes: '' }); } });
  const del = useMutation({ mutationFn: (id: number) => api.del(`/accounts/${id}`), onSuccess: () => { qc.invalidateQueries({ queryKey: ['accounts'] }); qc.invalidateQueries({ queryKey: ['balances'] }); } });

  const types = ['bank', 'alipay', 'wechat', 'cash', 'credit_card', 'debit_card', 'savings_card', 'investment', 'other'];

  const balanceRows: BalanceRow[] = Array.isArray(data) ? data : [];
  const balanceByAccount = new Map<string, { balance: number; currency?: string }>();
  for (const row of balanceRows) {
    const balance = toNumber(row.balance);
    if (balance === null) continue;
    balanceByAccount.set(String(row.account_id), { balance, currency: row.balance_currency || undefined });
  }

  const totalCurrency = balanceRows.map(r => r.balance_currency).find(c => !!c);
  const total = [...balanceByAccount.values()].reduce((sum, r) => sum + r.balance, 0);

  return (
    <div className="space-y-6">
      <h2 className="text-2xl font-bold">🏦 Accounts</h2>
      {balanceRows.length > 0 && (
        <div className="bg-surface-light border border-border rounded-lg p-4 w-fit min-w-[10rem]">
          <p className="text-sm text-gray-400">Total</p>
          <p className={`text-2xl font-bold ${total < 0 ? 'text-red-400' : 'text-gray-100'}`}>{formatAmount(total, totalCurrency)}</p>
        </div>
      )}
      <div className="overflow-x-auto border border-border rounded-lg">
        <table className="w-full text-sm">
          <thead className="bg-surface-muted">
            <tr>
              {['ID', 'Name', 'Type', 'Currency', 'Balance', 'Notes', ''].map((c, i) => (
                <th key={i} className={`px-3 py-2 text-gray-400 ${c === 'Balance' ? 'text-right' : 'text-left'}`}>{c}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {(accounts || []).map((a: any) => {
              const entry = balanceByAccount.get(String(a.id));
              return (
                <tr key={a.id} className="border-t border-border">
                  <td className="px-3 py-2">{a.id}</td>
                  <td className="px-3 py-2">{a.name}</td>
                  <td className="px-3 py-2">{a.type}</td>
                  <td className="px-3 py-2">{a.default_currency}</td>
                  <td className={`px-3 py-2 text-right tabular-nums ${entry && entry.balance < 0 ? 'text-red-400' : ''}`}>
                    {entry ? formatAmount(entry.balance, entry.currency) : <span className="text-gray-500">—</span>}
                  </td>
                  <td className="px-3 py-2">{a.notes}</td>
                  <td className="px-3 py-2"><button className="text-red-400 text-xs" onClick={() => del.mutate(a.id)}>🗑</button></td>
                </tr>
              );
            })}
            {accounts && accounts.length === 0 && (
              <tr className="border-t border-border"><td colSpan={7} className="px-3 py-2 text-gray-500">No accounts.</td></tr>
            )}
          </tbody>
        </table>
      </div>
      <details className="bg-surface-light border border-border rounded-lg p-4">
        <summary className="cursor-pointer font-medium">➕ Add Account</summary>
        <div className="mt-4 grid grid-cols-2 gap-3">
          <input className="bg-surface border border-border rounded px-3 py-1.5 text-sm" placeholder="Name" value={form.name} onChange={e => setForm(f => ({ ...f, name: e.target.value }))} />
          <select className="bg-surface border border-border rounded px-3 py-1.5 text-sm" value={form.type} onChange={e => setForm(f => ({ ...f, type: e.target.value }))}>{types.map(t => <option key={t} value={t}>{t}</option>)}</select>
          <input className="bg-surface border border-border rounded px-3 py-1.5 text-sm" placeholder="Currency (HKD)" value={form.default_currency} onChange={e => setForm(f => ({ ...f, default_currency: e.target.value }))} />
          <input className="bg-surface border border-border rounded px-3 py-1.5 text-sm" placeholder="Notes" value={form.notes} onChange={e => setForm(f => ({ ...f, notes: e.target.value }))} />
        </div>
        <button className="mt-4 px-4 py-2 bg-blue-600 hover:bg-blue-500 rounded text-sm font-medium" onClick={() => create.mutate(form)}>Create</button>
      </details>
    </div>
  );
}
