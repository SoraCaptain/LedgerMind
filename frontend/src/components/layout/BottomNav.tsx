import { useEffect, useState } from 'react';
import { NavLink, useLocation } from 'react-router-dom';
import {
  LayoutDashboard,
  CreditCard,
  Wallet,
  Bot,
  Menu,
  BarChart3,
  BookOpen,
  PiggyBank, CalendarClock,
  Tags,
  X,
} from 'lucide-react';
import { LedgerSwitcher } from '../ledger/LedgerSwitcher';
import { useT } from '../../lib/i18n';
import type { TfKey } from '../../lib/i18n';

const tabs: { to: string; labelKey: TfKey; icon: typeof Wallet; end?: boolean }[] = [
  { to: '/', labelKey: 'nav.dashboard', icon: LayoutDashboard, end: true },
  { to: '/transactions', labelKey: 'nav.transactions', icon: CreditCard },
  { to: '/accounts', labelKey: 'nav.accounts', icon: Wallet },
  { to: '/chat', labelKey: 'nav.chat', icon: Bot },
];

const moreLinks: { to: string; labelKey: TfKey; icon: typeof Wallet }[] = [
  { to: '/reports', labelKey: 'nav.reports', icon: BarChart3 },
  { to: '/ledgers', labelKey: 'nav.ledgers', icon: BookOpen },
  { to: '/categories', labelKey: 'nav.categories', icon: Tags },
  { to: '/budgets', labelKey: 'nav.budgets', icon: PiggyBank },
  { to: '/scheduled', labelKey: 'nav.scheduled', icon: CalendarClock },
];

export function BottomNav() {
  const [moreOpen, setMoreOpen] = useState(false);
  const location = useLocation();
  const tr = useT();

  // Close the sheet whenever the route changes
  useEffect(() => {
    setMoreOpen(false);
  }, [location.pathname]);

  // One of the "more" routes is currently active
  const moreActive = moreLinks.some((l) => location.pathname.startsWith(l.to));

  return (
    <>
      {moreOpen && <MoreSheet onClose={() => setMoreOpen(false)} />}

      <nav className="md:hidden fixed bottom-0 inset-x-0 z-40 bg-surface/95 backdrop-blur border-t border-border pb-safe">
        <div className="grid grid-cols-5 h-14">
          {tabs.map((tab) => {
            const Icon = tab.icon;
            return (
              <NavLink
                key={tab.to}
                to={tab.to}
                end={tab.end}
                className={({ isActive }) =>
                  `flex flex-col items-center justify-center gap-0.5 text-[11px] transition-colors ${
                    isActive ? 'text-blue-400' : 'text-gray-500 active:text-gray-300'
                  }`
                }
              >
                <Icon className="w-5 h-5" />
                {tr(tab.labelKey)}
              </NavLink>
            );
          })}
          <button
            onClick={() => setMoreOpen((v) => !v)}
            className={`flex flex-col items-center justify-center gap-0.5 text-[11px] transition-colors ${
              moreActive ? 'text-blue-400' : 'text-gray-500 active:text-gray-300'
            }`}
          >
            <Menu className="w-5 h-5" />
            {tr('common.more')}
          </button>
        </div>
      </nav>
    </>
  );
}

function MoreSheet({ onClose }: { onClose: () => void }) {
  const tr = useT();
  return (
    <div className="md:hidden">
      {/* Backdrop */}
      <div
        className="fixed inset-0 z-40 bg-black/50 animate-fade-in"
        onClick={onClose}
        aria-hidden
      />
      {/* Sheet */}
      <div className="fixed bottom-0 inset-x-0 z-50 bg-surface border-t border-border rounded-t-2xl p-4 pb-safe-lg animate-slide-up">
        <div className="flex items-center justify-between mb-3">
          <span className="text-sm font-semibold text-gray-200">{tr('common.more')}</span>
          <button
            onClick={onClose}
            className="p-2 -mr-2 text-gray-500 hover:text-gray-300 active:text-gray-100"
            aria-label={tr('common.close')}
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        <div className="space-y-1 mb-4">
          {moreLinks.map((l) => {
            const Icon = l.icon;
            return (
              <NavLink
                key={l.to}
                to={l.to}
                className={({ isActive }) =>
                  `flex items-center gap-3 px-3 py-3 rounded-lg text-sm transition-colors ${
                    isActive
                      ? 'bg-surface-light text-gray-100 font-medium'
                      : 'text-gray-400 active:bg-surface-light/60'
                  }`
                }
              >
                <Icon className="w-4 h-4" />
                {tr(l.labelKey)}
              </NavLink>
            );
          })}
        </div>

        <div className="border-t border-border pt-3">
          <LedgerSwitcher compact />
        </div>
      </div>
    </div>
  );
}
