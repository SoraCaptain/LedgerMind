import { afterEach, describe, expect, it, vi } from 'vitest';
import { api } from './api';
import { setLang } from './i18n';

const TOKEN_KEY = 'lm_token';

/** Response-like object good enough for request()'s ok/status/json/text paths. */
function fakeResponse(body: unknown, status = 200): Response {
  return {
    ok: status < 400,
    status,
    json: async () => body,
    text: async () => JSON.stringify(body),
  } as Response;
}

afterEach(() => {
  localStorage.clear();
  setLang('zh'); // module store outlives localStorage.clear()
  vi.unstubAllGlobals();
});

describe('api.upload', () => {
  /**
   * Regression: the chat page once uploaded images with a bare fetch(),
   * skipping the Authorization header — POST /api/v1/upload 401'd
   * ("缺少认证令牌") on the auth-gated cloud deployment.
   */
  it('attaches Authorization: Bearer <token> to multipart uploads', async () => {
    localStorage.setItem(TOKEN_KEY, 'tok-123');
    const fetchMock = vi.fn().mockResolvedValue(fakeResponse({ path: '/x.jpeg' }));
    vi.stubGlobal('fetch', fetchMock);

    await api.upload('/upload/', new FormData());

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe('/api/v1/upload/');
    expect((init.headers as Record<string, string>).Authorization).toBe('Bearer tok-123');
  });

  it('does not set Content-Type on FormData — the browser owns the multipart boundary', async () => {
    const fetchMock = vi.fn().mockResolvedValue(fakeResponse({}));
    vi.stubGlobal('fetch', fetchMock);

    await api.upload('/upload/', new FormData());

    const headers = fetchMock.mock.calls[0][1].headers as Record<string, string>;
    expect(headers['Content-Type']).toBeUndefined();
    expect(headers['content-type']).toBeUndefined();
  });

  it('sends no Authorization header when logged out', async () => {
    const fetchMock = vi.fn().mockResolvedValue(fakeResponse({}));
    vi.stubGlobal('fetch', fetchMock);

    await api.upload('/upload/', new FormData());

    const headers = fetchMock.mock.calls[0][1].headers as Record<string, string>;
    expect(headers.Authorization).toBeUndefined();
  });

  /**
   * The backend localization interface: every request declares the UI
   * language via Accept-Language (zh|en). The agent may read this header
   * later to localize replies — frontend-only contract for now.
   */
  it('attaches Accept-Language matching the UI language to every request', async () => {
    const fetchMock = vi.fn().mockResolvedValue(fakeResponse({}));
    vi.stubGlobal('fetch', fetchMock);

    setLang('en');
    await api.get('/x');
    let headers = fetchMock.mock.calls[0][1].headers as Record<string, string>;
    expect(headers['Accept-Language']).toBe('en');

    setLang('zh');
    await api.post('/x', {});
    headers = fetchMock.mock.calls[1][1].headers as Record<string, string>;
    expect(headers['Accept-Language']).toBe('zh');

    // the FormData/upload funnel carries it too
    await api.upload('/upload/', new FormData());
    headers = fetchMock.mock.calls[2][1].headers as Record<string, string>;
    expect(headers['Accept-Language']).toBe('zh');
  });

  it('throws the response body on non-2xx so callers can surface detail', async () => {
    localStorage.setItem(TOKEN_KEY, 'tok-123');
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(fakeResponse({ detail: '缺少认证令牌' }, 401)));

    await expect(api.upload('/upload/', new FormData())).rejects.toThrow('缺少认证令牌');
  });
});
