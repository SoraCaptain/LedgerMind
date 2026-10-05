import { useNavigate } from 'react-router-dom';
import { LogOut, Moon, Sun } from 'lucide-react';
import { LedgerSwitcher } from '../ledger/LedgerSwitcher';
import { useAuth, useUser } from '../../lib/auth';
import { useTheme } from '../../lib/theme';

// Tooltip describes what the NEXT click switches to
const THEME_LABELS = {
  light: '切换到深色模式',
  dark: '切换到浅色模式',
} as const;

// Tiny build marker: near-invisible in daily use (10px, gray-500), but clearly
// legible in screenshots — settles "is the phone running the new bundle?"
// disputes instantly (cached PWA/Safari/WeChat webview all look identical).
// Bump this whenever a phone-side rendering fix needs verification.
const BUILD = 'b2';

export function TopBar() {
  const { logout } = useAuth();
  const user = useUser();
  const navigate = useNavigate();
  const { mode, toggle } = useTheme();

  function onLogout() {
    logout();
    navigate('/login', { replace: true });
  }

  const ThemeIcon = mode === 'light' ? Sun : Moon;

  return (
    // pt-safe is a no-op today (viewport-fit=cover was removed from index.html,
    // so env(safe-area-inset-top) = 0) but keeps the controls below the status
    // bar if cover ever comes back for a full-bleed design.
    // No translateZ/antialiased compositing hacks: on iOS a forced layer here
    // can rasterize at the wrong scale and CAUSE blurry text (the opposite of
    // the intended fix). Solid bg-surface, no backdrop-blur, no transform —
    // that's what keeps this bar crisp.
    <header className="pt-safe border-b border-border bg-surface flex-shrink-0">
      <div className="h-12 md:h-14 flex items-center justify-between px-4 md:px-6">
        <h1 className="text-base md:text-lg font-semibold text-gray-100">
          LedgerMind
          <span className="ml-1.5 text-[10px] font-normal font-mono text-gray-500 select-none align-middle">
            {BUILD}
          </span>
        </h1>
        <div className="flex items-center gap-2 md:gap-4 min-w-0">
          <LedgerSwitcher />
          <button
            onClick={toggle}
            title={THEME_LABELS[mode]}
            aria-label={THEME_LABELS[mode]}
            className="p-1.5 rounded-md text-gray-300 hover:text-gray-100
                       hover:bg-surface-light transition-colors"
          >
            <ThemeIcon className="w-4 h-4" />
          </button>
          {user && (
            <div className="flex items-center gap-2 pl-2 border-l border-border">
              <span
                className="w-7 h-7 rounded-full bg-blue-600 text-white text-xs font-semibold
                              flex items-center justify-center flex-shrink-0"
                title={user.phone}
              >
                {(user.name || user.phone).slice(0, 1).toUpperCase()}
              </span>
              <span className="hidden md:inline text-sm text-gray-300 max-w-24 truncate">
                {user.name || user.phone}
              </span>
              <button
                onClick={onLogout}
                title="退出登录"
                aria-label="退出登录"
                className="p-1.5 rounded-md text-gray-300 hover:text-red-400
                           hover:bg-surface-light transition-colors"
              >
                <LogOut className="w-4 h-4" />
              </button>
            </div>
          )}
        </div>
      </div>
    </header>
  );
}
