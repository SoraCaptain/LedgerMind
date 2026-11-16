/// <reference types="vitest/globals" />
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { vi } from 'vitest';
import { EditTxDialog, AddTxDialog } from './TxDialogs';

/**
 * Regression tests for the EditTxDialog exchange-rate block (three input
 * methods, added 2026-10): manual rate input, auto-fetch button, and the
 * dual-currency row where entering both amounts computes rate = base/foreign.
 */

vi.mock('../../lib/api', () => ({
  api: { get: vi.fn(), del: vi.fn(), upload: vi.fn() },
  parseApiError: (e: unknown) => String(e),
}));
vi.mock('../../routes/dashboard', () => ({
  TypeBadge: ({ type }: { type: string }) => <span>{type}</span>,
}));

import { api } from '../../lib/api';

const LIVE_RATE = 7.8; // 1 USD = 7.8 HKD

const tx = {
  id: 1, type: 'expense', title: 'lunch',
  original_amount: '100', currency: 'USD',
  exchange_rate: null, base_amount: null, base_currency: 'HKD',
  ledger_id: 2, account_id: 3, category_id: null,
  txn_date: '2026-01-01T12:00:00', merchant: '', notes: '', item_lines: [],
};
const props = {
  ledgers: [{ id: 2, name: 'Daily', currency: 'HKD' }],
  categories: [],
  accounts: [{ id: 3, name: 'Cash' }],
  saving: false,
  error: null,
  onClose: () => {},
};

const rateInput = () => screen.getByLabelText('汇率（1 USD = ? HKD）') as HTMLInputElement;
const baseInput = () => screen.getByLabelText('账本货币金额（HKD）') as HTMLInputElement;
const dualForeignInput = () => screen.getByLabelText('原币金额（USD）') as HTMLInputElement;

function renderDialog(onSave = vi.fn()) {
  render(<EditTxDialog tx={tx} {...props} onSave={onSave} />);
  return onSave;
}

beforeEach(() => {
  vi.clearAllMocks();
  (api.get as ReturnType<typeof vi.fn>).mockImplementation(async (url: string) => {
    if (url === '/currencies/') return [{ code: 'HKD' }, { code: 'USD' }];
    if (url.startsWith('/currencies/rate')) return { rate: LIVE_RATE };
    if (url.includes('/attachments')) return [];
    throw new Error(`unexpected GET ${url}`);
  });
});

describe('EditTxDialog rate methods', () => {
  it('auto-fetches the live rate on open and previews the converted amount', async () => {
    renderDialog();
    await waitFor(() => expect(rateInput().value).toBe('7.8'));
    expect(baseInput().value).toBe('780');
  });

  it('sends the txn date for a backdated transaction (day-of rate, not today\'s)', async () => {
    renderDialog();
    await waitFor(() => expect(rateInput().value).toBe('7.8'));
    const url = (api.get as ReturnType<typeof vi.fn>).mock.calls
      .map((c: unknown[]) => String(c[0]))
      .find((u) => u.startsWith('/currencies/rate'));
    expect(url).toContain('&date=2026-01-01');
  });

  it('re-quotes when the date is edited in-dialog', async () => {
    renderDialog();
    await waitFor(() => expect(rateInput().value).toBe('7.8'));
    fireEvent.change(screen.getByLabelText('时间'), { target: { value: '2025-06-15T12:00' } });
    await waitFor(() => {
      const urls = (api.get as ReturnType<typeof vi.fn>).mock.calls
        .map((c: unknown[]) => String(c[0]))
        .filter((u) => u.startsWith('/currencies/rate'));
      expect(urls[urls.length - 1]).toContain('&date=2025-06-15');
    });
  });

  it('method 1: typing a rate updates the converted amount', async () => {
    renderDialog();
    await waitFor(() => expect(rateInput().value).toBe('7.8'));
    fireEvent.change(rateInput(), { target: { value: '7.5' } });
    expect(rateInput().value).toBe('7.5');
    expect(baseInput().value).toBe('750');
  });

  it('method 2: the 自动获取 button refetches and overrides a manual rate', async () => {
    renderDialog();
    await waitFor(() => expect(rateInput().value).toBe('7.8'));
    fireEvent.change(rateInput(), { target: { value: '7.5' } });
    fireEvent.click(screen.getByRole('button', { name: '自动获取' }));
    await waitFor(() => expect(rateInput().value).toBe('7.8'));
    expect(baseInput().value).toBe('780');
  });

  it('method 3: entering both amounts computes the rate, incl. foreign re-edit', async () => {
    renderDialog();
    await waitFor(() => expect(rateInput().value).toBe('7.8'));
    fireEvent.change(baseInput(), { target: { value: '800' } });
    expect(rateInput().value).toBe('8');
    // editing the foreign side keeps the typed base and recomputes the rate
    fireEvent.change(dualForeignInput(), { target: { value: '200' } });
    expect(rateInput().value).toBe('4');
    expect(baseInput().value).toBe('800');
  });

  it('saves the dual-computed rate and foreign amount in the payload', async () => {
    const onSave = vi.fn();
    renderDialog(onSave);
    await waitFor(() => expect(rateInput().value).toBe('7.8'));
    fireEvent.change(baseInput(), { target: { value: '800' } });
    fireEvent.click(screen.getByRole('button', { name: '保存' }));
    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({
      original_amount: '100',
      currency: 'USD',
      exchange_rate: 8,
    }));
  });

  it('hides the rate block when the txn currency equals the ledger currency', async () => {
    render(<EditTxDialog
      tx={{ ...tx, currency: 'HKD' }}
      {...props}
      onSave={vi.fn()}
    />);
    await waitFor(() => expect(screen.getByLabelText('金额').getAttribute('value')).toBe('100'));
    expect(screen.queryByLabelText('汇率（1 HKD = ? HKD）')).toBeNull();
    expect(screen.queryByRole('button', { name: '自动获取' })).toBeNull();
    expect(screen.queryByLabelText('账本货币金额（HKD）')).toBeNull();
  });
});

/**
 * Transfer editing: the destination account is editable, and a cross-currency
 * transfer (转出账户币种 ≠ 转入账户币种) gets the same three rate input modes
 * against the F→T pair, persisting the exact received amount as to_amount.
 */

const transferTx = {
  ...tx, id: 7, type: 'transfer', currency: 'CNY',
  to_account_id: 5, to_amount: null, to_currency: null,
  exchange_rate: null, base_amount: null, base_currency: 'CNY',
};
const transferProps = {
  ledgers: [{ id: 2, name: 'Daily', currency: 'CNY' }],
  categories: [],
  accounts: [
    { id: 3, name: 'Cash CNY', default_currency: 'CNY' },
    { id: 5, name: 'Bank USD', default_currency: 'USD' },
  ],
  saving: false,
  error: null,
  onClose: () => {},
};

const toRateInput = () => screen.getByLabelText('转入汇率（1 CNY = ? USD）') as HTMLInputElement;
const toAmtInput = () => screen.getByLabelText('转入金额（USD）') as HTMLInputElement;

function renderTransfer(onSave = vi.fn(), txOverride: Record<string, unknown> = {}) {
  render(<EditTxDialog tx={{ ...transferTx, ...txOverride }} {...transferProps} onSave={onSave} />);
  return onSave;
}

describe('EditTxDialog transfer destination', () => {
  it('shows the destination account and auto-fetches the F→T rate', async () => {
    renderTransfer();
    expect((screen.getByLabelText('转入账户') as HTMLSelectElement).value).toBe('5');
    await waitFor(() => expect(toRateInput().value).toBe('7.8'));
    expect(toAmtInput().value).toBe('780');
  });

  it('entering both amounts computes the rate and saves to_amount', async () => {
    const onSave = vi.fn();
    renderTransfer(onSave);
    await waitFor(() => expect(toRateInput().value).toBe('7.8'));
    fireEvent.change(toAmtInput(), { target: { value: '13' } });
    expect(toRateInput().value).toBe('0.13');
    fireEvent.click(screen.getByRole('button', { name: '保存' }));
    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({
      original_amount: '100',
      to_account_id: undefined, // unchanged destination is not re-sent
      to_amount: 13,
    }));
  });

  it('re-opens with the recorded to_amount and re-saves it unchanged', async () => {
    const onSave = vi.fn();
    renderTransfer(onSave, { to_amount: '12.8' });
    await waitFor(() => expect(toRateInput().value).toBe('0.128'));
    expect(toAmtInput().value).toBe('12.8'); // derived preview, not dual mode
    fireEvent.click(screen.getByRole('button', { name: '保存' }));
    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ to_amount: 12.8 }));
  });

  it('hides the transfer rate block when both accounts share a currency', async () => {
    render(
      <EditTxDialog
        tx={{ ...transferTx, to_account_id: 3 }}
        {...transferProps}
        accounts={[{ id: 3, name: 'Cash CNY', default_currency: 'CNY' }]}
        onSave={vi.fn()}
      />,
    );
    await waitFor(() => expect(screen.getByLabelText('金额').getAttribute('value')).toBe('100'));
    expect(screen.queryByLabelText('转入汇率（1 CNY = ? CNY）')).toBeNull();
    expect(screen.queryByRole('button', { name: '自动获取' })).toBeNull();
    expect(screen.queryByLabelText('转入金额（CNY）')).toBeNull();
  });

  it('when the destination currency IS the ledger currency, the F→T rate doubles as exchange_rate', async () => {
    // USD → CNY transfer in a CNY ledger: only the transfer block shows
    const onSave = vi.fn();
    render(
      <EditTxDialog
        tx={{ ...transferTx, account_id: 5, to_account_id: 3, currency: 'USD' }}
        {...transferProps}
        onSave={onSave}
      />,
    );
    await waitFor(() => expect(screen.getByLabelText('转入汇率（1 USD = ? CNY）').getAttribute('value')).toBe('7.8'));
    expect(screen.queryByLabelText('汇率（1 USD = ? CNY）')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '保存' }));
    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({
      exchange_rate: 7.8,
      to_amount: 780,
    }));
  });

  it('after dual entry, switching back to auto saves the displayed (derived) to_amount', async () => {
    // regression: a typed 转入金额 used to survive the mode switch and was
    // saved even though the dialog displayed the derived value
    const onSave = vi.fn();
    renderTransfer(onSave);
    await waitFor(() => expect(toRateInput().value).toBe('7.8'));
    fireEvent.change(toAmtInput(), { target: { value: '13' } });
    expect(toRateInput().value).toBe('0.13');
    fireEvent.click(screen.getByRole('button', { name: '自动获取' }));
    await waitFor(() => expect(toRateInput().value).toBe('7.8'));
    expect(toAmtInput().value).toBe('780');
    fireEvent.click(screen.getByRole('button', { name: '保存' }));
    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ to_amount: 780 }));
  });
});

/**
 * Category options follow the txn type: an expense edit offers expense
 * categories only, a transfer edit offers transfer ones, and a legacy row
 * whose category type mismatches keeps it selectable instead of silently
 * dropping it from the list.
 */

const typedCats = [
  { id: 11, name: '饮食', type: 'expense' },
  { id: 12, name: '交通', type: 'expense' },
  { id: 21, name: '工资', type: 'income' },
  { id: 31, name: '转账', type: 'transfer' },
];

const catOptions = () => Array.from((screen.getByLabelText('分类') as HTMLSelectElement).options)
  .map(o => ({ value: o.value, label: o.textContent }));

describe('EditTxDialog category options follow the txn type', () => {
  // flush the /currencies/ + attachments fetches' state updates
  const flush = async () => { await act(async () => {}); };

  it('offers only expense categories for an expense txn', async () => {
    render(<EditTxDialog tx={tx} {...props} categories={typedCats} onSave={vi.fn()} />);
    await flush();
    expect(catOptions()).toEqual([
      { value: '', label: '-- 无分类 --' },
      { value: '11', label: '饮食' },
      { value: '12', label: '交通' },
    ]);
  });

  it('offers only transfer categories for a transfer txn', async () => {
    render(<EditTxDialog tx={transferTx} {...transferProps} categories={typedCats} onSave={vi.fn()} />);
    await flush();
    expect(catOptions()).toEqual([
      { value: '', label: '-- 无分类 --' },
      { value: '31', label: '转账' },
    ]);
  });

  it('keeps the txn current category selectable when its type mismatches (legacy row)', async () => {
    render(<EditTxDialog tx={{ ...tx, category_id: 21 }} {...props} categories={typedCats} onSave={vi.fn()} />);
    await flush();
    const sel = screen.getByLabelText('分类') as HTMLSelectElement;
    expect(catOptions().map(o => o.value)).toEqual(['', '11', '12', '21']);
    expect(sel.value).toBe('21');
  });
});

describe('AddTxDialog category options follow the picked type', () => {
  const addProps = {
    accounts: [{ id: 3, name: 'Cash' }],
    categories: typedCats,
    ledgers: [{ id: 2, name: 'Daily', currency: 'HKD' }],
    saving: false,
    error: null as string | null,
    onClose: () => {},
  };

  it('filters to expense by default and resets the pick when the type switches', async () => {
    const onSave = vi.fn();
    render(<AddTxDialog {...addProps} onSave={onSave} />);
    await act(async () => {}); // flush the /currencies/ fetch's state update
    const catSel = () => screen.getByLabelText('分类') as HTMLSelectElement;
    expect(Array.from(catSel().options).map(o => o.textContent)).toEqual(['--', '饮食', '交通']);

    fireEvent.change(catSel(), { target: { value: '11' } });
    fireEvent.change(screen.getByLabelText('类型'), { target: { value: 'income' } });
    // switched to income: income categories only, and the expense pick is gone
    expect(Array.from(catSel().options).map(o => o.textContent)).toEqual(['--', '工资']);
    expect(catSel().value).toBe('');

    // the stale expense pick must not leak into the submit payload
    fireEvent.change(screen.getByLabelText('金额（HKD）'), { target: { value: '5' } });
    fireEvent.change(screen.getByLabelText('账户'), { target: { value: '3' } });
    fireEvent.click(screen.getByRole('button', { name: '保存' }));
    const body = onSave.mock.calls[0][0] as Record<string, unknown>;
    expect(body.type).toBe('income');
    expect(body.category_id).toBeUndefined();
  });
});

/**
 * AddTxDialog cross-currency rate block (ported from the edit dialog via the
 * shared useRateInput/RateFields): auto-fetch on a foreign currency, manual
 * rate, dual-currency compute — and the payload carries exchange_rate.
 */

describe('AddTxDialog rate block (cross-currency)', () => {
  const addProps = {
    accounts: [{ id: 3, name: 'Cash' }],
    categories: [],
    ledgers: [{ id: 2, name: 'Daily', currency: 'HKD' }],
    saving: false,
    error: null as string | null,
    onClose: () => {},
  };
  const rateEl = () => screen.getByLabelText('汇率（1 USD = ? HKD）') as HTMLInputElement;
  const baseEl = () => screen.getByLabelText('账本货币金额（HKD）') as HTMLInputElement;

  const pickForeign = async () => {
    await act(async () => {}); // flush the /currencies/ fetch's state update
    fireEvent.change(screen.getByLabelText('货币'), { target: { value: 'USD' } });
    await waitFor(() => expect(rateEl().value).toBe('7.8'));
    fireEvent.change(screen.getByLabelText('金额（USD）'), { target: { value: '100' } });
    fireEvent.change(screen.getByLabelText('账户'), { target: { value: '3' } });
  };

  it('shows no rate block while the currency equals the ledger currency', async () => {
    render(<AddTxDialog {...addProps} onSave={vi.fn()} />);
    await act(async () => {});
    expect(screen.queryByRole('button', { name: '自动获取' })).toBeNull();
    expect(screen.queryByLabelText('账本货币金额（HKD）')).toBeNull();
  });

  it('auto-fetches the rate on a foreign currency and previews the converted amount', async () => {
    render(<AddTxDialog {...addProps} onSave={vi.fn()} />);
    await pickForeign();
    expect(baseEl().value).toBe('780');
  });

  it('manual rate typing and dual-currency compute both reach the payload', async () => {
    const onSave = vi.fn();
    render(<AddTxDialog {...addProps} onSave={onSave} />);
    await pickForeign();
    // method 2: manual rate wins over the fetched one
    fireEvent.change(rateEl(), { target: { value: '7.5' } });
    fireEvent.click(screen.getByRole('button', { name: '保存' }));
    expect(onSave).toHaveBeenLastCalledWith(expect.objectContaining({ currency: 'USD', exchange_rate: 7.5 }));
    // method 3: both amounts → rate = 800 / 100
    fireEvent.change(baseEl(), { target: { value: '800' } });
    expect(rateEl().value).toBe('8');
    fireEvent.click(screen.getByRole('button', { name: '保存' }));
    expect(onSave).toHaveBeenLastCalledWith(expect.objectContaining({ currency: 'USD', exchange_rate: 8 }));
  });

  it('same-currency save carries no exchange_rate', async () => {
    const onSave = vi.fn();
    render(<AddTxDialog {...addProps} onSave={onSave} />);
    await act(async () => {});
    fireEvent.change(screen.getByLabelText('金额（HKD）'), { target: { value: '5' } });
    fireEvent.change(screen.getByLabelText('账户'), { target: { value: '3' } });
    fireEvent.click(screen.getByRole('button', { name: '保存' }));
    const body = onSave.mock.calls[0][0] as Record<string, unknown>;
    expect(body.currency).toBe('HKD');
    expect(body.exchange_rate).toBeUndefined();
  });
});

describe('EditTxDialog receipt attachment viewer', () => {
  it('opens the in-app lightbox on thumbnail tap — never window.open (bare image tab)', async () => {
    const openSpy = vi.spyOn(window, 'open').mockImplementation(() => null);
    (api.get as ReturnType<typeof vi.fn>).mockImplementation(async (url: string) => {
      if (url === '/currencies/') return [{ code: 'HKD' }, { code: 'USD' }];
      if (url.includes('/attachments')) return [{ id: 7, storage_key: 'abc123.jpeg' }];
      throw new Error(`unexpected GET ${url}`);
    });
    renderDialog();
    const thumb = await waitFor(() => screen.getByTitle('点击查看原图'));
    fireEvent.click(thumb);
    // the shared lightbox mounts (portaled to body)
    expect(screen.getByAltText('票据大图')).toBeTruthy();
    expect(screen.getByLabelText('下载图片')).toBeTruthy();
    expect(openSpy).not.toHaveBeenCalled();
    openSpy.mockRestore();
  });
});

describe('AddTxDialog default ledger follows the account currency', () => {
  const multi = [
    { id: 2, name: '日常', currency: 'HKD' },
    { id: 5, name: '港币备用', currency: 'HKD' },
    { id: 7, name: '人民币', currency: 'CNY' },
  ];

  it('picks the newest ledger matching the account currency (case-folded; id order = creation order)', async () => {
    render(<AddTxDialog accounts={[{ id: 3, name: 'Cash' }]} categories={[]}
      ledgers={[...multi, { id: 9, name: '残行', currency: undefined as unknown as string }]}
      defaultAccountId="3" defaultCurrency="hkd"
      saving={false} error={null} onSave={vi.fn()} onClose={() => {}} />);
    await act(async () => {});
    expect((screen.getByLabelText('账本') as HTMLSelectElement).value).toBe('5');
    // the currency field normalizes the prop — a lowercase 'hkd' must not
    // case-mismatch the ledger's 'HKD' and open the FX rate block
    expect((screen.getByLabelText('货币') as HTMLSelectElement).value).toBe('HKD');
  });

  it('falls back to the first ledger when no ledger shares the account currency', async () => {
    render(<AddTxDialog accounts={[{ id: 3, name: 'Cash' }]} categories={[]}
      ledgers={multi} defaultAccountId="3" defaultCurrency="USD"
      saving={false} error={null} onSave={vi.fn()} onClose={() => {}} />);
    await act(async () => {});
    expect((screen.getByLabelText('账本') as HTMLSelectElement).value).toBe('2');
  });

  it('fills the default once a late ledger list lands, and follows a late account currency until the user picks', async () => {
    const props = (ls: typeof multi, cur?: string) => (
      <AddTxDialog accounts={[{ id: 3, name: 'Cash' }]} categories={[]}
        ledgers={ls} defaultAccountId="3" defaultCurrency={cur}
        saving={false} error={null} onSave={vi.fn()} onClose={() => {}} />
    );
    const { rerender } = render(props([], undefined));
    // list arrives after mount → the account-currency default fills in
    rerender(props(multi, 'HKD'));
    await act(async () => {});
    expect((screen.getByLabelText('账本') as HTMLSelectElement).value).toBe('5');

    // list landed before the account's currency did → both defaults still follow it
    rerender(props([], undefined));
    rerender(props(multi, undefined));
    await act(async () => {});
    expect((screen.getByLabelText('账本') as HTMLSelectElement).value).toBe('2');
    expect((screen.getByLabelText('货币') as HTMLSelectElement).value).toBe('HKD');
    rerender(props(multi, 'CNY'));
    await act(async () => {});
    expect((screen.getByLabelText('账本') as HTMLSelectElement).value).toBe('7');
    // the currency field follows too — a stale HKD would reopen the
    // cross-currency rate block on a same-currency record
    expect((screen.getByLabelText('货币') as HTMLSelectElement).value).toBe('CNY');

    // user picks survive later re-renders
    fireEvent.change(screen.getByLabelText('账本'), { target: { value: '2' } });
    fireEvent.change(screen.getByLabelText('货币'), { target: { value: 'USD' } });
    rerender(props(multi, 'CNY'));
    expect((screen.getByLabelText('账本') as HTMLSelectElement).value).toBe('2');
    expect((screen.getByLabelText('货币') as HTMLSelectElement).value).toBe('USD');
  });

  it('keeps the first-ledger default while the account query is still in flight', async () => {
    render(<AddTxDialog accounts={[{ id: 3, name: 'Cash' }]} categories={[]}
      ledgers={multi} saving={false} error={null} onSave={vi.fn()} onClose={() => {}} />);
    await act(async () => {});
    expect((screen.getByLabelText('账本') as HTMLSelectElement).value).toBe('2');
  });
});
