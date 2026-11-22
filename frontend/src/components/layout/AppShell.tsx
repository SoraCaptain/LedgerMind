import { useCallback, useEffect, useRef, useState } from 'react';
import { Outlet, useLocation } from 'react-router-dom';
import { Sidebar } from './Sidebar';
import { TopBar } from './TopBar';
import { BottomNav } from './BottomNav';
import { useVisualViewport } from '../../lib/hooks';
import { Dashboard } from '../../routes/dashboard';
import { Transactions } from '../../routes/transactions';
import { Accounts } from '../../routes/accounts';
import { Reports } from '../../routes/reports';
import { Ledgers } from '../../routes/ledgers';
import { Budgets } from '../../routes/budgets';
import { Scheduled } from '../../routes/scheduled';
import { Categories } from '../../routes/categories';
import { Chat } from '../../routes/chat';

/** Nav destinations whose state stays alive across page switches (path → page). */
const KEEP_ALIVE_PAGES: Partial<Record<string, () => JSX.Element>> = {
  '/': Dashboard,
  '/transactions': Transactions,
  '/accounts': Accounts,
  '/reports': Reports,
  '/ledgers': Ledgers,
  '/budgets': Budgets,
  '/scheduled': Scheduled,
  '/categories': Categories,
  '/chat': Chat,
};

/** Local calendar day 'YYYY-MM-DD' — the keep-alive epoch. */
const localDayKey = () => {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
};

export function AppShell() {
  const location = useLocation();
  const { height: vvHeight, offsetTop, keyboardOpen } = useVisualViewport();

  const [day, setDay] = useState(localDayKey);
  // Visited pages stay mounted (hidden) so their state survives switching away.
  // In-memory only: a refresh starts it empty, so pages remount with defaults.
  const [visited, setVisited] = useState<string[]>([]);
  const page = KEEP_ALIVE_PAGES[location.pathname];
  const outletRef = useRef<HTMLDivElement>(null);

  // A new local day resets the whole registry: the active page remounts fresh
  // (keyed by day below), the rest mount fresh on their next visit.
  const dayRef = useRef(day);
  const resetIfNewDay = useCallback(() => {
    const today = localDayKey();
    if (today !== dayRef.current) {
      dayRef.current = today;
      setDay(today);
      setVisited([]);
    }
  }, []);
  useEffect(() => {
    const timerId = setInterval(resetIfNewDay, 30_000);
    document.addEventListener('visibilitychange', resetIfNewDay);
    window.addEventListener('focus', resetIfNewDay);
    return () => {
      clearInterval(timerId);
      document.removeEventListener('visibilitychange', resetIfNewDay);
      window.removeEventListener('focus', resetIfNewDay);
    };
  }, [resetIfNewDay]);
  // Also check on navigation — the interval and window events alone would
  // miss a rollover during continuous foreground use.
  useEffect(() => {
    resetIfNewDay();
  }, [location.pathname, resetIfNewDay]);

  // First visit mounts a page; it then stays mounted (hidden) when navigated away.
  // Registration must be idempotent — effects double-fire under StrictMode.
  useEffect(() => {
    if (!page) return;
    setVisited((v) => (v.includes(location.pathname) ? v : [...v, location.pathname]));
  }, [page, location.pathname]);

  // Router-managed routes remount their scroll on every path change (the
  // keep-alive wrappers intentionally keep theirs).
  useEffect(() => {
    outletRef.current?.scrollTo({ top: 0 });
  }, [location.pathname]);

  const mountedPaths =
    page && !visited.includes(location.pathname) ? [...visited, location.pathname] : visited;

  // Padding lives on the wrappers, not on <main>: absolute children position
  // against the padding box, so a padded main would not inset them.
  const wrapperPad = `p-4 md:p-6 ${keyboardOpen ? 'pb-0' : 'pb-24 md:pb-6'}`;

  return (
    <div
      className="flex h-dvh"
      style={
        // Only while the keyboard is open: a persistent translate/height forces
        // a composited layer that iOS rasterizes below device scale (soft top bar).
        keyboardOpen && vvHeight
          ? {
              height: `${Math.round(vvHeight)}px`,
              transform: offsetTop ? `translateY(${offsetTop}px)` : undefined,
            }
          : undefined
      }
    >
      <Sidebar />
      <div className="flex-1 flex flex-col min-w-0 md:ml-56">
        <TopBar />
        {/* When the keyboard is open the shell already ends at the keyboard —
            zero bottom padding so the chat input sits flush on it. */}
        <main className="relative flex-1 min-h-0 overflow-hidden">
          {mountedPaths.map((p) => {
            const Page = KEEP_ALIVE_PAGES[p]!;
            const active = p === location.pathname;
            return (
              <div
                key={`${day}:${p}`}
                className={`absolute inset-0 overflow-y-auto ${wrapperPad}`}
                style={active ? undefined : { visibility: 'hidden' }}
              >
                <Page />
              </div>
            );
          })}
          {/* Non-keep-alive routes (account detail, unknown-path redirect) —
              mounted and unmounted by the router as usual. */}
          {!page && (
            <div ref={outletRef} className={`absolute inset-0 overflow-y-auto ${wrapperPad}`}>
              <Outlet />
            </div>
          )}
        </main>
      </div>
      {!keyboardOpen && <BottomNav />}
    </div>
  );
}
