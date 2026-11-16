import { useEffect, useRef, useState } from 'react';
import { Pencil, Plus, RefreshCw } from 'lucide-react';
import { TypeBadge } from '../../routes/dashboard';
import { api, parseApiError } from '../../lib/api';
import { toLocalDate } from '../../lib/utils';
import { useT } from '../../lib/i18n';
import { ImageViewer } from './ImageViewer';

// ── Shared form primitives (used by the add/edit transaction dialogs) ──

export function Input({ label, value, onChange, type = 'text', placeholder }: { label: string; value: string; onChange: (v: string) => void; type?: string; placeholder?: string }) {
  return <label className="flex flex-col gap-1 text-sm"><span className="text-gray-400">{label}</span><input className="bg-surface border border-border rounded px-3 py-2 md:py-1.5 text-sm focus:outline-none focus:border-blue-500" type={type} placeholder={placeholder} value={value} onChange={(e) => onChange(e.target.value)} /></label>;
}

export function TextArea({ label, value, onChange, rows = 3 }: { label: string; value: string; onChange: (v: string) => void; rows?: number }) {
  return <label className="flex flex-col gap-1 text-sm"><span className="text-gray-400">{label}</span><textarea className="bg-surface border border-border rounded px-3 py-2 md:py-1.5 text-sm focus:outline-none focus:border-blue-500 resize-y" rows={rows} value={value} onChange={(e) => onChange(e.target.value)} /></label>;
}

export function Select({ label, value, onChange, options }: { label: string; value: string; onChange: (v: string) => void; options: { value: string; label: string }[] }) {
  return <label className="flex flex-col gap-1 text-sm"><span className="text-gray-400">{label}</span><select className="bg-surface border border-border rounded px-3 py-2 md:py-1.5 text-sm focus:outline-none focus:border-blue-500" value={value} onChange={(e) => onChange(e.target.value)}>{options.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}</select></label>;
}

// ── datetime helpers: backend ISO (naive UTC) ↔ <input type="datetime-local"> ──

/** Backend ISO (naive UTC) → value for <input type="datetime-local"> in local time. */
export function toDatetimeLocal(iso?: string | null): string {
  const d = toLocalDate(iso);
  if (!d) return '';
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/** datetime-local value (local) → naive-UTC ISO string the backend expects. */
export function fromDatetimeLocal(v: string): string | undefined {
  const d = new Date(v); // parsed as browser-local
  return Number.isNaN(d.getTime()) ? undefined : d.toISOString().slice(0, 19);
}

// ── numeric helpers for the exchange-rate inputs ──

const num = (v: string): number | null => {
  if (v.trim() === '') return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
};

/** 12 significant digits with trailing zeros stripped — kills float dust
 *  (100 × 7.8 → "780", not "780.0000000000001"). */
const fmt = (n: number) => String(Number(n.toPrecision(12)));

// ── Shared exchange-rate block (the edit dialog's two rate pairs + the add forms) ──

/** One cross-currency rate with three input modes: auto-fetch (a PAST txn
 *  date quotes at that day's reference rate), manual entry, or dual-currency
 *  amounts → computed rate. `amount` is the foreign side, shared with the
 *  form's amount field. */
export function useRateInput({ active, from, to, date, amount, initialRate }: {
  active: boolean;
  from: string;
  to: string;
  date: string; // txn date ('' = never); only a past local date is sent as the day param
  amount: string;
  initialRate?: string; // pre-existing recorded rate; omitted → auto mode
}) {
  const [rate, setRate] = useState(initialRate ?? '');
  const [rateAuto, setRateAuto] = useState(initialRate == null); // true = auto-fetched, user may override
  const [rateErr, setRateErr] = useState<string | null>(null);
  const [autoTick, setAutoTick] = useState(0); // bump → refetch the live rate
  const tr = useT();
  // pairedAmt is the user-typed target-currency amount; dualMode=true while
  // the user drives the rate from the two amounts
  const [pairedAmt, setPairedAmt] = useState('');
  const [dualMode, setDualMode] = useState(false);

  const now = new Date();
  const todayLocal = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`;
  const day = date.slice(0, 10);
  const rateDate = day && day < todayLocal ? day : '';

  useEffect(() => {
    if (!active) { setRateErr(null); return; }
    let alive = true;
    api.get<{ rate: number }>(`/currencies/rate?from_currency=${from}&to_currency=${to}${rateDate ? `&date=${rateDate}` : ''}`)
      .then(r => { if (alive && rateAuto) { setRate(fmt(r.rate)); setDualMode(false); setRateErr(null); } })
      .catch(() => { if (alive && rateAuto) setRateErr(tr('tx.rateFetchFail')); });
    return () => { alive = false; };
  }, [active, from, to, rateAuto, rateDate, autoTick]);

  const onUserRate = (v: string) => { setRate(v); setRateAuto(false); setDualMode(false); };
  // paired-side typing: rate = paired / foreign
  const onPairedAmt = (v: string) => {
    setPairedAmt(v); setDualMode(true); setRateAuto(false);
    const a = num(amount), b = num(v);
    if (a && b) setRate(fmt(b / a));
  };
  // foreign side changed (amount field or the dual row): recompute only
  // while the user drives the rate from the two amounts
  const onForeignAmt = (v: string) => {
    if (!dualMode) return;
    const a = num(v), b = num(pairedAmt);
    if (a && b) setRate(fmt(b / a));
  };
  const refetch = () => { setRateAuto(true); setAutoTick(t => t + 1); };
  // pair switched: back to auto, keep the shown rate until the fetch lands
  const goAuto = () => { setRateAuto(true); setDualMode(false); };
  // basis dropped (e.g. transfer account changed): typed values must not survive
  const reset = () => { setRate(''); setPairedAmt(''); setRateAuto(true); setDualMode(false); setRateErr(null); };

  const amtN = num(amount), rateN = num(rate);
  return {
    rate, rateN, rateErr, pairedAmt, dualMode,
    // display source: user-typed in dual mode, derived (amount × rate) otherwise
    pairedDisplay: dualMode ? pairedAmt : (amtN != null && rateN != null ? fmt(amtN * rateN) : ''),
    onUserRate, onPairedAmt, onForeignAmt, refetch, goAuto, reset,
  };
}

export type RateInput = ReturnType<typeof useRateInput>;

/** Rate input + 自动获取 button + dual-currency amounts row. Labels come from
 *  the consumer — the edit dialog's two blocks name their pairs differently. */
export function RateFields({ input, amount, onAmountChange, label, caption, foreignAria, pairedAria, from, to }: {
  input: RateInput;
  amount: string;
  onAmountChange: (v: string) => void;
  label: string;
  caption: string;
  foreignAria: string;
  pairedAria: string;
  from: string;
  to: string;
}) {
  const tr = useT();
  return (
    <>
      <div className="flex items-end gap-2">
        <div className="flex-1">
          <Input label={label} value={input.rate} onChange={input.onUserRate} type="number" />
        </div>
        <button
          type="button"
          className="mb-0.5 px-3 py-1.5 rounded text-sm border border-border hover:bg-surface-muted whitespace-nowrap"
          onClick={input.refetch}
        >
          <RefreshCw size={14} className="inline-block mr-1 -mt-0.5" />
          {tr('tx.autoFetch')}
        </button>
      </div>
      {input.rateErr && <p className="text-xs text-red-400">{input.rateErr}</p>}
      <div className="flex flex-col gap-1 text-sm">
        <span className="text-gray-400">{caption}</span>
        <div className="grid grid-cols-[1fr_auto_1fr] gap-2">
          <div className="relative">
            <input
              aria-label={foreignAria}
              className="w-full bg-surface border border-border rounded px-3 py-2 md:py-1.5 pr-10 text-sm focus:outline-none focus:border-blue-500"
              type="number"
              value={amount}
              onChange={(e) => { input.onForeignAmt(e.target.value); onAmountChange(e.target.value); }}
            />
            <span className="absolute right-2.5 top-1/2 -translate-y-1/2 text-xs text-gray-400 pointer-events-none">{from}</span>
          </div>
          <span className="self-center text-gray-400">≈</span>
          <div className="relative">
            <input
              aria-label={pairedAria}
              className="w-full bg-surface border border-border rounded px-3 py-2 md:py-1.5 pr-10 text-sm focus:outline-none focus:border-blue-500"
              type="number"
              value={input.pairedDisplay}
              onChange={(e) => input.onPairedAmt(e.target.value)}
            />
            <span className="absolute right-2.5 top-1/2 -translate-y-1/2 text-xs text-gray-400 pointer-events-none">{to}</span>
          </div>
        </div>
      </div>
    </>
  );
}

// ── Modal shell ──

function Modal({ children, onClose }: { children: React.ReactNode; onClose: () => void }) {
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4" onClick={onClose}>
      <div className="bg-surface border border-border rounded-lg p-5 w-full max-w-sm shadow-xl max-h-[85vh] overflow-y-auto" onClick={(e) => e.stopPropagation()}>
        {children}
      </div>
    </div>
  );
}

// ── Edit dialog (title / amount / date / merchant / notes / ledger) — partial PUT /transactions/{id} ──

export function EditTxDialog({ tx, ledgers, categories, accounts, saving, error, onSave, onClose }: {
  tx: any;
  ledgers: { id: number; name: string; currency: string }[];
  categories: { id: number; name: string; type?: string }[];
  accounts: { id: number; name: string; default_currency?: string }[];
  saving: boolean;
  error: string | null;
  onSave: (body: { title: string; original_amount: string; txn_date?: string; merchant?: string; notes?: string; ledger_id?: number; category_id?: number | null; account_id?: number; to_account_id?: number; to_amount?: number | null; currency?: string; exchange_rate?: number | null }) => void;
  onClose: () => void;
}) {
  const [title, setTitle] = useState(tx.title || '');
  // receipt attachment opened in the in-app lightbox — a bare image tab
  // renders top-left and strands PWA users outside the app
  const [viewingAtt, setViewingAtt] = useState<string | null>(null);
  const [amount, setAmount] = useState(tx.original_amount != null ? String(tx.original_amount) : '');
  const [dt, setDt] = useState(toDatetimeLocal(tx.txn_date ?? tx.created_at));
  const [merchant, setMerchant] = useState(tx.merchant || '');
  const [notes, setNotes] = useState(tx.notes || '');
  const [ledgerId, setLedgerId] = useState(tx.ledger_id != null ? String(tx.ledger_id) : '');
  const [categoryId, setCategoryId] = useState(tx.category_id != null ? String(tx.category_id) : '');
  const [accountId, setAccountId] = useState(tx.account_id != null ? String(tx.account_id) : '');
  const [toAccountId, setToAccountId] = useState(tx.to_account_id != null ? String(tx.to_account_id) : '');

  // ── amount currency + rate ──
  const [currency, setCurrency] = useState((tx.currency || '').toUpperCase());
  // selectable currencies from the maintained list; the txn's own currency
  // stays an option even when missing from the list; adjustments are locked
  const [currencyCodes, setCurrencyCodes] = useState<string[]>([]);
  useEffect(() => {
    api.get<{ code: string; name?: string }[]>('/currencies/')
      .then(list => setCurrencyCodes(list.map(c => c.code.toUpperCase())))
      .catch(() => setCurrencyCodes([]));
  }, []);
  // ── account/currency layout: a transfer leaves in the from-account's own
  // currency, so the pick follows it and is locked to it ──
  const isTransfer = tx.type === 'transfer';
  const fromAccountCurrency = accounts.find(a => String(a.id) === accountId)?.default_currency?.toUpperCase() ?? null;
  const toAccountCurrency = accounts.find(a => String(a.id) === toAccountId)?.default_currency?.toUpperCase() ?? null;
  const crossTransfer = isTransfer && !!toAccountCurrency && currency !== toAccountCurrency;
  const currencyOptions = (tx.type === 'adjustment' || (isTransfer && fromAccountCurrency)
    ? [currency]
    : Array.from(new Set([currency, ...currencyCodes]))
  ).map(code => ({ value: code, label: code }));
  const ledgerCurrency = tx.type !== 'adjustment'
    ? (ledgers.find(l => String(l.id) === (ledgerId || tx.ledger_id))?.currency || '').toUpperCase()
    : '';
  // needsRate = the standalone ledger-rate block. When the destination IS
  // the ledger currency, the F→T rate below is that same pair — one block.
  const needsRate = tx.type !== 'adjustment' && !!ledgerCurrency && currency !== ledgerCurrency
    && !(isTransfer && toAccountCurrency === ledgerCurrency);
  // ── the two rate blocks (ledger rate + transfer F→T) share useRateInput;
  // a backdated txn quotes at its own day's rate (the hook keys the day
  // param on the dialog's dt, so an in-dialog date edit re-quotes) ──
  const ledgerRate = useRateInput({
    active: needsRate, from: currency, to: ledgerCurrency, date: dt, amount,
    initialRate: tx.exchange_rate != null ? String(tx.exchange_rate) : undefined,
  });
  const toRate = useRateInput({
    active: crossTransfer, from: currency, to: toAccountCurrency ?? '', date: dt, amount,
    initialRate: tx.to_amount != null && Number(tx.original_amount) > 0
      ? fmt(Number(tx.to_amount) / Number(tx.original_amount))
      : undefined,
  });

  // legacy transfers recorded in a currency other than the from-account's:
  // normalize once on mount (a transfer leaves in the account's currency)
  useEffect(() => {
    if (isTransfer && fromAccountCurrency && currency !== fromAccountCurrency) setCurrency(fromAccountCurrency);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // the amount feeds the standalone 金额 field and both dual-currency rows
  const onAmount = (v: string) => {
    setAmount(v);
    ledgerRate.onForeignAmt(v);
    toRate.onForeignAmt(v);
  };

  const onFromAccount = (v: string) => {
    setAccountId(v);
    if (isTransfer) {
      const cur = accounts.find(a => String(a.id) === v)?.default_currency?.toUpperCase();
      if (cur) setCurrency(cur);
      toRate.reset();
    }
  };
  const onToAccount = (v: string) => { setToAccountId(v); toRate.reset(); };

  // ── image attachments (0-3, saved immediately — not tied to 保存) ──
  const [atts, setAtts] = useState<{ id: number; storage_key: string }[]>([]);
  const [attErr, setAttErr] = useState<string | null>(null);
  const [attBusy, setAttBusy] = useState(false);
  const fileRef = useRef<HTMLInputElement>(null);
  const tr = useT();
  useEffect(() => {
    api.get<{ id: number; storage_key: string }[]>(`/transactions/${tx.id}/attachments`).then(setAtts).catch(() => setAtts([]));
  }, [tx.id]);

  const onPickFiles = async (fl: FileList | null) => {
    if (!fl?.length) return;
    const room = 3 - atts.length;
    if (room <= 0) return;
    const files = Array.from(fl).slice(0, room);
    if (fl.length > room) setAttErr(tr('tx.tooManyImages', { n: room }));
    const fd = new FormData();
    files.forEach(f => fd.append('files', f));
    setAttBusy(true); setAttErr(null);
    try {
      const created = await api.upload<{ id: number; storage_key: string }[]>(`/transactions/${tx.id}/attachments`, fd);
      setAtts(prev => [...prev, ...created]);
    } catch (e) {
      setAttErr(parseApiError(e));
    } finally {
      setAttBusy(false);
      if (fileRef.current) fileRef.current.value = '';
    }
  };
  const removeAtt = async (id: number) => {
    setAttBusy(true); setAttErr(null);
    try {
      await api.del(`/attachments/${id}`);
      setAtts(prev => prev.filter(a => a.id !== id));
    } catch (e) {
      setAttErr(parseApiError(e));
    } finally {
      setAttBusy(false);
    }
  };

  // adjustment txns carry signed amounts (negative = decrease); all others must stay ≥ 0
  const amountOk = amount.trim() !== '' && Number.isFinite(Number(amount)) && (tx.type === 'adjustment' || Number(amount) >= 0);
  // adjustments are account-scoped (no ledger); non-adjustments need one
  const ledgerOk = tx.type === 'adjustment' || ledgerId !== '';
  // transfers need a destination distinct from the payer
  const transferOk = !isTransfer || (toAccountId !== '' && toAccountId !== accountId);
  const valid = amountOk && dt !== '' && ledgerOk && transferOk;

  // destination amount: typed 转入金额 only in dual mode (stale typed values
  // must not survive a mode switch), else amount × rate; null = conversion fallback
  const amtN = num(amount);
  const toAmountOut = crossTransfer
    ? (toRate.dualMode && toRate.pairedAmt.trim() !== '' ? num(toRate.pairedAmt) : (amtN != null && toRate.rateN != null ? Number(fmt(amtN * toRate.rateN)) : null))
    : null;
  // when the destination IS the ledger currency, the F→T rate doubles as the
  // ledger rate (needsRate is suppressed for that pair)
  const effRateN = isTransfer && toAccountCurrency === ledgerCurrency && toRate.rateN != null
    ? toRate.rateN
    : (needsRate ? ledgerRate.rateN : null);

  // categories offered follow the txn type; the txn's current category stays
  // selectable even when its type no longer matches (legacy rows)
  const typeCategories = categories.filter(c => c.type === tx.type);
  const currentCat = categories.find(c => String(c.id) === categoryId);
  const categoryOptions = (currentCat && !typeCategories.some(c => c.id === currentCat.id)
    ? [...typeCategories, currentCat]
    : typeCategories
  ).map(c => ({ value: String(c.id), label: c.name }));

  const save = () => onSave({
    title,
    original_amount: amount,
    txn_date: fromDatetimeLocal(dt),
    // merchant/notes sent as-is: '' clears them (exclude_unset keeps them set)
    merchant,
    notes,
    // omit when unchanged so the backend skips the cross-currency recompute
    ledger_id: tx.type !== 'adjustment' && ledgerId !== String(tx.ledger_id ?? '') ? Number(ledgerId) : undefined,
    // account only when changed (payer account)
    account_id: accountId !== '' && accountId !== String(tx.account_id ?? '') ? Number(accountId) : undefined,
    // transfer destination when changed
    to_account_id: isTransfer && toAccountId !== String(tx.to_account_id ?? '') ? Number(toAccountId) : undefined,
    // exact received amount for cross-currency transfers; omitted when not
    // computable so the backend keeps (or clears, on a changed basis) the old one
    to_amount: isTransfer && toAmountOut != null ? toAmountOut : undefined,
    // amount currency: sent whenever editable, so the backend recalcs against
    // it; with a manual/known rate when a foreign one is needed
    currency: tx.type === 'adjustment' ? undefined : currency,
    exchange_rate: tx.type === 'adjustment' ? undefined : effRateN,
    // category always sent when editable: '' clears it (null), else the picked id
    category_id: tx.type === 'adjustment' ? undefined : (categoryId === '' ? null : Number(categoryId)),
  });

  return (
    <>
    <Modal onClose={() => !saving && onClose()}>
      <div className="flex items-center gap-2 mb-4">
        <Pencil size={18} className="text-blue-400" />
        <h3 className="font-bold">{tr('tx.editTitle')}</h3>
        <TypeBadge type={tx.type} />
      </div>
      <div className="space-y-3">
        <Input label={tr('tx.labelTitle')} value={title} onChange={setTitle} />
        <div className="grid grid-cols-[1fr_6rem] gap-2">
          <Input label={tr('tx.labelAmount')} value={amount} onChange={onAmount} type="number" />
          <Select
            label={tr('tx.labelCurrency')}
            value={currency}
            onChange={v => { setCurrency(v); ledgerRate.goAuto(); }}
            options={currencyOptions}
          />
        </div>
        {tx.type !== 'adjustment' && needsRate && (
          <RateFields
            input={ledgerRate}
            amount={amount}
            onAmountChange={onAmount}
            label={tr('tx.rateLabel', { from: currency, to: ledgerCurrency })}
            caption={tr('tx.dualCaption')}
            foreignAria={tr('tx.foreignAria', { c: currency })}
            pairedAria={tr('tx.pairedAria', { c: ledgerCurrency })}
            from={currency}
            to={ledgerCurrency}
          />
        )}
        {crossTransfer && (
          <RateFields
            input={toRate}
            amount={amount}
            onAmountChange={onAmount}
            label={tr('tx.toRateLabel', { from: currency, to: toAccountCurrency ?? '' })}
            caption={tr('tx.dualTransferCaption')}
            foreignAria={tr('tx.outAria', { c: currency })}
            pairedAria={tr('tx.inAria', { c: toAccountCurrency ?? '' })}
            from={currency}
            to={toAccountCurrency ?? currency}
          />
        )}
        <Input label={tr('tx.labelTime')} value={dt} onChange={setDt} type="datetime-local" />
        <Input label={tr('tx.labelMerchant')} value={merchant} onChange={setMerchant} placeholder={tr('tx.merchantPh')} />
        {Array.isArray(tx.item_lines) && tx.item_lines.length > 0 && (
          <div className="flex flex-col gap-1 text-sm">
            <span className="text-gray-400">{tr('tx.itemsFromReceipt', { n: tx.item_lines.length })}</span>
            <div className="bg-surface-muted rounded px-3 py-2 space-y-1">
              {tx.item_lines.map((line: any, i: number) => (
                <div key={i} className="flex justify-between gap-3">
                  <span className="text-gray-200 truncate">
                    {line.name}{line.qty != null && line.qty !== 1 ? ` ×${line.qty}` : ''}
                  </span>
                  <span className="text-gray-300 tabular-nums flex-shrink-0">
                    {line.total ?? line.unit_price ?? ''} {currency}
                  </span>
                </div>
              ))}
              <div className="flex justify-between gap-3 border-t border-border pt-1 mt-1">
                <span className="text-gray-400">{tr('tx.total')}</span>
                <span className="text-gray-100 tabular-nums font-medium">
                  {tx.item_lines.reduce((s: number, l: any) => s + Number(l.total ?? l.unit_price ?? 0), 0)} {currency}
                </span>
              </div>
            </div>
          </div>
        )}
        {tx.type !== 'adjustment' && (
          <Select
            label={tr('tx.labelCategory')}
            value={categoryId}
            onChange={setCategoryId}
            options={[{ value: '', label: tr('tx.noCategory') }, ...categoryOptions]}
          />
        )}
        <Select
          label={isTransfer ? tr('tx.accountFrom') : tr('tx.accountPayer')}
          value={accountId}
          onChange={onFromAccount}
          options={accounts.map(a => ({
            value: String(a.id),
            label: a.default_currency ? `${a.name} (${a.default_currency})` : a.name,
          }))}
        />
        {isTransfer && (
          <Select
            label={tr('tx.toAccount')}
            value={toAccountId}
            onChange={onToAccount}
            options={accounts.filter(a => String(a.id) !== accountId).map(a => ({
              value: String(a.id),
              label: a.default_currency ? `${a.name} (${a.default_currency})` : a.name,
            }))}
          />
        )}
        {tx.type !== 'adjustment' && (
          <Select
            label={tr('tx.ledgerHint')}
            value={ledgerId}
            onChange={setLedgerId}
            options={ledgers.map(l => ({ value: String(l.id), label: `${l.name} (${l.currency})` }))}
          />
        )}
        <TextArea label={tr('tx.labelNotes')} value={notes} onChange={setNotes} />
        <div className="flex flex-col gap-1 text-sm">
          <span className="text-gray-400">{tr('tx.images', { n: atts.length })}</span>
          <div className="flex gap-2 flex-wrap">
            {atts.map(a => (
              <div key={a.id} className="relative">
                <img
                  src={`/api/v1/attachments/key/${a.storage_key}?size=thumb`}
                  className="w-16 h-16 object-cover rounded border border-border cursor-zoom-in"
                  title={tr('tx.viewFullImage')}
                  onClick={() => setViewingAtt(`/api/v1/attachments/key/${a.storage_key}`)}
                />
                <button
                  className="absolute -top-1.5 -right-1.5 w-5 h-5 rounded-full bg-red-600 text-white text-xs leading-none shadow"
                  onClick={() => !attBusy && removeAtt(a.id)}
                  disabled={attBusy}
                  title={tr('tx.deleteImage')}
                >×</button>
              </div>
            ))}
            {atts.length < 3 && (
              <button
                className="w-16 h-16 rounded border border-dashed border-border text-gray-400 hover:border-blue-500 text-2xl leading-none disabled:opacity-50"
                onClick={() => fileRef.current?.click()}
                disabled={attBusy}
                title={tr('tx.addImage')}
              >＋</button>
            )}
            <input ref={fileRef} type="file" accept="image/*" multiple className="hidden" onChange={e => onPickFiles(e.target.files)} />
          </div>
          {attErr && <p className="text-xs text-red-400">{attErr}</p>}
        </div>
      </div>
      {error && <p className="mt-3 text-sm text-red-400">{error}</p>}
      <div className="flex justify-end gap-2 mt-5">
        <button className="px-4 py-1.5 rounded text-sm border border-border hover:bg-surface-muted disabled:opacity-50" onClick={onClose} disabled={saving}>{tr('common.cancel')}</button>
        <button
          className="px-4 py-1.5 rounded text-sm text-white bg-blue-600 hover:bg-blue-500 disabled:opacity-50"
          disabled={!valid || saving}
          onClick={save}
        >
          {saving ? tr('common.saving') : tr('common.save')}
        </button>
      </div>
    </Modal>
    {viewingAtt && <ImageViewer url={viewingAtt} onClose={() => setViewingAtt(null)} />}
    </>
  );
}

// ── Add dialog — POST /transactions/ ──

// The account page's default ledger: the newest one (serial ids are
// insertion order) whose currency matches the account's own, else the first
function defaultLedgerId(ledgers: { id: number; currency: string }[], defaultCurrency?: string): string {
  if (defaultCurrency) {
    const match = ledgers
      .filter(l => (l.currency || '').toUpperCase() === defaultCurrency.toUpperCase())
      .reduce((best, l) => (best === null || l.id > best.id ? l : best), null as { id: number } | null);
    if (match) return String(match.id);
  }
  return ledgers[0] ? String(ledgers[0].id) : '';
}

export function AddTxDialog({
  accounts, categories, ledgers,
  defaultAccountId, defaultCurrency,
  saving, error, onSave, onClose,
}: {
  accounts: { id: number; name: string }[];
  categories: { id: number; name: string; type?: string }[];
  ledgers: { id: number; name: string; currency: string }[];
  defaultAccountId?: string;
  defaultCurrency?: string;
  saving: boolean;
  error: string | null;
  onSave: (body: Record<string, unknown>) => void;
  onClose: () => void;
}) {
  const [form, setForm] = useState({
    type: 'expense',
    ledger_id: defaultLedgerId(ledgers, defaultCurrency),
    account_id: defaultAccountId ?? '',
    category_id: '',
    original_amount: '',
    currency: (defaultCurrency ?? ledgers[0]?.currency ?? 'HKD').toUpperCase(),
    title: '',
    merchant: '',
    notes: '',
    txn_date: new Date().toISOString().slice(0, 10),
  });
  const set = (patch: Partial<typeof form>) => setForm(f => ({ ...f, ...patch }));
  const tr = useT();

  // ledgers/account can still be in flight at mount — re-apply both defaults
  // until the user picks; a pick is never overridden
  const ledgerTouched = useRef(false);
  const currencyTouched = useRef(false);
  useEffect(() => {
    if (ledgerTouched.current || ledgers.length === 0) return;
    const id = defaultLedgerId(ledgers, defaultCurrency);
    const cur = (defaultCurrency ?? ledgers[0]?.currency ?? 'HKD').toUpperCase();
    setForm(f => (f.ledger_id === id && (currencyTouched.current || f.currency === cur))
      ? f : { ...f, ledger_id: id, currency: currencyTouched.current ? f.currency : cur });
  }, [ledgers, defaultCurrency]);

  // Selectable currencies from the maintained list; keep the current pick as
  // an option even when missing from the list
  const [currencyCodes, setCurrencyCodes] = useState<string[]>([]);
  useEffect(() => {
    api.get<{ code: string }[]>('/currencies/').then(l => setCurrencyCodes(l.map(c => c.code.toUpperCase()))).catch(() => {});
  }, []);
  const currencyOpts = Array.from(new Set([form.currency, ...currencyCodes])).map(c => ({ value: c, label: c }));
  // picking a ledger defaults the currency to that ledger's own
  const onLedgerChange = (v: string) => {
    ledgerTouched.current = true;
    currencyTouched.current = true;
    const cur = ledgers.find(l => String(l.id) === v)?.currency;
    set({ ledger_id: v, currency: cur ? cur.toUpperCase() : form.currency });
  };

  // cross-currency: the same three rate modes as the edit dialog, against
  // the picked ledger's currency
  const ledgerCurrency = (ledgers.find(l => String(l.id) === form.ledger_id)?.currency || '').toUpperCase();
  const needsRate = !!ledgerCurrency && form.currency !== ledgerCurrency;
  const rate = useRateInput({ active: needsRate, from: form.currency, to: ledgerCurrency, date: form.txn_date, amount: form.original_amount });
  const onAmount = (v: string) => { set({ original_amount: v }); rate.onForeignAmt(v); };

  const amountOk = form.original_amount.trim() !== '' && Number.isFinite(Number(form.original_amount)) && Number(form.original_amount) > 0;
  const valid = amountOk && form.ledger_id !== '' && form.account_id !== '' && form.currency.length === 3;

  return (
    <Modal onClose={() => !saving && onClose()}>
      <div className="flex items-center gap-2 mb-4">
        <Plus size={18} className="text-blue-400" />
        <h3 className="font-bold">{tr('tx.addTitle')}</h3>
      </div>
      <div className="grid grid-cols-2 gap-3">
        {/* switching type drops the picked category — its id belongs to the old type */}
        <Select label={tr('tx.labelType')} value={form.type} onChange={(v) => set({ type: v, category_id: '' })} options={[{ value: 'expense', label: tr('type.expense') }, { value: 'income', label: tr('type.income') }]} />
        <Input label={tr('tx.amountWithCurrency', { c: form.currency })} value={form.original_amount} onChange={onAmount} type="number" />
        <Select label={tr('tx.labelLedger')} value={form.ledger_id} onChange={onLedgerChange} options={ledgers.map(l => ({ value: String(l.id), label: `${l.name} (${l.currency})` }))} />
        <Select label={tr('tx.labelAccount')} value={form.account_id} onChange={(v) => set({ account_id: v })} options={accounts.map(a => ({ value: String(a.id), label: a.name }))} />
        <Select label={tr('tx.labelCurrency')} value={form.currency} onChange={(v) => { currencyTouched.current = true; set({ currency: v }); rate.goAuto(); }} options={currencyOpts} />
        <Select label={tr('tx.labelCategory')} value={form.category_id} onChange={(v) => set({ category_id: v })} options={[{ value: '', label: '--' }, ...categories.filter(c => c.type === form.type).map(c => ({ value: String(c.id), label: c.name }))]} />
        {needsRate && (
          <div className="col-span-2 space-y-3">
            <RateFields
              input={rate}
              amount={form.original_amount}
              onAmountChange={onAmount}
              label={tr('tx.rateLabel', { from: form.currency, to: ledgerCurrency })}
              caption={tr('tx.dualCaption')}
              foreignAria={tr('tx.foreignAria', { c: form.currency })}
              pairedAria={tr('tx.pairedAria', { c: ledgerCurrency })}
              from={form.currency}
              to={ledgerCurrency}
            />
          </div>
        )}
        <Input label={tr('tx.labelTitle')} value={form.title} onChange={(v) => set({ title: v })} />
        <Input label={tr('tx.labelMerchant')} value={form.merchant} onChange={(v) => set({ merchant: v })} />
        <Input label={tr('tx.labelDate')} value={form.txn_date} onChange={(v) => set({ txn_date: v })} type="date" />
        <Input label={tr('tx.labelNotes')} value={form.notes} onChange={(v) => set({ notes: v })} />
      </div>
      {error && <p className="mt-3 text-sm text-red-400">{error}</p>}
      <div className="flex justify-end gap-2 mt-5">
        <button className="px-4 py-1.5 rounded text-sm border border-border hover:bg-surface-muted disabled:opacity-50" onClick={onClose} disabled={saving}>{tr('common.cancel')}</button>
        <button
          className="px-4 py-1.5 rounded text-sm text-white bg-blue-600 hover:bg-blue-500 disabled:opacity-50"
          disabled={!valid || saving}
          onClick={() => onSave({
            ...form,
            // Backend: category_id is Optional[int] — '' would fail validation, omit instead
            category_id: form.category_id || undefined,
            title: form.title || undefined,
            merchant: form.merchant || undefined,
            notes: form.notes || undefined,
            txn_date: form.txn_date || undefined,
            // cross-currency: the picked/computed rate; omitted when unknown —
            // the backend then fetches, and 503s ask for a manual rate
            exchange_rate: needsRate && rate.rateN != null ? rate.rateN : undefined,
          })}
        >
          {saving ? tr('common.saving') : tr('common.save')}
        </button>
      </div>
    </Modal>
  );
}
