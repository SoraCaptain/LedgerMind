import { useState } from 'react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { Trash2 } from 'lucide-react';
import { api, parseApiError } from '../lib/api';
import { useUserId, useUser, useAuth, type AuthUser } from '../lib/auth';
import { ConfirmDialog } from '../components/ui/ConfirmDialog';

export function Ledgers() {
  const qc = useQueryClient();
  const { updateUser } = useAuth();
  const user = useUser();
  const userId = useUserId();
  const { data: ledgers } = useQuery<any[]>({ queryKey: ['ledgers'], queryFn: () => api.get(`/ledgers/?user_id=${userId}`) });
  const [form, setForm] = useState({ name: '', currency: 'HKD' });

  // ── delete flow: click → confirm dialog (with budget count) → request ──
  const [pendingDel, setPendingDel] = useState<{ ledger: any; budgetCount: number } | null>(null);
  const [delError, setDelError] = useState('');

  const create = useMutation({ mutationFn: (b: any) => api.post(`/ledgers/?user_id=${userId}`, b), onSuccess: () => { qc.invalidateQueries({ queryKey: ['ledgers'] }); setForm({ name: '', currency: 'HKD' }); } });

  const del = useMutation({
    mutationFn: (id: number) => api.del(`/ledgers/${id}?user_id=${userId}`),
    onSuccess: async () => {
      setPendingDel(null);
      setDelError('');
      try {
        updateUser(await api.get<AuthUser>('/auth/me')); // deleting the active ledger clears last_ledger_id
      } catch {
        /* auth refresh failure is non-fatal for the delete itself */
      }
      qc.invalidateQueries(); // also flush budgets lists (cascade-deleted server-side)
    },
    onError: (e) => setDelError(parseApiError(e)),
  });

  const switchLedger = useMutation({
    mutationFn: (id: number) => api.post(`/ledgers/switch?user_id=${userId}`, { ledger_id: id }),
    onSuccess: async () => {
      try {
        updateUser(await api.get<AuthUser>('/auth/me')); // refresh last_ledger_id in context + localStorage
      } catch {
        /* auth refresh failure is non-fatal for the switch itself */
      }
      qc.invalidateQueries();
    },
  });

  const activeId = user?.last_ledger_id ?? null;

  async function askDelete(ledger: any) {
    setDelError('');
    let budgetCount = 0;
    try {
      const budgets = await api.get<any[]>(`/budgets/?user_id=${userId}&ledger_id=${ledger.id}`);
      budgetCount = Array.isArray(budgets) ? budgets.length : 0;
    } catch {
      /* count fetch failure must not block deletion — dialog just omits the count */
    }
    setPendingDel({ ledger, budgetCount });
  }

  const delMsg = pendingDel
    ? [
        `确认删除账本 [${pendingDel.ledger.name}] (${pendingDel.ledger.currency}) 吗？`,
        pendingDel.budgetCount > 0 ? `将同时删除 ${pendingDel.budgetCount} 个预算` : '',
        '此操作不可恢复',
      ].filter(Boolean).join('\n')
    : '';

  return (
    <div className="space-y-6">
      <h2 className="text-2xl font-bold">📒 Ledgers</h2>
      {/* Desktop: table */}
      <div className="hidden md:block overflow-x-auto border border-border rounded-lg">
        <table className="w-full text-sm">
          <thead className="bg-surface-muted"><tr>{['ID', 'Name', 'Currency', 'Actions'].map(c => <th key={c} className="text-left px-3 py-2 text-gray-400">{c}</th>)}</tr></thead>
          <tbody>
            {(ledgers || []).map((l: any) => {
              const isActive = l.id === activeId;
              return (
                <tr key={l.id} className={`border-t border-border ${isActive ? 'bg-blue-500/5' : ''}`}>
                  <td className="px-3 py-2 text-gray-500">{l.id}</td>
                  <td className="px-3 py-2">
                    <span className="flex items-center gap-2">
                      <span className="text-gray-200">{l.name}</span>
                      {isActive && <span className="px-1.5 py-0.5 text-[10px] font-medium bg-blue-600/20 text-blue-400 rounded">当前</span>}
                    </span>
                  </td>
                  <td className="px-3 py-2">{l.currency}</td>
                  <td className="px-3 py-2 flex gap-2">
                    <button
                      className="text-blue-400 text-xs disabled:opacity-40 disabled:cursor-default"
                      disabled={isActive || switchLedger.isPending}
                      onClick={() => switchLedger.mutate(l.id)}
                    >
                      {isActive ? '✓ 已激活' : 'Activate'}
                    </button>
                    <button className="text-red-400 text-xs" onClick={() => askDelete(l)}>🗑</button>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      {/* Mobile: card list */}
      <div className="md:hidden border border-border rounded-lg bg-surface-light">
        {(ledgers || []).map((l: any) => {
          const isActive = l.id === activeId;
          return (
            <div key={l.id} className={`flex items-center justify-between gap-3 px-4 py-3 border-b border-border last:border-b-0 ${isActive ? 'bg-blue-500/5' : ''}`}>
              <div className="min-w-0">
                <p className="font-medium text-gray-200 truncate flex items-center gap-2">
                  {l.name}
                  {isActive && <span className="px-1.5 py-0.5 text-[10px] font-medium bg-blue-600/20 text-blue-400 rounded flex-shrink-0">当前</span>}
                </p>
                <p className="text-xs text-gray-500">{l.currency} · #{l.id}</p>
              </div>
              <div className="flex items-center gap-1 flex-shrink-0">
                <button
                  className="px-3 py-1.5 text-xs text-blue-400 active:bg-blue-500/10 rounded disabled:opacity-40 disabled:cursor-default"
                  disabled={isActive || switchLedger.isPending}
                  onClick={() => switchLedger.mutate(l.id)}
                >
                  {isActive ? '✓ 已激活' : '激活'}
                </button>
                <button className="p-2 text-gray-500 active:text-red-400" aria-label="删除" onClick={() => askDelete(l)}>
                  <Trash2 className="w-4 h-4" />
                </button>
              </div>
            </div>
          );
        })}
      </div>
      {delError && <p className="text-sm text-red-400">❌ {delError}</p>}
      <details className="bg-surface-light border border-border rounded-lg p-4">
        <summary className="cursor-pointer font-medium">➕ Create Ledger</summary>
        <div className="mt-4 grid grid-cols-1 sm:grid-cols-[1fr_1fr_auto] gap-3">
          <input className="bg-surface border border-border rounded px-3 py-2 md:py-1.5 text-sm" placeholder="Name" value={form.name} onChange={e => setForm(f => ({ ...f, name: e.target.value }))} />
          <input className="bg-surface border border-border rounded px-3 py-2 md:py-1.5 text-sm" placeholder="Currency (HKD)" value={form.currency} onChange={e => setForm(f => ({ ...f, currency: e.target.value }))} />
          <button className="px-4 py-2.5 md:py-1.5 bg-blue-600 hover:bg-blue-500 active:bg-blue-700 rounded text-sm font-medium" onClick={() => create.mutate(form)}>Create</button>
        </div>
      </details>

      {pendingDel && (
        <ConfirmDialog
          title="删除账本"
          message={delMsg}
          confirmText="删除"
          danger
          loading={del.isPending}
          onConfirm={() => del.mutate(pendingDel.ledger.id)}
          onCancel={() => { if (!del.isPending) setPendingDel(null); }}
        />
      )}
    </div>
  );
}
