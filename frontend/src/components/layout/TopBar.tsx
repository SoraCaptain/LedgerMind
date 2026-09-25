import { useNavigate } from 'react-router-dom';
import { Clock, LogOut, Monitor, Moon, Sun } from 'lucide-react';
import { LedgerSwitcher } from '../ledger/LedgerSwitcher';
import { useAuth, useUser } from '../../lib/auth';
import { useTheme } from '../../lib/theme';

const THEME_ICONS = { light: Sun, dark: Moon, schedule: Clock, system: Monitor } as const;
// Tooltip describes what the NEXT click switches to (cycle: light → dark → schedule → system)
const THEME_LABELS = {
  light: '切换到深色模式',
  dark: '切换到定时自动（08:00 浅色 / 18:00 深色）',
  schedule: '切换到跟随系统',
  system: '切换到浅色模式',
} as const;

export function TopBar() {
  const { logout } = useAuth();
  const user = useUser();
  const navigate = useNavigate();
  const { mode, toggle } = useTheme();

  function onLogout() {
    logout();
    navigate('/login', { replace: true });
  }

  const ThemeIcon = THEME_ICONS[mode];

  return (
    <header className="h-12 md:h-14 border-b border-border flex items-center justify-between px-4 md:px-6 bg-surface flex-shrink-0">
      <h1 className="text-base md:text-lg font-semibold">LedgerMind</h1>
      <div className="flex items-center gap-2 md:gap-4 min-w-0">
        <LedgerSwitcher />
        <button
          onClick={toggle}
          title={THEME_LABELS[mode]}
          aria-label={THEME_LABELS[mode]}
          className="p-1.5 rounded-md text-gray-400 hover:text-gray-100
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
            <span className="hidden md:inline text-sm text-gray-400 max-w-24 truncate">
              {user.name || user.phone}
            </span>
            <button
              onClick={onLogout}
              title="退出登录"
              aria-label="退出登录"
              className="p-1.5 rounded-md text-gray-400 hover:text-red-400
                         hover:bg-surface-light transition-colors"
            >
              <LogOut className="w-4 h-4" />
            </button>
          </div>
        )}
      </div>
    </header>
  );
}
