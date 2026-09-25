import { createContext, useCallback, useContext, useEffect, useState } from 'react';
import type { ReactNode } from 'react';

/**
 * Theme modes:
 *  - 'light'   — always light
 *  - 'dark'    — always dark
 *  - 'schedule'— auto by local time: light after 08:00, dark after 18:00 (default)
 *  - 'system'  — follows the OS preference
 */
export type ThemeMode = 'light' | 'dark' | 'schedule' | 'system';
/** What is actually rendered (auto modes resolved to light/dark). */
export type ResolvedTheme = 'light' | 'dark';

const STORAGE_KEY = 'ledgermind-theme';
const THEME_COLORS: Record<ResolvedTheme, string> = { dark: '#0F172A', light: '#FFFFFF' };

/** Schedule boundaries (local time). Keep in sync with the pre-paint script in index.html. */
export const SCHEDULE_LIGHT_HOUR = 8; // at/after 08:00 → light
export const SCHEDULE_DARK_HOUR = 18; // at/after 18:00 → dark (until 08:00 next day)

function systemPrefersDark(): boolean {
  return window.matchMedia('(prefers-color-scheme: dark)').matches;
}

/** True during the dark half of the daily schedule (18:00–08:00). */
export function schedulePrefersDark(now: Date = new Date()): boolean {
  const h = now.getHours();
  return h >= SCHEDULE_DARK_HOUR || h < SCHEDULE_LIGHT_HOUR;
}

export function resolveTheme(mode: ThemeMode): ResolvedTheme {
  if (mode === 'system') return systemPrefersDark() ? 'dark' : 'light';
  if (mode === 'schedule') return schedulePrefersDark() ? 'dark' : 'light';
  return mode;
}

function readStoredMode(): ThemeMode {
  try {
    const v = localStorage.getItem(STORAGE_KEY);
    return v === 'light' || v === 'dark' || v === 'schedule' || v === 'system' ? v : 'schedule';
  } catch {
    return 'schedule';
  }
}

/** Sets the .dark class + <meta name="theme-color">. Also called pre-paint by index.html. */
function applyTheme(resolved: ResolvedTheme): void {
  const root = document.documentElement;
  root.classList.toggle('dark', resolved === 'dark');
  document
    .querySelector('meta[name="theme-color"]')
    ?.setAttribute('content', THEME_COLORS[resolved]);
}

interface ThemeContextValue {
  mode: ThemeMode;
  resolved: ResolvedTheme;
  setMode: (mode: ThemeMode) => void;
  /** Cycles light → dark → schedule → system → light. */
  toggle: () => void;
}

const ThemeContext = createContext<ThemeContextValue | null>(null);

export function ThemeProvider({ children }: { children: ReactNode }) {
  const [mode, setModeState] = useState<ThemeMode>(readStoredMode);
  const [resolved, setResolved] = useState<ResolvedTheme>(() => resolveTheme(readStoredMode()));

  const setMode = useCallback((next: ThemeMode) => {
    setModeState(next);
    try {
      localStorage.setItem(STORAGE_KEY, next);
    } catch {
      /* private mode etc. — theme still works, just not persisted */
    }
    setResolved(resolveTheme(next));
  }, []);

  const toggle = useCallback(() => {
    const order: ThemeMode[] = ['light', 'dark', 'schedule', 'system'];
    setMode(order[(order.indexOf(mode) + 1) % order.length]);
  }, [mode, setMode]);

  // Keep DOM class + meta in sync with the resolved theme (covers initial mount too)
  useEffect(() => {
    applyTheme(resolved);
  }, [resolved]);

  // 'schedule': re-check at the 08:00/18:00 boundaries. A cheap periodic poll
  // (30s) + visibility/focus listeners also survive laptop sleep and clock changes.
  useEffect(() => {
    if (mode !== 'schedule') return;
    const recheck = () => {
      const next = resolveTheme('schedule');
      setResolved((prev) => (prev === next ? prev : next));
    };
    recheck();
    const id = window.setInterval(recheck, 30_000);
    const onWake = () => {
      if (document.visibilityState === 'visible') recheck();
    };
    document.addEventListener('visibilitychange', onWake);
    window.addEventListener('focus', onWake);
    return () => {
      window.clearInterval(id);
      document.removeEventListener('visibilitychange', onWake);
      window.removeEventListener('focus', onWake);
    };
  }, [mode]);

  // 'system': follow OS preference changes live
  useEffect(() => {
    if (mode !== 'system') return;
    const mq = window.matchMedia('(prefers-color-scheme: dark)');
    const onChange = () => {
      const next = resolveTheme('system');
      setResolved((prev) => (prev === next ? prev : next));
    };
    mq.addEventListener('change', onChange);
    return () => mq.removeEventListener('change', onChange);
  }, [mode]);

  return (
    <ThemeContext.Provider value={{ mode, resolved, setMode, toggle }}>
      {children}
    </ThemeContext.Provider>
  );
}

export function useTheme(): ThemeContextValue {
  const ctx = useContext(ThemeContext);
  if (!ctx) throw new Error('useTheme must be used within ThemeProvider');
  return ctx;
}
