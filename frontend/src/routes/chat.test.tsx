import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AuthProvider } from '../lib/auth';
import { queryClient } from '../lib/queryClient';
import { Chat } from './chat';

/**
 * Regression: the chat page uploaded images with a bare fetch() — no
 * Authorization header — so POST /api/v1/upload 401'd ("缺少认证令牌")
 * on the auth-gated cloud deployment. The upload must carry the Bearer
 * token exactly like every other api call.
 */

interface RecordedCall {
  url: string;
  init: RequestInit;
}

function installFetchStub(
  suggestions: unknown[] = [],
  entities: unknown[] = [],
  hints: unknown[] = [],
  chatResponse: Record<string, unknown> = { reply: '已记录', user_msg_id: 1, assistant_msg_id: 2 },
  uploadResponse: Record<string, unknown> = { path: '/srv/uploads/abc.jpeg', filename: 'abc.jpeg', url: '/api/v1/upload/abc.jpeg' },
): RecordedCall[] {
  const calls: RecordedCall[] = [];
  const route = (url: string): unknown => {
    if (url.includes('/auth/me')) return authUser;
    if (url.includes('/agent/history/dates')) return [];
    if (url.includes('/agent/history?')) return [];
    if (url.includes('/agent/suggestions/entities')) return entities;
    if (url.includes('/agent/suggestions/hints')) return hints;
    if (url.includes('/agent/suggestions')) return suggestions;
    if (url.includes('/upload')) {
      return uploadResponse;
    }
    if (url.includes('/agent/chat')) return chatResponse;
    throw new Error(`unmocked url: ${url}`);
  };
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init: RequestInit = {}) => {
      calls.push({ url, init });
      const body = route(url);
      return { ok: true, status: 200, json: async () => body, text: async () => JSON.stringify(body) };
    }),
  );
  return calls;
}

const authUser = { id: 1, phone: '+85212345678', name: 'T', base_currency: 'HKD', last_ledger_id: null };

beforeEach(() => {
  localStorage.setItem('lm_token', 'tok-chat-1');
  localStorage.setItem('lm_user', JSON.stringify(authUser));
  // jsdom ships neither of these
  window.matchMedia = ((query: string) => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  })) as unknown as typeof window.matchMedia;
  Element.prototype.scrollIntoView = () => {};
});

afterEach(() => {
  localStorage.clear();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('Chat image upload', () => {
  it('sends the image upload with the Bearer auth header', async () => {
    const calls = installFetchStub();
    const { container } = render(
      <AuthProvider>
        <Chat />
      </AuthProvider>,
    );

    // let mount-time history loads settle
    await waitFor(() => expect(calls.some((c) => c.url.includes('/agent/history?'))).toBe(true));

    const fileInput = container.querySelector('input[type="file"]')!;
    fireEvent.change(fileInput, {
      target: { files: [new File([new Uint8Array([1, 2, 3])], 'receipt.png', { type: 'image/png' })] },
    });

    // FileReader is async — the preview bar appears once the file is attached
    await screen.findByAltText('Preview');

    fireEvent.click(screen.getByLabelText('Send message'));

    const upload = await waitFor(() => {
      const c = calls.find((c) => c.url.includes('/upload') && c.init.method === 'POST');
      expect(c).toBeDefined();
      return c!;
    });
    const headers = upload.init.headers as Record<string, string>;
    expect(headers.Authorization).toBe('Bearer tok-chat-1');
    // multipart: the browser sets the boundary, the app must not override Content-Type
    expect(headers['Content-Type']).toBeUndefined();
    expect(headers['content-type']).toBeUndefined();
  });
});

describe('Chat suggestion chips', () => {
  it('renders personalized suggestions from the backend and sends their text on click', async () => {
    const suggestions = [
      { label: '午餐 · 30 CNY · 支付宝', text: '支出 午餐 30 CNY 支付宝' },
      { label: '地铁 · 8 CNY · 八达通', text: '支出 地铁 8 CNY 八达通' },
    ];
    const calls = installFetchStub(suggestions);
    render(
      <AuthProvider>
        <Chat />
      </AuthProvider>,
    );

    await waitFor(() => expect(calls.some((c) => c.url.includes('/agent/suggestions'))).toBe(true));

    // personalized chips replace the static ones
    const chip = await screen.findByText('午餐 · 30 CNY · 支付宝');
    expect(screen.getByText('地铁 · 8 CNY · 八达通')).toBeTruthy();
    expect(screen.queryByText('本月汇总')).toBeNull();

    fireEvent.click(chip);
    const chat = await waitFor(() => {
      const c = calls.find((c) => c.url.includes('/agent/chat') && c.init.method === 'POST');
      expect(c).toBeDefined();
      return c!;
    });
    expect(JSON.parse(chat.init.body as string).text).toBe('支出 午餐 30 CNY 支付宝');
  });

  it('falls back to the static suggestions when history is empty', async () => {
    const calls = installFetchStub([]);
    render(
      <AuthProvider>
        <Chat />
      </AuthProvider>,
    );

    await waitFor(() => expect(calls.some((c) => c.url.includes('/agent/suggestions'))).toBe(true));

    expect(await screen.findByText('本月汇总')).toBeTruthy();
    expect(screen.queryByText('午餐 · 30 CNY · 支付宝')).toBeNull();
  });
});

describe('Chat input assist + time hints', () => {
  const ENTITIES = [
    {
      trigger: '八达通',
      kind: 'account',
      completions: [
        { label: '交通', insert: '交通', kind: 'category' },
        { label: '8 HKD', insert: '8 HKD', kind: 'amount' },
      ],
    },
  ];
  const HINTS = [{ label: '午餐 · 32 HKD · 支付宝', text: '支出 午餐 32 HKD 支付宝' }];

  function getTextarea(container: HTMLElement): HTMLTextAreaElement {
    return container.querySelector('textarea')!;
  }

  it('typing a trigger surfaces completion chips; click appends to the input', async () => {
    installFetchStub([], ENTITIES, []);
    const { container } = render(
      <AuthProvider>
        <Chat />
      </AuthProvider>,
    );

    await screen.findByText('How can I help you today?');

    fireEvent.change(getTextarea(container), { target: { value: '八达通' } });

    const chip = await screen.findByText('+ 交通');
    expect(screen.getByText('+ 8 HKD')).toBeTruthy();
    fireEvent.click(chip);

    expect(getTextarea(container).value).toBe('八达通 交通');
  });

  it('shows time hints when idle; clicking fills the input WITHOUT sending', async () => {
    const calls = installFetchStub([], [], HINTS);
    const { container } = render(
      <AuthProvider>
        <Chat />
      </AuthProvider>,
    );

    const hint = await screen.findByText('午餐 · 32 HKD · 支付宝');
    expect(screen.getByLabelText('Dismiss time hints')).toBeTruthy();

    fireEvent.click(hint);
    expect(getTextarea(container).value).toBe('支出 午餐 32 HKD 支付宝');

    // fill-only: no chat POST happened
    expect(calls.some((c) => c.url.includes('/agent/chat'))).toBe(false);
  });

  it('hints row can be dismissed', async () => {
    installFetchStub([], [], HINTS);
    render(
      <AuthProvider>
        <Chat />
      </AuthProvider>,
    );

    await screen.findByText('午餐 · 32 HKD · 支付宝');
    fireEvent.click(screen.getByLabelText('Dismiss time hints'));

    await waitFor(() =>
      expect(screen.queryByText('午餐 · 32 HKD · 支付宝')).toBeNull(),
    );
  });
});

describe('Chat HITL clarify options', () => {
  const OPTIONS = [
    { label: '支付宝', value: '支付宝' },
    { label: '八达通', value: '八达通' },
  ];

  it('renders clarify buttons under the last assistant message; click sends the value', async () => {
    const calls = installFetchStub(
      [],
      [],
      [],
      { reply: '用哪个账户付款？（或直接输入其他账户）', options: OPTIONS, user_msg_id: 1, assistant_msg_id: 2 },
    );
    const { container } = render(
      <AuthProvider>
        <Chat />
      </AuthProvider>,
    );

    await screen.findByText('How can I help you today?');
    fireEvent.change(container.querySelector('textarea')!, { target: { value: '记个午餐 50' } });
    fireEvent.click(screen.getByLabelText('Send message'));

    const btn = await screen.findByText('支付宝');
    expect(screen.getByText('八达通')).toBeTruthy();
    fireEvent.click(btn);

    const chats = calls.filter((c) => c.url.includes('/agent/chat') && c.init.method === 'POST');
    expect(chats).toHaveLength(2); // original + button click
    expect(JSON.parse(chats[1].init.body as string).text).toBe('支付宝');
  });

  it('hides options once a new reply lands without them (typing path unaffected)', async () => {
    // First response carries options; the stub then switches to a plain reply
    let withOptions = true;
    const calls: RecordedCall[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init: RequestInit = {}) => {
        calls.push({ url, init });
        let body: unknown;
        if (url.includes('/auth/me')) body = authUser;
        else if (url.includes('/agent/history/dates') || url.includes('/agent/history?')) body = [];
        else if (url.includes('/agent/suggestions')) body = [];
        else if (url.includes('/agent/chat')) {
          body = withOptions
            ? { reply: '用哪个账户付款？', options: OPTIONS, user_msg_id: 1, assistant_msg_id: 2 }
            : { reply: '✅ 已记录', user_msg_id: 3, assistant_msg_id: 4 };
          withOptions = false;
        } else throw new Error(`unmocked url: ${url}`);
        return { ok: true, status: 200, json: async () => body, text: async () => JSON.stringify(body) };
      }),
    );
    const { container } = render(
      <AuthProvider>
        <Chat />
      </AuthProvider>,
    );

    await screen.findByText('How can I help you today?');
    const ta = container.querySelector('textarea')!;
    fireEvent.change(ta, { target: { value: '记个午餐 50' } });
    fireEvent.click(screen.getByLabelText('Send message'));

    // buttons visible after the clarify reply…
    expect(await screen.findByText('八达通')).toBeTruthy();

    // …but typing a custom account (not in options) still works
    fireEvent.change(ta, { target: { value: '汇丰银行' } });
    fireEvent.click(screen.getByLabelText('Send message'));

    await screen.findByText('✅ 已记录');
    expect(screen.queryByText('八达通')).toBeNull(); // options row gone on the new last message
    const chats = calls.filter((c) => c.url.includes('/agent/chat') && c.init.method === 'POST');
    expect(JSON.parse(chats[1].init.body as string).text).toBe('汇丰银行');
  });
});

/**
 * Regression (desktop layout): the whole rail+dialog block used to sit in a
 * max-w-5xl mx-auto container, so on wide screens the history rail drifted
 * far away from the app sidebar. The rail must hug the sidebar (no centered
 * outer wrapper) while the dialog column centers itself in the leftover
 * space with the same max width it had before (5xl minus rail minus gap).
 */
describe('Chat desktop layout', () => {
  it('keeps the history rail flush left and centers the dialog column', async () => {
    installFetchStub();
    const { container } = render(
      <AuthProvider>
        <Chat />
      </AuthProvider>,
    );

    await screen.findByText('How can I help you today?');
    const rail = container.querySelector('aside')!;
    expect(rail.textContent).toContain('历史会话');

    const root = rail.parentElement!;
    // centered outer wrapper is what pushed the rail away from the sidebar
    expect(root.className).not.toContain('max-w-5xl');
    expect(root.className).not.toContain('mx-auto');

    const dialog = rail.nextElementSibling as HTMLElement;
    expect(dialog.textContent).toContain('AI Assistant');
    // dialog centers itself in the space left of/right of the rail
    expect(dialog.className).toContain('flex-1');
    expect(dialog.className).toContain('mx-auto');
    expect(dialog.className).toContain('max-w-[51rem]');
  });
});

describe('Chat PDF upload (statement reconcile)', () => {
  const pdfUpload = {
    path: '/srv/uploads/def9012.pdf',
    filename: 'def9012.pdf',
    url: '/api/v1/upload/def9012.pdf',
  };

  async function sendPdf(calls: RecordedCall[]) {
    const { container } = render(
      <AuthProvider>
        <Chat />
      </AuthProvider>,
    );
    await waitFor(() => expect(calls.some((c) => c.url.includes('/agent/history?'))).toBe(true));

    const fileInput = container.querySelector('input[type="file"]')!;
    fireEvent.change(fileInput, {
      target: { files: [new File([new Uint8Array([37, 80, 68, 70])], 'stmt.pdf', { type: 'application/pdf' })] },
    });

    // composer shows a chip (filename), never an <img> preview
    await screen.findByText('stmt.pdf');
    expect(container.querySelector('img[alt="Preview"]')).toBeNull();

    fireEvent.click(screen.getByLabelText('Send message'));
  }

  it('uploads the PDF and sends file_path (not image_path) to the agent', async () => {
    const calls = installFetchStub([], [], [], undefined, pdfUpload);
    await sendPdf(calls);

    const upload = await waitFor(() => {
      const c = calls.find((c) => c.url.includes('/upload') && c.init.method === 'POST');
      expect(c).toBeDefined();
      return c!;
    });
    expect(upload).toBeDefined();

    const chat = await waitFor(() => {
      const c = calls.find((c) => c.url.includes('/agent/chat'));
      expect(c).toBeDefined();
      return c!;
    });
    const body = JSON.parse(String(chat.init.body));
    expect(body.file_path).toBe('/srv/uploads/def9012.pdf');
    expect(body.image_path).toBeUndefined();
  });

  it('renders the sent PDF as a chip that opens in a new tab', async () => {
    const calls = installFetchStub([], [], [], undefined, pdfUpload);
    await sendPdf(calls);

    const chip = await screen.findByText('月结单 PDF');
    const link = chip.closest('a')!;
    expect(link.getAttribute('href')).toBe('/api/v1/upload/def9012.pdf');
    expect(link.getAttribute('target')).toBe('_blank');
  });
});

describe('Chat CSV upload (ledger import)', () => {
  const csvUpload = {
    path: '/srv/uploads/csv1001.csv',
    filename: 'csv1001.csv',
    url: '/api/v1/upload/csv1001.csv',
  };

  async function sendCsv(calls: RecordedCall[]) {
    const { container } = render(
      <AuthProvider>
        <Chat />
      </AuthProvider>,
    );
    await waitFor(() => expect(calls.some((c) => c.url.includes('/agent/history?'))).toBe(true));

    const fileInput = container.querySelector('input[type="file"]')!;
    // browsers send an empty MIME for CSVs — extension is the signal
    fireEvent.change(fileInput, {
      target: { files: [new File(['时间,金额\n'], 'bill.csv', { type: '' })] },
    });

    await screen.findByText('bill.csv');
    expect(container.querySelector('img[alt="Preview"]')).toBeNull();

    fireEvent.click(screen.getByLabelText('Send message'));
  }

  it('sends file_path (not image_path) to the agent', async () => {
    const calls = installFetchStub([], [], [], undefined, csvUpload);
    await sendCsv(calls);

    const chat = await waitFor(() => {
      const c = calls.find((c) => c.url.includes('/agent/chat'));
      expect(c).toBeDefined();
      return c!;
    });
    const body = JSON.parse(String(chat.init.body));
    expect(body.file_path).toBe('/srv/uploads/csv1001.csv');
    expect(body.image_path).toBeUndefined();
  });

  it('renders the sent CSV as a 账单文件 chip linking to the file', async () => {
    const calls = installFetchStub([], [], [], undefined, csvUpload);
    await sendCsv(calls);

    const chip = await screen.findByText('账单文件');
    const link = chip.closest('a')!;
    expect(link.getAttribute('href')).toBe('/api/v1/upload/csv1001.csv?download=1');
    expect(link.getAttribute('target')).toBe('_blank');
  });
});

describe('Chat data refresh (keep-alive pages)', () => {
  /**
   * Kept-alive nav pages never remount on switches, so invalidation is the
   * only path their react-query caches refresh through. A successful agent
   * send may have written transactions/accounts/ledgers — every data query
   * base must be invalidated or 明细/首页 show stale data after a chat entry.
   */
  it('invalidates all data query bases after a successful send', async () => {
    installFetchStub();
    const spy = vi.spyOn(queryClient, 'invalidateQueries');
    const { container } = render(
      <AuthProvider>
        <Chat />
      </AuthProvider>,
    );

    await screen.findByText('How can I help you today?');
    fireEvent.change(container.querySelector('textarea')!, { target: { value: '记个午餐 50' } });
    fireEvent.click(screen.getByLabelText('Send message'));

    await screen.findByText('已记录');
    const keys = spy.mock.calls.map((c) => (c[0] as { queryKey: string[] }).queryKey[0]);
    for (const k of [
      'txs', 'recent-txs', 'balances', 'accounts', 'account', 'categories',
      'ledgers', 'budgets', 'report-monthly', 'report-balances', 'summary',
    ]) {
      expect(keys, `missing invalidation for '${k}'`).toContain(k);
    }
  });

  it('does not invalidate when the send fails', async () => {
    const calls: RecordedCall[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init: RequestInit = {}) => {
        calls.push({ url, init });
        let body: unknown;
        if (url.includes('/auth/me')) body = authUser;
        else if (url.includes('/agent/history/dates') || url.includes('/agent/history?')) body = [];
        else if (url.includes('/agent/suggestions')) body = [];
        else if (url.includes('/agent/chat')) throw new Error('boom');
        else throw new Error(`unmocked url: ${url}`);
        return { ok: true, status: 200, json: async () => body, text: async () => JSON.stringify(body) };
      }),
    );
    const spy = vi.spyOn(queryClient, 'invalidateQueries');
    const { container } = render(
      <AuthProvider>
        <Chat />
      </AuthProvider>,
    );

    await screen.findByText('How can I help you today?');
    fireEvent.change(container.querySelector('textarea')!, { target: { value: '记个午餐 50' } });
    fireEvent.click(screen.getByLabelText('Send message'));

    await screen.findByText('Error: boom');
    expect(spy).not.toHaveBeenCalled();
  });
});
