import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AuthProvider } from '../lib/auth';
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
      return { path: '/srv/uploads/abc.jpeg', filename: 'abc.jpeg', url: '/api/v1/upload/abc.jpeg' };
    }
    if (url.includes('/agent/chat')) return { reply: '已记录', user_msg_id: 1, assistant_msg_id: 2 };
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
