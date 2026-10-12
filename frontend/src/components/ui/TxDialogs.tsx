import { useEffect, useRef, useState } from 'react';
import { Pencil, Plus, RefreshCw } from 'lucide-react';
import { TypeBadge } from '../../routes/dashboard';
import { api, parseApiError } from '../../lib/api';
import { toLocalDate } from '../../lib/utils';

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
  const [rate, setRate] = useState(tx.exchange_rate != null ? String(tx.exchange_rate) : '');
  const [rateAuto, setRateAuto] = useState(tx.exchange_rate == null); // true = auto-fetched, user may override
  const [rateErr, setRateErr] = useState<string | null>(null);
  const [autoTick, setAutoTick] = useState(0); // bump → refetch the live rate
  // dual-currency row: baseAmt is the user-typed ledger-currency amount;
  // dualMode=true while the user drives the rate from the two amounts
  const [baseAmt, setBaseAmt] = useState('');
  const [dualMode, setDualMode] = useState(false);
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
  // a backdated txn previews at its own day's rate (ECB reference), not
  // today's — keyed on the dialog's own dt so an in-dialog date edit
  // re-quotes; dt is datetime-local, so both sides compare local dates
  const now = new Date();
  const todayLocal = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`;
  const rateDate = dt.slice(0, 10) < todayLocal ? dt.slice(0, 10) : '';
  // auto-fetch the live rate whenever the currency pair needs one and the
  // user hasn't typed a manual rate; autoTick lets the 自动获取 button refetch
  useEffect(() => {
    if (!needsRate) { setRateErr(null); return; }
    let alive = true;
    api.get<{ rate: number }>(`/currencies/rate?from_currency=${currency}&to_currency=${ledgerCurrency}${rateDate ? `&date=${rateDate}` : ''}`)
      .then(r => { if (alive && rateAuto) { setRate(fmt(r.rate)); setDualMode(false); setRateErr(null); } })
      .catch(() => { if (alive && rateAuto) setRateErr('无法获取实时汇率，请手动输入'); });
    return () => { alive = false; };
  }, [needsRate, currency, ledgerCurrency, rateAuto, rateDate, tx.id, autoTick]);

  // ── transfer destination side: F→T rate + 转入金额 (same three input modes) ──
  const [toAmt, setToAmt] = useState(tx.to_amount != null ? String(tx.to_amount) : '');
  const [toRate, setToRate] = useState(() => {
    if (tx.to_amount != null && Number(tx.original_amount) > 0) {
      return fmt(Number(tx.to_amount) / Number(tx.original_amount));
    }
    return '';
  });
  const [toRateAuto, setToRateAuto] = useState(tx.to_amount == null);
  const [toRateErr, setToRateErr] = useState<string | null>(null);
  const [toAutoTick, setToAutoTick] = useState(0);
  const [toDualMode, setToDualMode] = useState(false);

  const resetTransferRate = () => {
    setToRate(''); setToAmt(''); setToRateAuto(true);
    setToDualMode(false); setToRateErr(null);
  };

  // legacy transfers recorded in a currency other than the from-account's:
  // normalize once on mount (a transfer leaves in the account's currency)
  useEffect(() => {
    if (isTransfer && fromAccountCurrency && currency !== fromAccountCurrency) setCurrency(fromAccountCurrency);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (!crossTransfer) { setToRateErr(null); return; }
    let alive = true;
    api.get<{ rate: number }>(`/currencies/rate?from_currency=${currency}&to_currency=${toAccountCurrency}${rateDate ? `&date=${rateDate}` : ''}`)
      .then(r => { if (alive && toRateAuto) { setToRate(fmt(r.rate)); setToDualMode(false); setToRateErr(null); } })
      .catch(() => { if (alive && toRateAuto) setToRateErr('无法获取实时汇率，请手动输入'); });
    return () => { alive = false; };
  }, [crossTransfer, currency, toAccountCurrency, toRateAuto, rateDate, tx.id, toAutoTick]);

  const onToAmt = (v: string) => {
    setToAmt(v); setToDualMode(true); setToRateAuto(false);
    const a = num(amount), b = num(v);
    if (a && b) setToRate(fmt(b / a));
  };
  const onToRate = (v: string) => { setToRate(v); setToRateAuto(false); setToDualMode(false); };

  // the amount feeds the standalone 金额 field and both dual-currency rows
  const onAmount = (v: string) => {
    setAmount(v);
    if (dualMode) {
      const a = num(v), b = num(baseAmt);
      if (a && b) setRate(fmt(b / a));
    }
    if (toDualMode) {
      const a = num(v), b = num(toAmt);
      if (a && b) setToRate(fmt(b / a));
    }
  };
  // typing the ledger-currency side switches to dual mode: rate = base / foreign
  const onBaseAmt = (v: string) => {
    setBaseAmt(v); setDualMode(true); setRateAuto(false);
    const a = num(amount), b = num(v);
    if (a && b) setRate(fmt(b / a));
  };
  const onRate = (v: string) => { setRate(v); setRateAuto(false); setDualMode(false); };
  // display source: user-typed in dual mode, derived (amount × rate) otherwise
  const amtN = num(amount), rateN = num(rate);
  const baseDisplay = dualMode ? baseAmt : (amtN != null && rateN != null ? fmt(amtN * rateN) : '');
  const toRateN = num(toRate);
  const toDisplay = toDualMode ? toAmt : (amtN != null && toRateN != null ? fmt(amtN * toRateN) : '');

  const onFromAccount = (v: string) => {
    setAccountId(v);
    if (isTransfer) {
      const cur = accounts.find(a => String(a.id) === v)?.default_currency?.toUpperCase();
      if (cur) setCurrency(cur);
      resetTransferRate();
    }
  };
  const onToAccount = (v: string) => { setToAccountId(v); resetTransferRate(); };

  // ── image attachments (0-3, saved immediately — not tied to 保存) ──
  const [atts, setAtts] = useState<{ id: number; storage_key: string }[]>([]);
  const [attErr, setAttErr] = useState<string | null>(null);
  const [attBusy, setAttBusy] = useState(false);
  const fileRef = useRef<HTMLInputElement>(null);
  useEffect(() => {
    api.get<{ id: number; storage_key: string }[]>(`/transactions/${tx.id}/attachments`).then(setAtts).catch(() => setAtts([]));
  }, [tx.id]);

  const onPickFiles = async (fl: FileList | null) => {
    if (!fl?.length) return;
    const room = 3 - atts.length;
    if (room <= 0) return;
    const files = Array.from(fl).slice(0, room);
    if (fl.length > room) setAttErr(`每笔交易最多 3 张，仅上传前 ${room} 张`);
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
  const toAmountOut = crossTransfer
    ? (toDualMode && toAmt.trim() !== '' ? num(toAmt) : (amtN != null && toRateN != null ? Number(fmt(amtN * toRateN)) : null))
    : null;
  // when the destination IS the ledger currency, the F→T rate doubles as the
  // ledger rate (needsRate is suppressed for that pair)
  const effRateN = isTransfer && toAccountCurrency === ledgerCurrency && toRateN != null
    ? toRateN
    : (needsRate ? rateN : null);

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
    <Modal onClose={() => !saving && onClose()}>
      <div className="flex items-center gap-2 mb-4">
        <Pencil size={18} className="text-blue-400" />
        <h3 className="font-bold">编辑交易</h3>
        <TypeBadge type={tx.type} />
      </div>
      <div className="space-y-3">
        <Input label="标题" value={title} onChange={setTitle} />
        <div className="grid grid-cols-[1fr_6rem] gap-2">
          <Input label="金额" value={amount} onChange={onAmount} type="number" />
          <Select
            label="货币"
            value={currency}
            onChange={v => { setCurrency(v); setRateAuto(true); setDualMode(false); }}
            options={currencyOptions}
          />
        </div>
        {tx.type !== 'adjustment' && needsRate && (
          <>
            <div className="flex items-end gap-2">
              <div className="flex-1">
                <Input label={`汇率（1 ${currency} = ? ${ledgerCurrency}）`} value={rate} onChange={onRate} type="number" />
              </div>
              <button
                type="button"
                className="mb-0.5 px-3 py-1.5 rounded text-sm border border-border hover:bg-surface-muted whitespace-nowrap"
                onClick={() => { setRateAuto(true); setAutoTick(t => t + 1); }}
              >
                <RefreshCw size={14} className="inline-block mr-1 -mt-0.5" />自动获取
              </button>
            </div>
            {rateErr && <p className="text-xs text-red-400">{rateErr}</p>}
            <div className="flex flex-col gap-1 text-sm">
              <span className="text-gray-400">双币金额（两种都填好，自动算出汇率）</span>
              <div className="grid grid-cols-[1fr_auto_1fr] gap-2">
                <div className="relative">
                  <input
                    aria-label={`原币金额（${currency}）`}
                    className="w-full bg-surface border border-border rounded px-3 py-2 md:py-1.5 pr-10 text-sm focus:outline-none focus:border-blue-500"
                    type="number"
                    value={amount}
                    onChange={(e) => onAmount(e.target.value)}
                  />
                  <span className="absolute right-2.5 top-1/2 -translate-y-1/2 text-xs text-gray-400 pointer-events-none">{currency}</span>
                </div>
                <span className="self-center text-gray-400">≈</span>
                <div className="relative">
                  <input
                    aria-label={`账本货币金额（${ledgerCurrency}）`}
                    className="w-full bg-surface border border-border rounded px-3 py-2 md:py-1.5 pr-10 text-sm focus:outline-none focus:border-blue-500"
                    type="number"
                    value={baseDisplay}
                    onChange={(e) => onBaseAmt(e.target.value)}
                  />
                  <span className="absolute right-2.5 top-1/2 -translate-y-1/2 text-xs text-gray-400 pointer-events-none">{ledgerCurrency}</span>
                </div>
              </div>
            </div>
          </>
        )}
        {crossTransfer && (
          <>
            <div className="flex items-end gap-2">
              <div className="flex-1">
                <Input label={`转入汇率（1 ${currency} = ? ${toAccountCurrency}）`} value={toRate} onChange={onToRate} type="number" />
              </div>
              <button
                type="button"
                className="mb-0.5 px-3 py-1.5 rounded text-sm border border-border hover:bg-surface-muted whitespace-nowrap"
                onClick={() => { setToRateAuto(true); setToAutoTick(t => t + 1); }}
              >
                <RefreshCw size={14} className="inline-block mr-1 -mt-0.5" />自动获取
              </button>
            </div>
            {toRateErr && <p className="text-xs text-red-400">{toRateErr}</p>}
            <div className="flex flex-col gap-1 text-sm">
              <span className="text-gray-400">双币金额（转出 / 转入，两种都填好，自动算出汇率）</span>
              <div className="grid grid-cols-[1fr_auto_1fr] gap-2">
                <div className="relative">
                  <input
                    aria-label={`转出金额（${currency}）`}
                    className="w-full bg-surface border border-border rounded px-3 py-2 md:py-1.5 pr-10 text-sm focus:outline-none focus:border-blue-500"
                    type="number"
                    value={amount}
                    onChange={(e) => onAmount(e.target.value)}
                  />
                  <span className="absolute right-2.5 top-1/2 -translate-y-1/2 text-xs text-gray-400 pointer-events-none">{currency}</span>
                </div>
                <span className="self-center text-gray-400">≈</span>
                <div className="relative">
                  <input
                    aria-label={`转入金额（${toAccountCurrency}）`}
                    className="w-full bg-surface border border-border rounded px-3 py-2 md:py-1.5 pr-10 text-sm focus:outline-none focus:border-blue-500"
                    type="number"
                    value={toDisplay}
                    onChange={(e) => onToAmt(e.target.value)}
                  />
                  <span className="absolute right-2.5 top-1/2 -translate-y-1/2 text-xs text-gray-400 pointer-events-none">{toAccountCurrency}</span>
                </div>
              </div>
            </div>
          </>
        )}
        <Input label="时间" value={dt} onChange={setDt} type="datetime-local" />
        <Input label="商户" value={merchant} onChange={setMerchant} placeholder="可选" />
        {Array.isArray(tx.item_lines) && tx.item_lines.length > 0 && (
          <div className="flex flex-col gap-1 text-sm">
            <span className="text-gray-400">明细（{tx.item_lines.length} 项，来自小票）</span>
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
                <span className="text-gray-400">合计</span>
                <span className="text-gray-100 tabular-nums font-medium">
                  {tx.item_lines.reduce((s: number, l: any) => s + Number(l.total ?? l.unit_price ?? 0), 0)} {currency}
                </span>
              </div>
            </div>
          </div>
        )}
        {tx.type !== 'adjustment' && (
          <Select
            label="分类"
            value={categoryId}
            onChange={setCategoryId}
            options={[{ value: '', label: '-- 无分类 --' }, ...categoryOptions]}
          />
        )}
        <Select
          label={isTransfer ? '账户（转出）' : '账户（付款账户）'}
          value={accountId}
          onChange={onFromAccount}
          options={accounts.map(a => ({
            value: String(a.id),
            label: a.default_currency ? `${a.name} (${a.default_currency})` : a.name,
          }))}
        />
        {isTransfer && (
          <Select
            label="转入账户"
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
            label="账本（跨币种会按汇率重算本位币金额）"
            value={ledgerId}
            onChange={setLedgerId}
            options={ledgers.map(l => ({ value: String(l.id), label: `${l.name} (${l.currency})` }))}
          />
        )}
        <TextArea label="备注" value={notes} onChange={setNotes} />
        <div className="flex flex-col gap-1 text-sm">
          <span className="text-gray-400">图片（{atts.length}/3，选完立即上传）</span>
          <div className="flex gap-2 flex-wrap">
            {atts.map(a => (
              <div key={a.id} className="relative">
                <img
                  src={`/api/v1/attachments/key/${a.storage_key}?size=thumb`}
                  className="w-16 h-16 object-cover rounded border border-border cursor-zoom-in"
                  title="点击查看原图"
                  onClick={() => window.open(`/api/v1/attachments/key/${a.storage_key}`, '_blank')}
                />
                <button
                  className="absolute -top-1.5 -right-1.5 w-5 h-5 rounded-full bg-red-600 text-white text-xs leading-none shadow"
                  onClick={() => !attBusy && removeAtt(a.id)}
                  disabled={attBusy}
                  title="删除图片"
                >×</button>
              </div>
            ))}
            {atts.length < 3 && (
              <button
                className="w-16 h-16 rounded border border-dashed border-border text-gray-400 hover:border-blue-500 text-2xl leading-none disabled:opacity-50"
                onClick={() => fileRef.current?.click()}
                disabled={attBusy}
                title="添加图片"
              >＋</button>
            )}
            <input ref={fileRef} type="file" accept="image/*" multiple className="hidden" onChange={e => onPickFiles(e.target.files)} />
          </div>
          {attErr && <p className="text-xs text-red-400">{attErr}</p>}
        </div>
      </div>
      {error && <p className="mt-3 text-sm text-red-400">{error}</p>}
      <div className="flex justify-end gap-2 mt-5">
        <button className="px-4 py-1.5 rounded text-sm border border-border hover:bg-surface-muted disabled:opacity-50" onClick={onClose} disabled={saving}>取消</button>
        <button
          className="px-4 py-1.5 rounded text-sm text-white bg-blue-600 hover:bg-blue-500 disabled:opacity-50"
          disabled={!valid || saving}
          onClick={save}
        >
          {saving ? '保存中…' : '保存'}
        </button>
      </div>
    </Modal>
  );
}

// ── Add dialog — POST /transactions/ ──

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
    ledger_id: ledgers[0] ? String(ledgers[0].id) : '',
    account_id: defaultAccountId ?? '',
    category_id: '',
    original_amount: '',
    currency: defaultCurrency ?? ledgers[0]?.currency ?? 'HKD',
    title: '',
    merchant: '',
    notes: '',
    txn_date: new Date().toISOString().slice(0, 10),
  });
  const set = (patch: Partial<typeof form>) => setForm(f => ({ ...f, ...patch }));

  // Selectable currencies from the maintained list; keep the current pick as
  // an option even when missing from the list
  const [currencyCodes, setCurrencyCodes] = useState<string[]>([]);
  useEffect(() => {
    api.get<{ code: string }[]>('/currencies/').then(l => setCurrencyCodes(l.map(c => c.code.toUpperCase()))).catch(() => {});
  }, []);
  const currencyOpts = Array.from(new Set([form.currency, ...currencyCodes])).map(c => ({ value: c, label: c }));
  // picking a ledger defaults the currency to that ledger's own
  const onLedgerChange = (v: string) => {
    const cur = ledgers.find(l => String(l.id) === v)?.currency;
    set({ ledger_id: v, currency: cur ? cur.toUpperCase() : form.currency });
  };

  const amountOk = form.original_amount.trim() !== '' && Number.isFinite(Number(form.original_amount)) && Number(form.original_amount) > 0;
  const valid = amountOk && form.ledger_id !== '' && form.account_id !== '' && form.currency.length === 3;

  return (
    <Modal onClose={() => !saving && onClose()}>
      <div className="flex items-center gap-2 mb-4">
        <Plus size={18} className="text-blue-400" />
        <h3 className="font-bold">添加交易</h3>
      </div>
      <div className="grid grid-cols-2 gap-3">
        {/* switching type drops the picked category — its id belongs to the old type */}
        <Select label="Type" value={form.type} onChange={(v) => set({ type: v, category_id: '' })} options={[{ value: 'expense', label: 'Expense' }, { value: 'income', label: 'Income' }]} />
        <Input label={`Amount (${form.currency})`} value={form.original_amount} onChange={(v) => set({ original_amount: v })} type="number" />
        <Select label="Ledger" value={form.ledger_id} onChange={onLedgerChange} options={ledgers.map(l => ({ value: String(l.id), label: `${l.name} (${l.currency})` }))} />
        <Select label="Account" value={form.account_id} onChange={(v) => set({ account_id: v })} options={accounts.map(a => ({ value: String(a.id), label: a.name }))} />
        <Select label="Currency" value={form.currency} onChange={(v) => set({ currency: v })} options={currencyOpts} />
        <Select label="Category" value={form.category_id} onChange={(v) => set({ category_id: v })} options={[{ value: '', label: '--' }, ...categories.filter(c => c.type === form.type).map(c => ({ value: String(c.id), label: c.name }))]} />
        <Input label="Title" value={form.title} onChange={(v) => set({ title: v })} />
        <Input label="Merchant" value={form.merchant} onChange={(v) => set({ merchant: v })} />
        <Input label="Date" value={form.txn_date} onChange={(v) => set({ txn_date: v })} type="date" />
        <Input label="Notes" value={form.notes} onChange={(v) => set({ notes: v })} />
      </div>
      {error && <p className="mt-3 text-sm text-red-400">{error}</p>}
      <div className="flex justify-end gap-2 mt-5">
        <button className="px-4 py-1.5 rounded text-sm border border-border hover:bg-surface-muted disabled:opacity-50" onClick={onClose} disabled={saving}>取消</button>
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
          })}
        >
          {saving ? '保存中…' : '保存'}
        </button>
      </div>
    </Modal>
  );
}
