import { createContext, useCallback, useContext, useEffect, useState } from 'react';
import type { ReactNode } from 'react';

/**
 * Theme is a simple light/dark toggle, persisted in localStorage.
 *
 * The only time-based behavior happens on login: the app re-picks the mode
 * from the local clock (see pickByTime) so each new session starts in a
 * sensible mode; afterwards the stored manual preference applies.
 */
export type ThemeMode = 'light' | 'dark';

const STORAGE_KEY = 'ledgermind-theme';
const THEME_COLORS: Record<ThemeMode, string> = { dark: '#0F172A', light: '#FFFFFF' };

/** Time-based boundaries (local time). Keep in sync with the pre-paint script in index.html. */
export const LIGHT_HOUR = 8; // at/after 08:00 → light
export const DARK_HOUR = 18; // at/after 18:00 → dark (until 08:00 next day)

/** The mode picked at login / first visit: dark 18:00–08:00, light 08:00–18:00. */
export function pickByTime(now: Date = new Date()): ThemeMode {
  const h = now.getHours();
  return h >= DARK_HOUR || h < LIGHT_HOUR ? 'dark' : 'light';
}

function readStoredMode(): ThemeMode {
  try {
    const v = localStorage.getItem(STORAGE_KEY);
    // legacy values from earlier iterations ('schedule'/'system'/'auto') → timed pick
    return v === 'light' || v === 'dark' ? v : pickByTime();
  } catch {
    return pickByTime();
  }
}

/** Sets the .dark class + <meta name="theme-color">. Also called pre-paint by index.html. */
function applyTheme(mode: ThemeMode): void {
  const root = document.documentElement;
  root.classList.toggle('dark', mode === 'dark');
  document
    .querySelector('meta[name="theme-color"]')
    ?.setAttribute('content', THEME_COLORS[mode]);
}

interface ThemeContextValue {
  mode: ThemeMode;
  setMode: (mode: ThemeMode) => void;
  /** Flips light ↔ dark. */
  toggle: () => void;
}

const ThemeContext = createContext<ThemeContextValue | null>(null);

export function ThemeProvider({ children }: { children: ReactNode }) {
  const [mode, setModeState] = useState<ThemeMode>(readStoredMode);

  const setMode = useCallback((next: ThemeMode) => {
    setModeState(next);
    try {
      localStorage.setItem(STORAGE_KEY, next);
    } catch {
      /* private mode etc. — theme still works, just not persisted */
    }
  }, []);

  const toggle = useCallback(() => {
    setMode(mode === 'light' ? 'dark' : 'light');
  }, [mode, setMode]);

  // Keep DOM class + meta in sync with the mode (covers initial mount too)
  useEffect(() => {
    applyTheme(mode);
  }, [mode]);

  return (
    <ThemeContext.Provider value={{ mode, setMode, toggle }}>
      {children}
    </ThemeContext.Provider>
  );
}

export function useTheme(): ThemeContextValue {
  const ctx = useContext(ThemeContext);
  if (!ctx) throw new Error('useTheme must be used within ThemeProvider');
  return ctx;
}
