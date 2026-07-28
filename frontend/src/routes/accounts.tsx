import { useState } from 'react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { api } from '../lib/api';

export function Accounts() {
  const qc = useQueryClient();
  const { data: accounts } = useQuery<any[]>({ queryKey: ['accounts'], queryFn: () => api.get('/accounts/') });
  const [form, setForm] = useState({ name: '', type: 'bank', default_currency: 'HKD', notes: '' });

  const create = useMutation({ mutationFn: (b: any) => api.post('/accounts/', b), onSuccess: () => { qc.invalidateQueries({ queryKey: ['accounts'] }); setForm({ name: '', type: 'bank', default_currency: 'HKD', notes: '' }); } });
  const del = useMutation({ mutationFn: (id: number) => api.del(`/accounts/${id}`), onSuccess: () => qc.invalidateQueries({ queryKey: ['accounts'] }) });

  const types = ['bank', 'alipay', 'wechat', 'cash', 'credit_card', 'debit_card', 'savings_card', 'investment', 'other'];

  return (
    <div className="space-y-6">
      <h2 className="text-2xl font-bold">🏦 Accounts</h2>
      <div className="overflow-x-auto border border-border rounded-lg">
        <table className="w-full text-sm">
          <thead className="bg-surface-muted"><tr>{['ID', 'Name', 'Type', 'Currency', 'Notes', ''].map((c, i) => <th key={i} className="text-left px-3 py-2 text-gray-400">{c}</th>)}</tr></thead>
          <tbody>{(accounts || []).map((a: any) => <tr key={a.id} className="border-t border-border"><td className="px-3 py-2">{a.id}</td><td className="px-3 py-2">{a.name}</td><td className="px-3 py-2">{a.type}</td><td className="px-3 py-2">{a.default_currency}</td><td className="px-3 py-2">{a.notes}</td><td className="px-3 py-2"><button className="text-red-400 text-xs" onClick={() => del.mutate(a.id)}>🗑</button></td></tr>)}</tbody>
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
