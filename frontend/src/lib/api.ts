import { getLang, t } from './i18n';

const BASE = '/api/v1';
const TOKEN_KEY = 'lm_token';

async function request<T = unknown>(url: string, options?: RequestInit): Promise<T> {
  const token = localStorage.getItem(TOKEN_KEY);
  // FormData must NOT get an explicit Content-Type — the browser sets the
  // multipart boundary itself
  const isForm = options?.body instanceof FormData;
  const res = await fetch(`${BASE}${url}`, {
    ...options,
    headers: {
      ...(isForm ? {} : { 'Content-Type': 'application/json' }),
      // Backend localization interface (agent replies especially): every
      // request declares the UI language via Accept-Language — reserved contract.
      'Accept-Language': getLang(),
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
      ...options?.headers,
    },
  });
  if (res.status === 204) return undefined as T;
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `HTTP ${res.status}`);
  }
  return res.json();
}

export const api = {
  get: <T = unknown>(url: string) => request<T>(url),
  post: <T = unknown>(url: string, body: unknown) => request<T>(url, { method: 'POST', body: JSON.stringify(body) }),
  put: <T = unknown>(url: string, body: unknown) => request<T>(url, { method: 'PUT', body: JSON.stringify(body) }),
  del: (url: string) => request(url, { method: 'DELETE' }),
  upload: <T = unknown>(url: string, form: FormData) => request<T>(url, { method: 'POST', body: form }),
};

/** Extract a human-readable message from a request() Error.
 *  The thrown message is the raw response body, usually FastAPI's {"detail": "..."}. */
export function parseApiError(e: unknown): string {
  const raw = e instanceof Error ? e.message : String(e);
  try {
    const j = JSON.parse(raw);
    if (j?.detail) return String(j.detail);
  } catch {
    /* not JSON — fall through */
  }
  return raw || t('err.requestFailed');
}
