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
    if (url === '/accounts/' || url === '/categories/') return [];
    if (url === '/ledgers/') return [{ id: 1, name: 'Daily', currency: 'HKD' }];
    if (url === '/currencies/') return [{ code: 'HKD' }];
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
