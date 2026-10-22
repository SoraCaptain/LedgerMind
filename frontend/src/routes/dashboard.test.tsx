/// <reference types="vitest/globals" />
import { act, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { InfoTable } from './dashboard';
import { setLang } from '../lib/i18n';

/**
 * InfoTable powers the dashboard's balances/recent tables. Regression: with
 * auto layout, switching the UI language (账户↔Account, 余额↔Balance …)
 * reflowed every column. With colWidths the table is fixed-layout with a
 * declared colgroup; without it the legacy auto layout must stay untouched.
 */

const colWidths = () =>
  Array.from(document.querySelectorAll('table colgroup col')).map((c) => c.className);

afterEach(() => act(() => setLang('zh')));

describe('InfoTable layout stability', () => {
  it('renders a fixed-layout table with the declared colgroup', () => {
    render(
      <InfoTable
        columns={['a', 'b']}
        colWidths={['w-10', '']}
        rows={[['x', 'y']]}
      />,
    );
    const table = document.querySelector('table') as HTMLElement;
    expect(table.className).toContain('table-fixed');
    expect(colWidths()).toEqual(['w-10', '']);
  });

  it('colgroup mirrors the colWidths prop in order', () => {
    const { unmount } = render(
      <InfoTable
        columns={['a', 'b', 'c']}
        colWidths={['w-10', '', 'w-32']}
        rows={[['x', 'y', 'z']]}
      />,
    );
    expect(colWidths()).toEqual(['w-10', '', 'w-32']);
    unmount();

    render(
      <InfoTable
        columns={['a', 'b']}
        colWidths={['', 'w-28']}
        rows={[['x', 'y']]}
      />,
    );
    expect(colWidths()).toEqual(['', 'w-28']);
    // language-independence is structural here — the colgroup derives from
    // the colWidths prop, never from translated text; the useT subscription
    // that re-renders on toggle is proven in the per-page sibling tests.
  });

  it('stays auto-layout when no colWidths are declared', () => {
    render(<InfoTable columns={['a']} rows={[['x']]} />);
    const table = document.querySelector('table') as HTMLElement;
    expect(table.className).not.toContain('table-fixed');
    expect(document.querySelector('colgroup')).toBeNull();
  });
});

/* ── Dashboard component: recent-txns type cell ─────────────────────────── */

vi.mock('../lib/api', () => ({ api: { get: vi.fn() } }));
import { api } from '../lib/api';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { Dashboard } from './dashboard';

describe('Dashboard recent transactions', () => {
  // Regression: the desktop type cell rendered the raw enum ("expense"),
  // inconsistent with the mobile TypeBadge and the transactions page.
  beforeEach(() => {
    vi.clearAllMocks();
    (api.get as ReturnType<typeof vi.fn>).mockImplementation(async (url: string) => {
      if (url.startsWith('/transactions/')) {
        return [
          { id: 7, type: 'expense', original_amount: 30, currency: 'HKD', base_amount: 30, base_currency: 'HKD', txn_date: '2026-10-14T02:00:00' },
        ];
      }
      if (url === '/reports/balance') return [];
      if (url === '/metrics/jetson') return {};
      if (url === '/reports/summary') return { groups: [] };
      throw new Error(`unexpected GET ${url}`);
    });
  });

  it('renders the txn type translated on both desktop cell and mobile badge', async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <Dashboard />
      </QueryClientProvider>,
    );
    // desktop table cell + mobile TypeBadge both carry the zh label
    expect(await screen.findAllByText('支出')).toHaveLength(2);
    expect(screen.queryByText('expense')).toBeNull();
  });

  it('renders proxy types translated on both desktop cell and mobile badge', async () => {
    (api.get as ReturnType<typeof vi.fn>).mockImplementation(async (url: string) => {
      if (url.startsWith('/transactions/')) {
        return [
          { id: 8, type: 'proxy_out', original_amount: 100, currency: 'HKD', base_amount: 100, base_currency: 'HKD', txn_date: '2026-10-14T02:00:00' },
          { id: 9, type: 'proxy_in', original_amount: 105, currency: 'HKD', base_amount: 105, base_currency: 'HKD', txn_date: '2026-10-15T02:00:00' },
        ];
      }
      if (url === '/reports/balance') return [];
      if (url === '/metrics/jetson') return {};
      if (url === '/reports/summary') return { groups: [] };
      throw new Error(`unexpected GET ${url}`);
    });
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <Dashboard />
      </QueryClientProvider>,
    );
    expect(await screen.findAllByText('代购垫付')).toHaveLength(2);
    expect(screen.getAllByText('代购回款')).toHaveLength(2);
    expect(screen.queryByText('proxy_out')).toBeNull();
    expect(screen.queryByText('proxy_in')).toBeNull();
  });
});
