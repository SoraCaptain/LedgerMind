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
