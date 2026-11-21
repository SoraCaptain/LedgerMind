/// <reference types="vitest/globals" />
import { act, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { Accounts } from './accounts';
import { setLang } from '../lib/i18n';

/**
 * Regression: the accounts table used auto layout, so switching the UI
 * language changed header/badge text widths (名称↔Name, 表外↔Off-book) and
 * the browser reflowed every column — the whole list visibly shifted.
 * The fix is structural (table-fixed + declared colgroup widths); jsdom has
 * no layout engine, so we lock the mechanism: fixed layout, a colgroup whose
 * declared widths survive a language switch that provably re-renders the
 * table (headers translate).
 */

vi.mock('../lib/api', () => ({
  api: {
    get: vi.fn(),
    post: vi.fn(),
    del: vi.fn(),
  },
  parseApiError: (e: unknown) => String(e),
}));

import { api } from '../lib/api';

function renderPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <Accounts />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const colWidths = () =>
  Array.from(document.querySelectorAll('table colgroup col')).map((c) => c.className);

beforeEach(() => {
  vi.clearAllMocks();
  // desktop layout (the table under test is md:block); jsdom's matchMedia
  // always reports matches:false but stub defensively for useIsMobile
  vi.stubGlobal('matchMedia', vi.fn().mockReturnValue({
    matches: false,
    addEventListener: () => {},
    removeEventListener: () => {},
  }));
  (api.get as ReturnType<typeof vi.fn>).mockImplementation(async (url: string) => {
    if (url === '/accounts/') {
      return [
        { id: 1, name: 'Alipay', type: 'alipay', default_currency: 'HKD', notes: '', off_book: false, sort_order: 1 },
        { id: 2, name: 'Corp Card', type: 'credit_card', default_currency: 'HKD', notes: '', off_book: true, sort_order: 2 },
      ];
    }
    if (url === '/reports/balance') {
      return [
        { account_id: 1, balance: 100, balance_currency: 'HKD' },
        { account_id: 2, balance: -50, balance_currency: 'HKD', off_book: true },
      ];
    }
    throw new Error(`unexpected GET ${url}`);
  });
});

afterEach(() => {
  act(() => setLang('zh'));
  vi.unstubAllGlobals();
});

describe('Accounts list layout stability', () => {
  it('declares column widths via a colgroup on a fixed-layout table', async () => {
    renderPage();
    await screen.findByText('Alipay');

    const table = document.querySelector('table') as HTMLElement;
    expect(table.className).toContain('table-fixed');
    // 7 declared columns: px micro columns (drag/delete) + percent shares
    expect(colWidths()).toEqual(['w-10', 'w-[26%]', 'w-[13%]', 'w-[10%]', 'w-[15%]', 'w-[21%]', 'w-10']);
  });

  it('keeps the declared column widths identical across a language switch', async () => {
    renderPage();
    await screen.findByText('名称'); // zh headers rendered

    const before = colWidths();
    act(() => setLang('en'));

    // the table really re-rendered under the new language…
    expect(screen.getByText('Name')).toBeTruthy();
    expect(screen.queryByText('名称')).toBeNull();
    // …without touching the declared layout
    expect(colWidths()).toEqual(before);
  });
});

describe('Add-account currency dropdown', () => {
  it('offers AUD alongside the seeded defaults', async () => {
    renderPage();
    await screen.findByText('Alipay');

    expect(screen.getByRole('option', { name: 'AUD' })).toBeTruthy();
  });
});
