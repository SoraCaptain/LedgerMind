/// <reference types="vitest/globals" />
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { Categories } from './categories';

// Real parseApiError rides along via importOriginal — the 409-surfacing test
// must exercise the actual parser, not a mock re-implementation of it.
vi.mock('../lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../lib/api')>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), del: vi.fn() },
}));

import { api } from '../lib/api';

const SEED = [
  { id: 1, name: '餐饮', type: 'expense' },
  { id: 2, name: '交通', type: 'expense' },
  { id: 3, name: '工资', type: 'income' },
];

function renderPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <Categories />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  (api.get as ReturnType<typeof vi.fn>).mockResolvedValue(SEED);
});

describe('Categories page', () => {
  it('lists categories grouped by type sections', async () => {
    renderPage();

    const expense = await screen.findByLabelText('支出 Expense');
    const income = screen.getByLabelText('收入 Income');
    expect(await within(expense).findByText('餐饮')).toBeInTheDocument();
    expect(within(expense).getByText('交通')).toBeInTheDocument();
    expect(await within(income).findByText('工资')).toBeInTheDocument();
    expect(within(income).queryByText('餐饮')).not.toBeInTheDocument();
    // empty groups still render a placeholder
    expect(within(screen.getByLabelText('转账 Transfer')).getByText('暂无分类')).toBeInTheDocument();
  });

  it('creates a category via POST with the trimmed name and chosen type', async () => {
    (api.post as ReturnType<typeof vi.fn>).mockResolvedValue({ id: 4 });
    renderPage();

    fireEvent.change(await screen.findByLabelText('名称'), { target: { value: ' 娱乐 ' } });
    fireEvent.change(screen.getByLabelText('类型'), { target: { value: 'income' } });
    fireEvent.click(screen.getByRole('button', { name: '添加' }));

    await waitFor(() => {
      expect(api.post).toHaveBeenCalledWith('/categories/', { name: '娱乐', type: 'income' });
    });
  });

  it('edits a category inline via PUT', async () => {
    (api.put as ReturnType<typeof vi.fn>).mockResolvedValue({});
    renderPage();

    fireEvent.click(await screen.findByLabelText('编辑 餐饮'));
    const nameInput = screen.getByLabelText('编辑名称') as HTMLInputElement;
    fireEvent.change(nameInput, { target: { value: '伙食' } });
    fireEvent.click(screen.getByLabelText('保存'));

    await waitFor(() => {
      expect(api.put).toHaveBeenCalledWith('/categories/1', { name: '伙食', type: 'expense' });
    });
  });

  it('does not double-submit on rapid Enter while a create is pending', async () => {
    let resolvePost!: (v: unknown) => void;
    (api.post as ReturnType<typeof vi.fn>).mockImplementation(
      () => new Promise((r) => { resolvePost = r; }),
    );
    renderPage();

    const name = await screen.findByLabelText('名称');
    fireEvent.change(name, { target: { value: '娱乐' } });
    fireEvent.keyDown(name, { key: 'Enter' });
    await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
    // async act flushes the microtask where an unguarded second mutate() would
    // land — a sync assertion here would pass even without the guard.
    await act(async () => { fireEvent.keyDown(name, { key: 'Enter' }); });
    expect(api.post).toHaveBeenCalledTimes(1);

    resolvePost({ id: 4 });
    await waitFor(() => expect(screen.getByLabelText('名称')).toHaveValue(''));
  });

  it('deletes a category only after confirming the dialog', async () => {
    (api.del as ReturnType<typeof vi.fn>).mockResolvedValue(undefined);
    renderPage();

    fireEvent.click(await screen.findByLabelText('删除 餐饮'));
    expect(api.del).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '删除' })); // dialog confirm

    await waitFor(() => {
      expect(api.del).toHaveBeenCalledWith('/categories/1');
    });
  });

  it('surfaces the backend 409 detail when deleting a category in use', async () => {
    (api.del as ReturnType<typeof vi.fn>).mockRejectedValue(
      new Error(JSON.stringify({ detail: "Category '餐饮' is used by 3 transaction(s); re-categorize or delete them first." })),
    );
    renderPage();

    fireEvent.click(await screen.findByLabelText('删除 餐饮'));
    fireEvent.click(screen.getByRole('button', { name: '删除' }));

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain('used by 3 transaction(s)');
  });
});
