import { useState } from 'react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { api } from '../lib/api';

export function Ledgers() {
  const qc = useQueryClient();
  const { data: ledgers } = useQuery<any[]>({ queryKey: ['ledgers'], queryFn: () => api.get('/ledgers/?user_id=1') });
  const [form, setForm] = useState({ name: '', currency: 'HKD' });

  const create = useMutation({ mutationFn: (b: any) => api.post(`/ledgers/?user_id=1`, b), onSuccess: () => { qc.invalidateQueries({ queryKey: ['ledgers'] }); setForm({ name: '', currency: 'HKD' }); } });
  const del = useMutation({ mutationFn: (id: number) => api.del(`/ledgers/${id}?user_id=1`), onSuccess: () => qc.invalidateQueries({ queryKey: ['ledgers'] }) });
  const switchLedger = useMutation({ mutationFn: (id: number) => api.post(`/ledgers/switch?user_id=1`, { ledger_id: id }), onSuccess: () => qc.invalidateQueries() });

  return (
    <div className="space-y-6">
      <h2 className="text-2xl font-bold">📒 Ledgers</h2>
      <div className="overflow-x-auto border border-border rounded-lg">
        <table className="w-full text-sm">
          <thead className="bg-surface-muted"><tr>{['ID', 'Name', 'Currency', 'Actions'].map(c => <th key={c} className="text-left px-3 py-2 text-gray-400">{c}</th>)}</tr></thead>
          <tbody>{(ledgers || []).map((l: any) => <tr key={l.id} className="border-t border-border"><td className="px-3 py-2">{l.id}</td><td className="px-3 py-2">{l.name}</td><td className="px-3 py-2">{l.currency}</td><td className="px-3 py-2 flex gap-2"><button className="text-blue-400 text-xs" onClick={() => switchLedger.mutate(l.id)}>Activate</button><button className="text-red-400 text-xs" onClick={() => del.mutate(l.id)}>🗑</button></td></tr>)}</tbody>
        </table>
      </div>
      <details className="bg-surface-light border border-border rounded-lg p-4">
        <summary className="cursor-pointer font-medium">➕ Create Ledger</summary>
        <div className="mt-4 flex gap-3">
          <input className="bg-surface border border-border rounded px-3 py-1.5 text-sm" placeholder="Name" value={form.name} onChange={e => setForm(f => ({ ...f, name: e.target.value }))} />
          <input className="bg-surface border border-border rounded px-3 py-1.5 text-sm" placeholder="Currency (HKD)" value={form.currency} onChange={e => setForm(f => ({ ...f, currency: e.target.value }))} />
          <button className="px-4 py-1.5 bg-blue-600 hover:bg-blue-500 rounded text-sm" onClick={() => create.mutate(form)}>Create</button>
        </div>
      </details>
    </div>
  );
}
