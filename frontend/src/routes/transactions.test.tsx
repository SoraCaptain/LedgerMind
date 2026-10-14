/// <reference types="vitest/globals" />
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { Transactions } from './transactions';

/**
 * Regression: the Type filter sent `?type=expense`, but the REST list
 * endpoint reads `tx_type` — FastAPI silently drops unknown query params,
 * so the filter never narrowed the list. The request must carry tx_type.
 */

vi.mock('../lib/api', () => ({
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), del: vi.fn() },
  parseApiError: (e: unknown) => String(e),
}));
vi.mock('./dashboard', () => ({
  MobileRow: () => null,
  TypeBadge: ({ type }: { type: string }) => <span>{type}</span>,
}));

import { api } from '../lib/api';

const txUrls = () =>
  (api.get as ReturnType<typeof vi.fn>)
    .mock.calls.map((c: unknown[]) => String(c[0]))
    .filter(u => u.startsWith('/transactions/'));

function renderPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <Transactions />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  (api.get as ReturnType<typeof vi.fn>).mockImplementation(async (url: string) => {
    if (url.startsWith('/transactions/')) return [];
    if (url === '/accounts/') return [{ id: 5, name: 'Cash' }];
    if (url === '/categories/') return [];
    if (url === '/ledgers/') return [{ id: 1, name: 'Daily', currency: 'HKD' }];
    if (url === '/currencies/') return [{ code: 'HKD' }, { code: 'USD' }];
    if (url.startsWith('/currencies/rate')) return { rate: 7.8 };
    throw new Error(`unexpected GET ${url}`);
  });
});

describe('Transactions type filter', () => {
  it('sends the selected type as tx_type, never as a bare type param', async () => {
    renderPage();
    // three "Type" selects exist (desktop filter, mobile filter, add form);
    // the desktop filter bar is the first in DOM order
    const typeSelect = screen.getAllByLabelText('Type')[0] as HTMLSelectElement;
    fireEvent.change(typeSelect, { target: { value: 'income' } });

    await waitFor(() => {
      expect(txUrls().some(u => u.includes('tx_type=income'))).toBe(true);
    });
    expect(txUrls().every(u => !/(^|[?&])type=/.test(u))).toBe(true);
  });

  it('omits the param entirely when Type is All', async () => {
    renderPage();
    await waitFor(() => {
      expect(txUrls().length).toBeGreaterThan(0);
    });
    expect(txUrls().every(u => !/(^|[?&])tx_type=/.test(u))).toBe(true);
  });
});

/**
 * Regression: the inline add-transaction form had no cross-currency support —
 * a currency ≠ ledger currency silently left the rate to the backend. The
 * form now carries the edit dialog's three rate modes via the shared
 * useRateInput/RateFields and posts exchange_rate itself.
 */

describe('Add-transaction form cross-currency rate', () => {
  const posts = () => (api.post as ReturnType<typeof vi.fn>).mock.calls as unknown[][];

  const goForeign = async () => {
    // defaults: ledger + form currency both HKD → no rate block
    await waitFor(() => expect((screen.getByLabelText('Currency') as HTMLSelectElement).value).toBe('HKD'));
    expect(screen.queryByRole('button', { name: '自动获取' })).toBeNull();
    fireEvent.change(screen.getByLabelText('Currency'), { target: { value: 'USD' } });
    await waitFor(() => expect((screen.getByLabelText('汇率（1 USD = ? HKD）') as HTMLInputElement).value).toBe('7.8'));
  };

  it('auto-fetches on a foreign currency and posts the rate as exchange_rate', async () => {
    renderPage();
    await goForeign();
    fireEvent.change(screen.getByLabelText('Amount'), { target: { value: '100' } });
    expect((screen.getByLabelText('账本货币金额（HKD）') as HTMLInputElement).value).toBe('780');
    fireEvent.change(screen.getByLabelText('Account'), { target: { value: '5' } });
    fireEvent.click(screen.getByRole('button', { name: 'Record' }));
    await waitFor(() => expect(posts().length).toBeGreaterThan(0));
    expect(posts()[0][1]).toMatchObject({ currency: 'USD', original_amount: '100', exchange_rate: 7.8 });
  });

  it('dual amounts compute the rate; the payload carries the computed value', async () => {
    renderPage();
    await goForeign();
    fireEvent.change(screen.getByLabelText('Amount'), { target: { value: '100' } });
    fireEvent.change(screen.getByLabelText('账本货币金额（HKD）'), { target: { value: '800' } });
    expect((screen.getByLabelText('汇率（1 USD = ? HKD）') as HTMLInputElement).value).toBe('8');
    fireEvent.change(screen.getByLabelText('Account'), { target: { value: '5' } });
    fireEvent.click(screen.getByRole('button', { name: 'Record' }));
    await waitFor(() => expect(posts().length).toBeGreaterThan(0));
    expect(posts()[posts().length - 1][1]).toMatchObject({ exchange_rate: 8 });
  });

  it('quotes a backdated entry at its own day rate (date param on the fetch)', async () => {
    renderPage();
    await waitFor(() => expect((screen.getByLabelText('Currency') as HTMLSelectElement).value).toBe('HKD'));
    fireEvent.change(screen.getByLabelText('Date'), { target: { value: '2024-03-01' } });
    fireEvent.change(screen.getByLabelText('Currency'), { target: { value: 'USD' } });
    await waitFor(() => {
      const urls = (api.get as ReturnType<typeof vi.fn>).mock.calls.map((c: unknown[]) => String(c[0]));
      expect(urls.some(u => u.startsWith('/currencies/rate') && u.includes('date=2024-03-01'))).toBe(true);
    });
  });
});
