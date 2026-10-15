import { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Languages, LogOut, Moon, Sun } from 'lucide-react';
import { LedgerSwitcher } from '../ledger/LedgerSwitcher';
import { useAuth, useUser } from '../../lib/auth';
import { useTheme } from '../../lib/theme';
import { toggleLang, useT } from '../../lib/i18n';
import { ProfileDialog } from './ProfileDialog';

export function TopBar() {
  const { logout } = useAuth();
  const user = useUser();
  const navigate = useNavigate();
  const { mode, toggle } = useTheme();
  const tr = useT();
  const [profileOpen, setProfileOpen] = useState(false);

  function onLogout() {
    logout();
    navigate('/login', { replace: true });
  }

  const ThemeIcon = mode === 'light' ? Sun : Moon;

  return (
    // Pad chrome below the iOS-26 status-bar glass bleed (~25pt past the
    // inset; md:pt-0 on desktop). Never force transforms/layers here — an
    // iOS layer rasterized at the wrong scale blurs this bar.
    <header className="pt-[calc(env(safe-area-inset-top)_+_24pt)] md:pt-0 border-b border-border bg-surface flex-shrink-0">
      <div className="h-12 md:h-14 flex items-center justify-between px-4 md:px-6">
        <h1 className="text-base md:text-lg font-semibold text-gray-100">
          LedgerMind
        </h1>
        <div className="flex items-center gap-2 md:gap-4 min-w-0">
          <LedgerSwitcher />
          {/* Language toggle — tooltip names the language the next click switches to */}
          <button
            onClick={toggleLang}
            title={tr('topbar.toLang')}
            aria-label={tr('topbar.toggleLang')}
            className="p-1.5 rounded-md text-gray-300 hover:text-gray-100
                       hover:bg-surface-light transition-colors"
          >
            <Languages className="w-4 h-4" />
          </button>
          <button
            onClick={toggle}
            title={mode === 'light' ? tr('topbar.toDark') : tr('topbar.toLight')}
            aria-label={tr('topbar.toggleTheme')}
            className="p-1.5 rounded-md text-gray-300 hover:text-gray-100
                       hover:bg-surface-light transition-colors"
          >
            <ThemeIcon className="w-4 h-4" />
          </button>
          {user && (
            <div className="flex items-center gap-2 pl-2 border-l border-border">
              <button
                onClick={() => setProfileOpen(true)}
                title={tr('profile.edit')}
                aria-label={tr('profile.edit')}
                className="flex items-center gap-2 p-1 pr-2 rounded-md
                           hover:bg-surface-light transition-colors min-w-0"
              >
                {user.avatar ? (
                  <img
                    src={user.avatar}
                    alt=""
                    title={user.phone}
                    className="w-7 h-7 rounded-full object-cover flex-shrink-0"
                  />
                ) : (
                  <span
                    className="w-7 h-7 rounded-full bg-blue-600 text-white text-xs font-semibold
                                  flex items-center justify-center flex-shrink-0"
                    title={user.phone}
                  >
                    {(user.name || user.phone).slice(0, 1).toUpperCase()}
                  </span>
                )}
                <span className="hidden md:inline text-sm text-gray-300 max-w-24 truncate">
                  {user.name || user.phone}
                </span>
              </button>
              <button
                onClick={onLogout}
                title={tr('topbar.logout')}
                aria-label={tr('topbar.logout')}
                className="p-1.5 rounded-md text-gray-300 hover:text-red-400
                           hover:bg-surface-light transition-colors"
              >
                <LogOut className="w-4 h-4" />
              </button>
            </div>
          )}
        </div>
      </div>
      {profileOpen && <ProfileDialog onClose={() => setProfileOpen(false)} />}
    </header>
  );
}
