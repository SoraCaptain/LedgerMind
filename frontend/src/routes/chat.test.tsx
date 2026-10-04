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

function installFetchStub(): RecordedCall[] {
  const calls: RecordedCall[] = [];
  const route = (url: string): unknown => {
    if (url.includes('/auth/me')) return authUser;
    if (url.includes('/agent/history/dates')) return [];
    if (url.includes('/agent/history?')) return [];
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
