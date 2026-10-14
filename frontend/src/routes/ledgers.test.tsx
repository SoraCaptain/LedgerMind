/// <reference types="vitest/globals" />
import { act, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { Ledgers } from './ledgers';
import { setLang } from '../lib/i18n';

/**
 * Regression: the ledgers table used auto layout, so switching the UI
 * language (名称↔Name, 当前↔Active …) reflowed every column. jsdom has no
 * layout engine — we lock the mechanism: fixed layout + declared colgroup
 * widths that survive a language switch that provably re-renders the table.
 */

vi.mock('../lib/auth', () => ({
  useAuth: () => ({ updateUser: vi.fn() }),
  useUser: () => ({ id: 1, name: 'T', phone: '+8521', base_currency: 'HKD', last_ledger_id: 1 }),
}));
vi.mock('../lib/api', () => ({
  api: { get: vi.fn(), post: vi.fn(), del: vi.fn() },
  parseApiError: (e: unknown) => String(e),
}));

import { api } from '../lib/api';

function renderPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <Ledgers />
    </QueryClientProvider>,
  );
}

const colWidths = () =>
  Array.from(document.querySelectorAll('table colgroup col')).map((c) => c.className);

beforeEach(() => {
  vi.clearAllMocks();
  (api.get as ReturnType<typeof vi.fn>).mockImplementation(async (url: string) => {
    if (url === '/ledgers/') {
      return [
        { id: 1, name: 'Daily', currency: 'HKD' },
        { id: 2, name: '旅行 Travel', currency: 'CNY' },
      ];
    }
    if (url.startsWith('/budgets/')) return [];
    throw new Error(`unexpected GET ${url}`);
  });
});

afterEach(() => act(() => setLang('zh')));

describe('Ledgers table layout stability', () => {
  it('declares fixed column widths that survive a language switch', async () => {
    renderPage();
    await screen.findAllByText('Daily');

    const table = document.querySelector('table') as HTMLElement;
    const ths = () => Array.from(table.querySelectorAll('thead th')).map((th) => th.textContent);
    expect(ths()).toEqual(['编号', '名称', '币种', '操作']);
    expect(table.className).toContain('table-fixed');
    expect(colWidths()).toEqual(['w-14', '', 'w-20', 'w-36']);

    const before = colWidths();
    act(() => setLang('en'));
    expect(ths()[1]).toBe('Name'); // re-rendered under the new language
    expect(colWidths()).toEqual(before); // declared layout untouched
  });
});
