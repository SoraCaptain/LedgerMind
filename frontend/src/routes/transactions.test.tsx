/// <reference types="vitest/globals" />
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { Transactions } from './transactions';
import { setLang } from '../lib/i18n';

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
    const typeSelect = screen.getAllByLabelText('类型')[0] as HTMLSelectElement;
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

  it('offers Refund as a filter value and sends tx_type=refund', async () => {
    renderPage();
    const typeSelect = screen.getAllByLabelText('类型')[0] as HTMLSelectElement;
    const refundOpt = Array.from(typeSelect.options).find(o => o.value === 'refund');
    expect(refundOpt?.textContent).toBe('退款');
    fireEvent.change(typeSelect, { target: { value: 'refund' } });
    await waitFor(() => {
      expect(txUrls().some(u => u.includes('tx_type=refund'))).toBe(true);
    });
  });

  it('offers both proxy types as filter values and sends tx_type=proxy_out', async () => {
    renderPage();
    const typeSelect = screen.getAllByLabelText('类型')[0] as HTMLSelectElement;
    const outOpt = Array.from(typeSelect.options).find(o => o.value === 'proxy_out');
    const inOpt = Array.from(typeSelect.options).find(o => o.value === 'proxy_in');
    expect(outOpt?.textContent).toBe('代购垫付');
    expect(inOpt?.textContent).toBe('代购回款');
    fireEvent.change(typeSelect, { target: { value: 'proxy_out' } });
    await waitFor(() => {
      expect(txUrls().some(u => u.includes('tx_type=proxy_out'))).toBe(true);
    });
  });
});

describe('Refund row rendering', () => {
  it('shows the ↩ original link; clicking fetches the original txn', async () => {
    (api.get as ReturnType<typeof vi.fn>).mockImplementation(async (url: string) => {
      if (url.startsWith('/transactions/')) {
        if (url.endsWith('/attachments')) return [];
        if (url.includes('?')) {
          return [{
            id: 31, type: 'refund', refunded_txn_id: 12, original_amount: 97,
            currency: 'HKD', base_amount: 97, base_currency: 'HKD', account_id: 1,
            title: 'Amazon 订单', txn_date: '2026-04-02T10:00:00Z', created_at: '2026-04-02T10:00:00Z',
          }];
        }
        return { id: 12, type: 'expense', original_amount: 100, currency: 'HKD', title: 'Amazon 订单' };
      }
      if (url === '/accounts/' || url === '/categories/') return [];
      if (url === '/ledgers/') return [{ id: 1, name: 'Daily', currency: 'HKD' }];
      if (url === '/currencies/') return [{ code: 'HKD' }];
      throw new Error(`unexpected GET ${url}`);
    });
    renderPage();

    const link = await screen.findByTitle('打开原支出');
    expect(link.textContent).toBe('↩ #12');
    fireEvent.click(link);
    await waitFor(() => {
      expect(txUrls().some(u => u.endsWith('/transactions/12'))).toBe(true);
    });
    // absorb the dialog's async mount (currencies fetch etc.) inside the test
    await screen.findByText('编辑交易');
  });

  it('day summary skips refunds: a 100 expense + 97 refund day shows gross expense, no income', async () => {
    (api.get as ReturnType<typeof vi.fn>).mockImplementation(async (url: string) => {
      if (url.startsWith('/transactions/') && url.includes('?')) {
        return [
          { id: 41, type: 'expense', original_amount: 100, currency: 'HKD', base_amount: 100, base_currency: 'HKD', account_id: 1, title: '原支出', txn_date: '2026-03-05T10:00:00Z', created_at: '2026-03-05T10:00:00Z' },
          { id: 42, type: 'refund', refunded_txn_id: 41, original_amount: 97, currency: 'HKD', base_amount: 97, base_currency: 'HKD', account_id: 1, title: '原支出', txn_date: '2026-03-05T12:00:00Z', created_at: '2026-03-05T12:00:00Z' },
        ];
      }
      if (url.startsWith('/transactions/')) return { id: 41, type: 'expense' };
      if (url === '/accounts/' || url === '/categories/') return [];
      if (url === '/ledgers/') return [{ id: 1, name: 'Daily', currency: 'HKD' }];
      if (url === '/currencies/') return [{ code: 'HKD' }];
      throw new Error(`unexpected GET ${url}`);
    });
    renderPage();

    // DOM order: the day-group header row precedes its body rows
    const header = (await screen.findAllByText(/2026-03-05/))[0];
    const headerText = header.closest('tr')?.textContent ?? header.textContent ?? '';
    // gross expense of the day — the refund neither nets it (3) nor sums (197)
    expect(headerText).toContain('支出 100.00');
    expect(headerText).not.toContain('收入');
    // the refund row itself renders with its original link
    expect(await screen.findByTitle('打开原支出')).toBeTruthy();
  });
});

describe('Proxy row rendering', () => {
  it('shows the ↩ advance link on a proxy_in; clicking fetches the original advance', async () => {
    (api.get as ReturnType<typeof vi.fn>).mockImplementation(async (url: string) => {
      if (url.startsWith('/transactions/')) {
        if (url.endsWith('/attachments')) return [];
        if (url.includes('?')) {
          return [{
            id: 51, type: 'proxy_in', proxy_txn_id: 12, original_amount: 105,
            currency: 'HKD', base_amount: 105, base_currency: 'HKD', account_id: 1,
            title: '奶茶代购回款', txn_date: '2026-04-10T10:00:00Z', created_at: '2026-04-10T10:00:00Z',
          }];
        }
        return { id: 12, type: 'proxy_out', original_amount: 100, currency: 'HKD', title: '奶茶代购' };
      }
      if (url === '/accounts/' || url === '/categories/') return [];
      if (url === '/ledgers/') return [{ id: 1, name: 'Daily', currency: 'HKD' }];
      if (url === '/currencies/') return [{ code: 'HKD' }];
      throw new Error(`unexpected GET ${url}`);
    });
    renderPage();

    const link = await screen.findByTitle('打开原垫付');
    expect(link.textContent).toBe('↩ #12');
    fireEvent.click(link);
    await waitFor(() => {
      expect(txUrls().some(u => u.endsWith('/transactions/12'))).toBe(true);
    });
    await screen.findByText('编辑交易');
  });

  it('day summary skips proxy legs: advance + repayment day shows only the real expense; closed advance carries the 认赔 marker', async () => {
    (api.get as ReturnType<typeof vi.fn>).mockImplementation(async (url: string) => {
      if (url.startsWith('/transactions/') && url.includes('?')) {
        return [
          { id: 61, type: 'proxy_out', proxy_closed: true, original_amount: 100, currency: 'HKD', base_amount: 100, base_currency: 'HKD', account_id: 1, title: '球鞋代购', txn_date: '2026-03-05T10:00:00Z', created_at: '2026-03-05T10:00:00Z' },
          { id: 62, type: 'proxy_in', proxy_txn_id: 61, original_amount: 60, currency: 'HKD', base_amount: 60, base_currency: 'HKD', account_id: 1, title: '球鞋代购回款', txn_date: '2026-03-05T12:00:00Z', created_at: '2026-03-05T12:00:00Z' },
          { id: 63, type: 'expense', original_amount: 50, currency: 'HKD', base_amount: 50, base_currency: 'HKD', account_id: 1, title: '午餐', txn_date: '2026-03-05T13:00:00Z', created_at: '2026-03-05T13:00:00Z' },
        ];
      }
      if (url.startsWith('/transactions/')) return { id: 61, type: 'proxy_out' };
      if (url === '/accounts/' || url === '/categories/') return [];
      if (url === '/ledgers/') return [{ id: 1, name: 'Daily', currency: 'HKD' }];
      if (url === '/currencies/') return [{ code: 'HKD' }];
      throw new Error(`unexpected GET ${url}`);
    });
    renderPage();

    const header = (await screen.findAllByText(/2026-03-05/))[0];
    const headerText = header.closest('tr')?.textContent ?? header.textContent ?? '';
    // daySummary counts gross income/expense rows only — proxy legs are gross-
    // excluded types (their surplus/shortfall are derived stats, not rows)
    expect(headerText).toContain('支出 50.00');
    expect(headerText).not.toContain('收入');
    // the closed (认赔) advance carries the write-off marker (desktop only:
    // this file mocks MobileRow to null, so exactly one instance renders)
    expect(screen.getAllByText('认赔')).toHaveLength(1);
    // the repayment row renders its advance link
    expect(screen.getByTitle('打开原垫付').textContent).toBe('↩ #61');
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
    await waitFor(() => expect((screen.getByLabelText('货币') as HTMLSelectElement).value).toBe('HKD'));
    expect(screen.queryByRole('button', { name: '自动获取' })).toBeNull();
    fireEvent.change(screen.getByLabelText('货币'), { target: { value: 'USD' } });
    await waitFor(() => expect((screen.getByLabelText('汇率（1 USD = ? HKD）') as HTMLInputElement).value).toBe('7.8'));
  };

  it('auto-fetches on a foreign currency and posts the rate as exchange_rate', async () => {
    renderPage();
    await goForeign();
    fireEvent.change(screen.getByLabelText('金额'), { target: { value: '100' } });
    expect((screen.getByLabelText('账本货币金额（HKD）') as HTMLInputElement).value).toBe('780');
    fireEvent.change(screen.getByLabelText('账户'), { target: { value: '5' } });
    fireEvent.click(screen.getByRole('button', { name: '记录' }));
    await waitFor(() => expect(posts().length).toBeGreaterThan(0));
    expect(posts()[0][1]).toMatchObject({ currency: 'USD', original_amount: '100', exchange_rate: 7.8 });
  });

  it('dual amounts compute the rate; the payload carries the computed value', async () => {
    renderPage();
    await goForeign();
    fireEvent.change(screen.getByLabelText('金额'), { target: { value: '100' } });
    fireEvent.change(screen.getByLabelText('账本货币金额（HKD）'), { target: { value: '800' } });
    expect((screen.getByLabelText('汇率（1 USD = ? HKD）') as HTMLInputElement).value).toBe('8');
    fireEvent.change(screen.getByLabelText('账户'), { target: { value: '5' } });
    fireEvent.click(screen.getByRole('button', { name: '记录' }));
    await waitFor(() => expect(posts().length).toBeGreaterThan(0));
    expect(posts()[posts().length - 1][1]).toMatchObject({ exchange_rate: 8 });
  });

  it('quotes a backdated entry at its own day rate (date param on the fetch)', async () => {
    renderPage();
    await waitFor(() => expect((screen.getByLabelText('货币') as HTMLSelectElement).value).toBe('HKD'));
    fireEvent.change(screen.getByLabelText('日期'), { target: { value: '2024-03-01' } });
    fireEvent.change(screen.getByLabelText('货币'), { target: { value: 'USD' } });
    await waitFor(() => {
      const urls = (api.get as ReturnType<typeof vi.fn>).mock.calls.map((c: unknown[]) => String(c[0]));
      expect(urls.some(u => u.startsWith('/currencies/rate') && u.includes('date=2024-03-01'))).toBe(true);
    });
  });
});

describe('Transactions table layout stability', () => {
  // language-toggle reflow regression: fixed layout + declared colgroup
  afterEach(() => act(() => setLang('zh')));

  it('declares fixed column widths that survive a language switch', async () => {
    renderPage();
    const table = document.querySelector('table') as HTMLElement;
    const ths = () => Array.from(table.querySelectorAll('thead th')).map((th) => th.textContent);
    await waitFor(() => expect(ths()[0]).toBe('类型')); // zh headers rendered

    expect(table.className).toContain('table-fixed');
    const widths = () => Array.from(table.querySelectorAll('colgroup col')).map((c) => c.className);
    expect(widths()).toHaveLength(11);

    const before = widths();
    act(() => setLang('en'));
    expect(ths()[0]).toBe('Type'); // table re-rendered under the new language
    expect(widths()).toEqual(before); // declared layout untouched
  });
});
