import { useState } from 'react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { Check, Pencil, Plus, Trash2, X } from 'lucide-react';
import { api, parseApiError } from '../lib/api';
import { ConfirmDialog } from '../components/ui/ConfirmDialog';
import { useT } from '../lib/i18n';
import type { TfKey } from '../lib/i18n';

type CategoryType = 'expense' | 'income' | 'transfer' | 'adjustment';

type Category = { id: number; name: string; type: CategoryType };

const TYPE_GROUPS: { value: CategoryType; labelKey: TfKey; badge: string }[] = [
  { value: 'expense', labelKey: 'type.expense', badge: 'bg-red-500/15 text-red-400' },
  { value: 'income', labelKey: 'type.income', badge: 'bg-green-500/15 text-green-400' },
  { value: 'transfer', labelKey: 'type.transfer', badge: 'bg-blue-500/15 text-blue-400' },
  { value: 'adjustment', labelKey: 'type.adjustment', badge: 'bg-amber-500/15 text-amber-400' },
];

export function Categories() {
  const qc = useQueryClient();
  const tr = useT();
  const { data: categories } = useQuery<Category[]>({
    queryKey: ['categories'],
    queryFn: () => api.get<Category[]>('/categories/'),
  });

  // ── create ──
  const [form, setForm] = useState<{ name: string; type: CategoryType }>({ name: '', type: 'expense' });
  const [createError, setCreateError] = useState('');
  const create = useMutation({
    mutationFn: (b: { name: string; type: CategoryType }) => api.post('/categories/', b),
    onSuccess: () => {
      setCreateError('');
      setForm((f) => ({ ...f, name: '' }));
      qc.invalidateQueries({ queryKey: ['categories'] });
    },
    onError: (e) => setCreateError(parseApiError(e)),
  });

  // ── inline rename / re-type (one row at a time) ──
  // editError is id-scoped: a late callback for a cancelled row must not touch
  // a newly opened editor. (Reopening the SAME row pre-settle is still racy; accepted.)
  const [editing, setEditing] = useState<{ id: number; name: string; type: CategoryType } | null>(null);
  const [editError, setEditError] = useState<{ id: number; msg: string } | null>(null);
  const update = useMutation({
    mutationFn: (c: { id: number; name: string; type: CategoryType }) =>
      api.put(`/categories/${c.id}`, { name: c.name, type: c.type }),
    onSuccess: (_data, vars) => {
      setEditing((prev) => (prev && prev.id === vars.id ? null : prev));
      qc.invalidateQueries({ queryKey: ['categories'] });
    },
    onError: (e, vars) => setEditError({ id: vars.id, msg: parseApiError(e) }),
  });

  // ── delete flow: click → confirm dialog → request ──
  const [pendingDel, setPendingDel] = useState<Category | null>(null);
  const [delError, setDelError] = useState('');
  const del = useMutation({
    mutationFn: (id: number) => api.del(`/categories/${id}`),
    onSuccess: () => {
      setPendingDel(null);
      setDelError('');
      qc.invalidateQueries({ queryKey: ['categories'] });
    },
    onError: (e) => setDelError(parseApiError(e)),
  });

  const byType = (t: CategoryType): Category[] => (categories ?? []).filter((c: Category) => c.type === t);

  return (
    <div className="space-y-6">
      <h2 className="text-2xl font-bold">{tr('cat.title')}</h2>

      {/* create form */}
      <div className="border border-border rounded-lg p-3 md:p-4">
        <div className="flex flex-col md:flex-row gap-2">
          <input
            aria-label={tr('cat.nameAria')}
            className="flex-1 px-3 py-2 rounded bg-surface-muted border border-border text-sm focus:outline-none focus:ring-1 focus:ring-blue-500"
            placeholder={tr('cat.namePh')}
            value={form.name}
            onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && form.name.trim() && !create.isPending) create.mutate({ name: form.name.trim(), type: form.type });
            }}
          />
          <select
            aria-label={tr('cat.typeAria')}
            className="px-3 py-2 rounded bg-surface-muted border border-border text-sm"
            value={form.type}
            onChange={(e) => setForm((f) => ({ ...f, type: e.target.value as CategoryType }))}
          >
            {TYPE_GROUPS.map((g) => (
              <option key={g.value} value={g.value}>{tr(g.labelKey)}</option>
            ))}
          </select>
          <button
            className="flex items-center justify-center gap-1 px-4 py-2 rounded text-sm text-white bg-blue-600 hover:bg-blue-500 disabled:opacity-50"
            disabled={!form.name.trim() || create.isPending}
            onClick={() => create.mutate({ name: form.name.trim(), type: form.type })}
          >
            <Plus className="w-4 h-4" /> {tr('common.add')}
          </button>
        </div>
        {createError && <p className="mt-2 text-sm text-red-400" role="alert">{createError}</p>}
      </div>

      {/* grouped lists */}
      {TYPE_GROUPS.map((g) => {
        const items = byType(g.value);
        return (
          <section key={g.value} aria-label={tr(g.labelKey)} className="border border-border rounded-lg overflow-hidden">
            <header className="flex items-center gap-2 px-3 md:px-4 py-2 bg-surface-muted border-b border-border">
              <span className={`px-1.5 py-0.5 rounded text-xs font-medium ${g.badge}`}>{tr(g.labelKey)}</span>
              <span className="text-xs text-gray-500">{items.length}</span>
            </header>
            {items.length === 0 && <p className="px-4 py-3 text-sm text-gray-500">{tr('cat.none')}</p>}
            <ul>
              {items.map((c) => {
                // const binding lets TS narrow `ed` inside the edit-mode JSX
                const ed = editing !== null && editing.id === c.id ? editing : null;
                return (
                  <li key={c.id} className="border-b border-border last:border-b-0">
                    {ed ? (
                      <div className="flex flex-col md:flex-row gap-2 px-3 md:px-4 py-2">
                        <input
                          aria-label={tr('cat.editNameAria')}
                          className="flex-1 px-3 py-1.5 rounded bg-surface-muted border border-border text-sm focus:outline-none focus:ring-1 focus:ring-blue-500"
                          value={ed.name}
                          onChange={(e) => setEditing((prev) => (prev && prev.id === c.id ? { ...prev, name: e.target.value } : prev))}
                          onKeyDown={(e) => {
                            if (e.key === 'Enter' && ed.name.trim() && !update.isPending) update.mutate(ed);
                            if (e.key === 'Escape') { setEditing(null); setEditError(null); }
                          }}
                          autoFocus
                        />
                        <select
                          aria-label={tr('cat.editTypeAria')}
                          className="px-3 py-1.5 rounded bg-surface-muted border border-border text-sm"
                          value={ed.type}
                          onChange={(e) => setEditing((prev) => (prev && prev.id === c.id ? { ...prev, type: e.target.value as CategoryType } : prev))}
                        >
                          {TYPE_GROUPS.map((t) => (
                            <option key={t.value} value={t.value}>{tr(t.labelKey)}</option>
                          ))}
                        </select>
                        <div className="flex gap-1">
                          <button
                            aria-label={tr('cat.saveAria')}
                            className="p-2 rounded text-green-400 hover:bg-surface-muted disabled:opacity-50"
                            disabled={!ed.name.trim() || update.isPending}
                            onClick={() => update.mutate(ed)}
                          >
                            <Check className="w-4 h-4" />
                          </button>
                          <button
                            aria-label={tr('cat.cancelAria')}
                            className="p-2 rounded text-gray-500 hover:bg-surface-muted"
                            onClick={() => { setEditing(null); setEditError(null); }}
                          >
                            <X className="w-4 h-4" />
                          </button>
                        </div>
                      </div>
                    ) : (
                      <div className="flex items-center gap-2 px-3 md:px-4 py-2">
                        <span className="flex-1 text-sm">{c.name}</span>
                        <button
                          aria-label={tr('cat.editAria', { name: c.name })}
                          className="p-2 -mr-1 text-gray-500 hover:text-gray-300"
                          onClick={() => { setEditing({ id: c.id, name: c.name, type: c.type }); setEditError(null); }}
                        >
                          <Pencil className="w-4 h-4" />
                        </button>
                        <button
                          aria-label={tr('cat.deleteAria', { name: c.name })}
                          className="p-2 -mr-2 text-gray-500 hover:text-red-400"
                          onClick={() => { setPendingDel(c); setDelError(''); }}
                        >
                          <Trash2 className="w-4 h-4" />
                        </button>
                      </div>
                    )}
                    {ed && editError?.id === ed.id && (
                      <p className="px-4 pb-2 text-sm text-red-400" role="alert">{editError.msg}</p>
                    )}
                  </li>
                );
              })}
            </ul>
          </section>
        );
      })}

      {pendingDel && (
        <>
          {delError && <p className="text-sm text-red-400" role="alert">{delError}</p>}
          <ConfirmDialog
            title={tr('cat.delTitle')}
            message={tr('cat.delMsg', { name: pendingDel.name })}
            confirmText={tr('common.delete')}
            danger
            loading={del.isPending}
            onConfirm={() => del.mutate(pendingDel.id)}
            onCancel={() => { setPendingDel(null); setDelError(''); }}
          />
        </>
      )}
    </div>
  );
}
