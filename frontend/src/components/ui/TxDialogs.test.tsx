/// <reference types="vitest/globals" />
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { vi } from 'vitest';
import { EditTxDialog } from './TxDialogs';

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
