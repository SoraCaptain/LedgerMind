import { useMemo, useState } from 'react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { Pencil, Trash2 } from 'lucide-react';
import { api, parseApiError } from '../lib/api';
import { useUser } from '../lib/auth';
import { ConfirmDialog } from '../components/ui/ConfirmDialog';
import { useT, type TfKey } from '../lib/i18n';

type Rule = {
  id: number;
  type: 'expense' | 'income' | 'transfer';
  title: string | null;
  frequency: string;
  amount: number | string;
  currency: string;
  start_date: string;
  next_due: string;
  account_id: number;
  ledger_id: number;
  category_id: number | null;
  to_account_id?: number | null;
  to_amount?: number | string | null;
  account_name?: string | null;
  ledger_name?: string | null;
  category_name?: string | null;
  to_account_name?: string | null;
  last_error?: string | null;
};

type Form = {
  type: 'expense' | 'income' | 'transfer';
  title: string;
  amount: string;
  currency: string;
  frequency: string;
  account_id: string;
  ledger_id: string;
  category_id: string;
  start_date: string;
  to_account_id: string;
  to_amount: string;
};

const FREQ_KEYS: Record<string, TfKey> = {
  daily: 'sched.freqDaily',
  weekly: 'sched.freqWeekly',
  monthly: 'sched.freqMonthly',
  quarterly: 'sched.freqQuarterly',
  yearly: 'sched.freqYearly',
};

const todayStr = () => {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
};

/** A blank form defaulting to the active ledger and monthly frequency. */
function blankForm(ledgers: any[], activeLedgerId: number | null | undefined): Form {
  const active = ledgers?.find((l: any) => l.id === activeLedgerId);
  return {
    type: 'expense',
    title: '',
    amount: '',
    currency: active?.currency ?? 'CNY',
    frequency: 'monthly',
    account_id: '',
    ledger_id: active ? String(active.id) : ledgers?.[0] ? String(ledgers[0].id) : '',
    category_id: '',
    start_date: todayStr(),
    to_account_id: '',
    to_amount: '',
  };
}

function ruleToForm(r: Rule): Form {
  return {
    type: r.type,
    title: r.title ?? '',
    amount: String(r.amount),
    currency: r.currency,
    frequency: r.frequency,
    account_id: String(r.account_id),
    ledger_id: String(r.ledger_id),
    category_id: r.category_id ? String(r.category_id) : '',
    start_date: r.start_date,
    to_account_id: r.to_account_id ? String(r.to_account_id) : '',
    to_amount: r.to_amount != null ? String(r.to_amount) : '',
  };
}

function formPayload(f: Form) {
  return {
    type: f.type,
    title: f.title.trim() || null,
    amount: Number(f.amount),
    currency: f.currency,
    frequency: f.frequency,
    account_id: Number(f.account_id),
    ledger_id: Number(f.ledger_id),
    category_id: f.category_id ? Number(f.category_id) : null,
    start_date: f.start_date,
    to_account_id: f.type === 'transfer' && f.to_account_id ? Number(f.to_account_id) : null,
    to_amount: f.type === 'transfer' && f.to_amount !== '' ? Number(f.to_amount) : null,
  };
}

/** Shared field grid for the add form and the edit dialog. */
function RuleFields({
  form,
  setForm,
  accounts,
  ledgers,
  categories,
  currencies,
  tr,
}: {
  form: Form;
  setForm: React.Dispatch<React.SetStateAction<Form>>;
  accounts: any[];
  ledgers: any[];
  categories: any[];
  currencies: any[];
  tr: ReturnType<typeof useT>;
}) {
  const inputCls = 'bg-surface border border-border rounded px-3 py-2 md:py-1.5 text-sm';
  const catsOfType = categories.filter((c: any) => c.type === form.type);
  return (
    <div className="grid grid-cols-2 sm:grid-cols-3 gap-3">
      <label className="flex flex-col gap-1 text-xs text-gray-400">
        {tr('sched.type')}
        <div className="flex rounded overflow-hidden border border-border text-sm">
          {(['expense', 'income', 'transfer'] as const).map((t) => (
            <button
              key={t}
              type="button"
              className={`flex-1 px-2 py-2 md:py-1.5 ${form.type === t ? 'bg-blue-600 text-white' : 'bg-surface text-gray-300'}`}
              onClick={() => setForm((f) => ({ ...f, type: t, category_id: '', to_account_id: '', to_amount: '' }))}
            >
              {t === 'expense' ? tr('sched.typeExpense') : t === 'income' ? tr('sched.typeIncome') : tr('sched.typeTransfer')}
            </button>
          ))}
        </div>
      </label>
      <label className="flex flex-col gap-1 text-xs text-gray-400">
        {tr('sched.amount')}
        <input className={inputCls} type="number" min="0" step="0.01" inputMode="decimal"
          value={form.amount} onChange={(e) => setForm((f) => ({ ...f, amount: e.target.value }))} />
      </label>
      <label className="flex flex-col gap-1 text-xs text-gray-400">
        {tr('sched.currency')}
        <select className={inputCls} value={form.currency}
          onChange={(e) => setForm((f) => ({ ...f, currency: e.target.value }))}>
          {(currencies.length ? currencies : [{ code: form.currency, name: '' }]).map((c: any) => (
            <option key={c.code} value={c.code}>{c.code}{c.name ? ` ${c.name}` : ''}</option>
          ))}
        </select>
      </label>
      <label className="flex flex-col gap-1 text-xs text-gray-400">
        {tr('sched.frequency')}
        <select className={inputCls} value={form.frequency}
          onChange={(e) => setForm((f) => ({ ...f, frequency: e.target.value }))}>
          {Object.entries(FREQ_KEYS).map(([v, key]) => (
            <option key={v} value={v}>{tr(key)}</option>
          ))}
        </select>
      </label>
      <label className="flex flex-col gap-1 text-xs text-gray-400">
        {tr('sched.account')}
        <select className={inputCls} value={form.account_id}
          onChange={(e) => {
            const id = e.target.value;
            const acc = accounts.find((a: any) => String(a.id) === id);
            // picking an account snaps the currency to its own — editable after
            setForm((f) => ({ ...f, account_id: id, currency: acc?.default_currency ?? f.currency }));
          }}>
          <option value="">{tr('sched.pickAccount')}</option>
          {accounts.map((a: any) => (
            <option key={a.id} value={a.id}>{a.name} ({a.default_currency})</option>
          ))}
        </select>
      </label>
      <label className="flex flex-col gap-1 text-xs text-gray-400">
        {tr('sched.ledger')}
        <select className={inputCls} value={form.ledger_id}
          onChange={(e) => setForm((f) => ({ ...f, ledger_id: e.target.value }))}>
          {ledgers.map((l: any) => (
            <option key={l.id} value={l.id}>{l.name} ({l.currency})</option>
          ))}
        </select>
      </label>
      <label className="flex flex-col gap-1 text-xs text-gray-400">
        {tr('sched.category')}
        <select className={inputCls} value={form.category_id}
          onChange={(e) => setForm((f) => ({ ...f, category_id: e.target.value }))}>
          <option value="">{tr('sched.noneCategory')}</option>
          {catsOfType.map((c: any) => (
            <option key={c.id} value={c.id}>{c.name}</option>
          ))}
        </select>
      </label>
      <label className="flex flex-col gap-1 text-xs text-gray-400">
        {tr('sched.startDate')}
        <input className={inputCls} type="date" value={form.start_date}
          onChange={(e) => setForm((f) => ({ ...f, start_date: e.target.value }))} />
      </label>
      <label className="flex flex-col gap-1 text-xs text-gray-400">
        {tr('sched.nameLabel')}
        <input className={inputCls} placeholder={tr('sched.namePh')} value={form.title}
          onChange={(e) => setForm((f) => ({ ...f, title: e.target.value }))} />
      </label>
      {form.type === 'transfer' && (() => {
        // cross-currency ⇒ the fixed received amount is required; the
        // backend enforces it, the form surfaces the field only then
        const toAcc = accounts.find((a: any) => String(a.id) === form.to_account_id);
        const cross = !!toAcc && toAcc.default_currency !== form.currency;
        return (
          <>
            <label className="flex flex-col gap-1 text-xs text-gray-400">
              {tr('sched.toAccountLabel')}
              <select className={inputCls} value={form.to_account_id}
                onChange={(e) => setForm((f) => ({ ...f, to_account_id: e.target.value, to_amount: '' }))}>
                <option value="">{tr('sched.pickAccount')}</option>
                {accounts.filter((a: any) => String(a.id) !== form.account_id).map((a: any) => (
                  <option key={a.id} value={a.id}>{a.name} ({a.default_currency})</option>
                ))}
              </select>
            </label>
            {cross && (
              <label className="flex flex-col gap-1 text-xs text-gray-400">
                {tr('sched.toAmountLabel')} ({toAcc.default_currency})
                <input className={inputCls} type="number" min="0" step="0.01" inputMode="decimal"
                  value={form.to_amount} onChange={(e) => setForm((f) => ({ ...f, to_amount: e.target.value }))} />
              </label>
            )}
          </>
        );
      })()}
    </div>
  );
}

export function Scheduled() {
  const qc = useQueryClient();
  const tr = useT();
  const user = useUser();

  const { data: rules } = useQuery<Rule[]>({ queryKey: ['scheduled'], queryFn: () => api.get('/scheduled/') });
  const { data: accounts } = useQuery<any[]>({ queryKey: ['accounts'], queryFn: () => api.get('/accounts/') });
  const { data: ledgers } = useQuery<any[]>({ queryKey: ['ledgers'], queryFn: () => api.get('/ledgers/') });
  const { data: categories } = useQuery<any[]>({ queryKey: ['categories'], queryFn: () => api.get('/categories/') });
  const { data: currencies } = useQuery<any[]>({ queryKey: ['currencies'], queryFn: () => api.get('/currencies/') });

  const [form, setForm] = useState<Form>(() => blankForm([], user?.last_ledger_id));
  const [formError, setFormError] = useState('');
  const [editing, setEditing] = useState<Rule | null>(null);
  const [editForm, setEditForm] = useState<Form | null>(null);
  const [editError, setEditError] = useState('');
  const [pendingDel, setPendingDel] = useState<Rule | null>(null);
  const [delError, setDelError] = useState('');

  const freqLabel = (f: string) => tr(FREQ_KEYS[f] ?? 'sched.freqMonthly');
  const amountText = (r: Rule) =>
    `${Number(r.amount).toLocaleString()} ${r.currency} · ${r.type === 'income' ? tr('sched.typeIncome') : r.type === 'transfer' ? tr('sched.typeTransfer') : tr('sched.typeExpense')}`;

  const create = useMutation({
    mutationFn: (f: Form) => api.post('/scheduled/', formPayload(f)),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['scheduled'] });
      setForm(blankForm(ledgers ?? [], user?.last_ledger_id));
      setFormError('');
    },
    onError: (e) => setFormError(parseApiError(e)),
  });

  const update = useMutation({
    mutationFn: ({ id, f }: { id: number; f: Form }) => api.put(`/scheduled/${id}`, formPayload(f)),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['scheduled'] });
      setEditing(null);
      setEditForm(null);
      setEditError('');
    },
    onError: (e) => setEditError(parseApiError(e)),
  });

  const del = useMutation({
    mutationFn: (id: number) => api.del(`/scheduled/${id}`),
    onSuccess: () => {
      setPendingDel(null);
      setDelError('');
      qc.invalidateQueries({ queryKey: ['scheduled'] });
    },
    onError: (e) => setDelError(parseApiError(e)),
  });

  const canSubmit = (f: Form) => {
    if (f.amount === '' || Number(f.amount) <= 0 || !f.account_id || !f.ledger_id || !f.start_date)
      return false;
    if (f.type !== 'transfer') return true;
    if (!f.to_account_id || f.to_account_id === f.account_id) return false;
    const toAcc = (accounts ?? []).find((a: any) => String(a.id) === f.to_account_id);
    if (toAcc && toAcc.default_currency !== f.currency) return f.to_amount !== '' && Number(f.to_amount) > 0;
    return true;
  };

  const startEdit = (r: Rule) => {
    setEditing(r);
    setEditForm(ruleToForm(r));
    setEditError('');
  };

  const list: Rule[] = useMemo(() => rules ?? [], [rules]);

  return (
    <div className="space-y-6">
      <h2 className="text-2xl font-bold">{tr('sched.pageTitle')}</h2>

      {list.length === 0 && <p className="text-sm text-gray-400">{tr('sched.empty')}</p>}

      {/* Desktop: table */}
      {list.length > 0 && (
      <div className="hidden md:block overflow-x-auto border border-border rounded-lg">
        <table className="w-full text-sm">
          <thead className="bg-surface-muted"><tr>
            <th className="text-left px-3 py-2 text-gray-400 w-10">#</th>
            <th className="text-left px-3 py-2 text-gray-400">{tr('sched.nameLabel')}</th>
            <th className="text-left px-3 py-2 text-gray-400">{tr('sched.frequency')}</th>
            <th className="text-left px-3 py-2 text-gray-400">{tr('sched.amount')}</th>
            <th className="text-left px-3 py-2 text-gray-400">{tr('sched.account')}</th>
            <th className="text-left px-3 py-2 text-gray-400">{tr('sched.ledger')}</th>
            <th className="text-left px-3 py-2 text-gray-400">{tr('sched.nextDue')}</th>
            <th className="text-left px-3 py-2 text-gray-400">{tr('sched.actions')}</th>
          </tr></thead>
          <tbody>
            {list.map((r) => (
              <tr key={r.id} className="border-t border-border">
                <td className="px-3 py-2 text-gray-500">{r.id}</td>
                <td className="px-3 py-2">{r.title || <span className="text-gray-500">{tr('sched.untitled')}</span>}</td>
                <td className="px-3 py-2">{freqLabel(r.frequency)}</td>
                <td className="px-3 py-2 tabular-nums">{amountText(r)}</td>
                <td className="px-3 py-2">{r.to_account_id ? `${r.account_name} → ${r.to_account_name}` : r.account_name}{r.last_error ? <span className="ml-1 text-amber-400" title={r.last_error}>⚠️</span> : ''}</td>
                <td className="px-3 py-2">{r.ledger_name}</td>
                <td className="px-3 py-2 tabular-nums">{r.next_due}</td>
                <td className="px-3 py-2 flex gap-2">
                  <button className="text-blue-400 text-xs flex items-center gap-1" onClick={() => startEdit(r)}>
                    <Pencil className="w-3.5 h-3.5" />{tr('sched.edit')}
                  </button>
                  <button className="p-1 text-red-400" aria-label={tr('sched.deleteAria')} onClick={() => setPendingDel(r)}>
                    <Trash2 className="w-4 h-4" />
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      )}

      {/* Mobile: card list */}
      <div className="md:hidden border border-border rounded-lg bg-surface-light">
        {list.map((r: Rule) => (
          <div key={r.id} className="flex items-center justify-between gap-3 px-4 py-3 border-b border-border last:border-b-0">
            <div className="min-w-0">
              <p className="font-medium text-gray-200 truncate">{r.title || tr('sched.untitled')}</p>
              <p className="text-xs text-gray-500">
                {freqLabel(r.frequency)} · {amountText(r)} · {r.to_account_id ? `${r.account_name} → ${r.to_account_name}` : r.account_name} · {r.ledger_name}
              </p>
              <p className="text-xs text-gray-500">{tr('sched.nextDue')}: {r.next_due}{r.last_error ? ` · ⚠️ ${tr('sched.skipWarning')}` : ''}</p>
            </div>
            <div className="flex items-center gap-1 flex-shrink-0">
              <button className="p-2 text-blue-400" aria-label={tr('sched.edit')} onClick={() => startEdit(r)}>
                <Pencil className="w-4 h-4" />
              </button>
              <button className="p-2 text-gray-500 active:text-red-400" aria-label={tr('sched.deleteAria')} onClick={() => setPendingDel(r)}>
                <Trash2 className="w-4 h-4" />
              </button>
            </div>
          </div>
        ))}
      </div>

      {/* Add form */}
      <details className="bg-surface-light border border-border rounded-lg p-4">
        <summary className="cursor-pointer font-medium">{tr('sched.addTitle')}</summary>
        <div className="mt-4 space-y-3">
          <RuleFields form={form} setForm={setForm} accounts={accounts ?? []} ledgers={ledgers ?? []}
            categories={categories ?? []} currencies={currencies ?? []} tr={tr} />
          {formError && <p className="text-sm text-red-400">❌ {formError}</p>}
          <button
            className="px-4 py-2.5 md:py-1.5 bg-blue-600 hover:bg-blue-500 active:bg-blue-700 rounded text-sm font-medium disabled:opacity-40"
            disabled={!canSubmit(form) || create.isPending}
            onClick={() => create.mutate(form)}
          >
            {create.isPending ? tr('common.saving') : tr('common.create')}
          </button>
        </div>
      </details>

      {/* Edit dialog */}
      {editing && editForm && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60" onClick={() => !update.isPending && setEditing(null)}>
          <div className="bg-surface border border-border rounded-lg p-5 w-[92%] max-w-lg max-h-[85dvh] overflow-y-auto shadow-xl"
            onClick={(e) => e.stopPropagation()}>
            <h3 className="font-semibold mb-4">{tr('sched.editTitle')} #{editing.id}</h3>
            <RuleFields form={editForm}
              setForm={(up) => setEditForm((prev) => (prev ? (typeof up === 'function' ? up(prev) : up) : prev))}
              accounts={accounts ?? []} ledgers={ledgers ?? []}
              categories={categories ?? []} currencies={currencies ?? []} tr={tr} />
            {editError && <p className="text-sm text-red-400 mt-2">❌ {editError}</p>}
            <div className="flex justify-end gap-2 mt-4">
              <button className="px-4 py-2 text-sm rounded border border-border" disabled={update.isPending} onClick={() => setEditing(null)}>
                {tr('common.cancel')}
              </button>
              <button
                className="px-4 py-2 text-sm rounded bg-blue-600 hover:bg-blue-500 disabled:opacity-40"
                disabled={!canSubmit(editForm) || update.isPending}
                onClick={() => update.mutate({ id: editing.id, f: editForm })}
              >
                {update.isPending ? tr('common.saving') : tr('common.save')}
              </button>
            </div>
          </div>
        </div>
      )}

      {pendingDel && (
        <ConfirmDialog
          title={tr('sched.delTitle')}
          message={tr('sched.delMsg1', { id: pendingDel.id, title: pendingDel.title ?? tr('sched.untitled') })}
          confirmText={tr('common.delete')}
          danger
          loading={del.isPending}
          onConfirm={() => del.mutate(pendingDel.id)}
          onCancel={() => { if (!del.isPending) setPendingDel(null); }}
        />
      )}
      {delError && <p className="text-sm text-red-400">❌ {delError}</p>}
    </div>
  );
}
