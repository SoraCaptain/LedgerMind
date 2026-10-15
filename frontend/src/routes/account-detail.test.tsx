/// <reference types="vitest/globals" />
import { act, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AccountDetail } from './account-detail';
import { setLang } from '../lib/i18n';

/**
 * Regression: the account-detail transaction table used auto layout, so
 * switching the UI language (金额↔Amount, 转出 →↔transfer → …) reflowed
 * every column. jsdom has no layout engine — we lock the mechanism: fixed
 * layout + declared colgroup widths surviving a language switch that
 * provably re-renders the table.
 */

vi.mock('../lib/api', () => ({
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), del: vi.fn() },
  parseApiError: (e: unknown) => String(e),
}));

import { api } from '../lib/api';

function renderPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={['/accounts/1']}>
        <Routes>
          <Route path="/accounts/:id" element={<AccountDetail />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const colWidths = () =>
  Array.from(document.querySelectorAll('table colgroup col')).map((c) => c.className);

beforeEach(() => {
  vi.clearAllMocks();
  (api.get as ReturnType<typeof vi.fn>).mockImplementation(async (url: string) => {
    if (url === '/accounts/1') {
      return { id: 1, name: 'Alipay', type: 'alipay', default_currency: 'HKD', number: null, off_book: false };
    }
    if (url === '/accounts/1/summary') {
      return { currency: 'HKD', total_income: 50, total_expense: 350 };
    }
    if (url === '/accounts/') return [{ id: 1, name: 'Alipay', default_currency: 'HKD' }];
    if (url === '/reports/balance') return [];
    if (url.startsWith('/transactions/')) {
      return [
        // TWD-ledger txn on an HKD account — the old client-side sum would
        // label totals with this row's base_currency (TWD)
        { id: 10, type: 'expense', account_id: 1, original_amount: 30, currency: 'HKD', base_amount: 123, base_currency: 'TWD', category_id: null, title: '午餐', txn_date: '2026-10-14T02:00:00', created_at: '2026-10-14T02:00:00' },
      ];
    }
    if (url === '/categories/') return [];
    if (url === '/ledgers/') return [{ id: 1, name: 'Daily', currency: 'HKD' }];
    throw new Error(`unexpected GET ${url}`);
  });
});

afterEach(() => act(() => setLang('zh')));

describe('AccountDetail table layout stability', () => {
  it('declares fixed column widths that survive a language switch', async () => {
    renderPage();
    await screen.findAllByText('午餐');

    const table = document.querySelector('table') as HTMLElement;
    const ths = () => Array.from(table.querySelectorAll('thead th')).map((th) => th.textContent);
    expect(ths()[2]).toBe('金额');
    expect(table.className).toContain('table-fixed');
    expect(colWidths()).toEqual(['w-14', 'w-[13%]', 'w-[13%]', 'w-[13%]', 'w-[12%]', 'w-[22%]', 'w-[17%]', 'w-10']);

    const before = colWidths();
    act(() => setLang('en'));
    expect(ths()[2]).toBe('Amount'); // re-rendered under the new language
    expect(colWidths()).toEqual(before); // declared layout untouched
  });
});

describe('AccountDetail summary cards', () => {
  /** Regression: totals were summed client-side from base_amount (ledger
   * currency) and labeled with the first row's base_currency — an HKD account
   * with TWD-ledger txns showed TWD totals. They now come from
   * /accounts/:id/summary in the account's own currency. */
  it('shows income/expense totals in the account currency from the summary endpoint', async () => {
    renderPage();
    await screen.findAllByText('午餐');

    const totalInCard = screen.getByText(/总收入/).closest('div')!;
    expect(totalInCard).toHaveTextContent('(HKD)');
    expect(totalInCard).toHaveTextContent('50.00 HKD');
    const totalOutCard = screen.getByText(/总支出/).closest('div')!;
    expect(totalOutCard).toHaveTextContent('(HKD)');
    expect(totalOutCard).toHaveTextContent('350.00 HKD');
  });
});
