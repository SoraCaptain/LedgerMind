import { useSyncExternalStore } from 'react';
import zh from './locales/zh';
import en from './locales/en';

/**
 * Lightweight i18n (no deps) — same shape as theme.tsx: a module-level store
 * persisted in localStorage, mirrored into React via useSyncExternalStore.
 *
 * Backend interface: every API request carries `Accept-Language: zh|en`
 * (attached in api.ts). The backend — especially the agent's replies — can
 * localize off that header later; nothing on the backend side exists yet.
 *
 * Plain `t()` reads the current language at call time, so it also works
 * outside React (api.ts); React call sites subscribe via `useT()` so they
 * re-render when the language toggles.
 */
export type Lang = 'zh' | 'en';
export type TfKey = keyof typeof zh;
export type TfTranslator = (key: TfKey, params?: Record<string, string | number>) => string;

export const LANG_STORAGE_KEY = 'ledgermind-lang';

const DICTS: Record<Lang, Record<TfKey, string>> = { zh, en };

function readStored(): Lang {
  try {
    return localStorage.getItem(LANG_STORAGE_KEY) === 'en' ? 'en' : 'zh';
  } catch {
    return 'zh';
  }
}

/** Mirrors the lang onto <html lang> (theme.tsx's applyTheme pattern). */
function applyLang(l: Lang): void {
  document.documentElement.lang = l;
}

let lang: Lang = readStored();
const listeners = new Set<() => void>();

// html lang is static "zh" in index.html; sync it on load for stored 'en'.
applyLang(lang);

/** Current language — readable outside React (api.ts header, tests). */
export function getLang(): Lang {
  return lang;
}

export function setLang(next: Lang): void {
  if (next === lang) return;
  lang = next;
  try {
    localStorage.setItem(LANG_STORAGE_KEY, next);
  } catch {
    /* private mode — preference just won't persist */
  }
  applyLang(next);
  listeners.forEach((fn) => fn());
}

export function toggleLang(): void {
  setLang(lang === 'zh' ? 'en' : 'zh');
}

function subscribe(cb: () => void): () => void {
  listeners.add(cb);
  return () => {
    listeners.delete(cb);
  };
}

/** Translate with {name} interpolation; falls back to the zh entry (typing
 *  makes a missing key impossible, this only guards stale builds). */
export function t(key: TfKey, params?: Record<string, string | number>): string {
  const raw = DICTS[lang][key] ?? zh[key];
  return params ? raw.replace(/\{(\w+)\}/g, (_, name) => String(params[name] ?? `{${name}}`)) : raw;
}

/** Subscribes the component to language changes and returns the translator.
 *  (React call sites must use this, not bare `t`, to re-render on toggle.) */
export function useT(): TfTranslator {
  useSyncExternalStore(subscribe, getLang, getLang);
  return t;
}

/** Subscribe to language changes without translating. */
export function useLang(): Lang {
  return useSyncExternalStore(subscribe, getLang, getLang);
}
