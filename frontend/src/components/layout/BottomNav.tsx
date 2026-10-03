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
  PiggyBank,
  X,
} from 'lucide-react';
import { LedgerSwitcher } from '../ledger/LedgerSwitcher';

const tabs = [
  { to: '/', label: '首页', icon: LayoutDashboard, end: true },
  { to: '/transactions', label: '明细', icon: CreditCard },
  { to: '/accounts', label: '账户', icon: Wallet },
  { to: '/chat', label: 'AI', icon: Bot },
];

const moreLinks = [
  { to: '/reports', label: 'Reports 报表', icon: BarChart3 },
  { to: '/ledgers', label: 'Ledgers 账本', icon: BookOpen },
  { to: '/budgets', label: 'Budgets 预算', icon: PiggyBank },
];

export function BottomNav() {
  const [moreOpen, setMoreOpen] = useState(false);
  const location = useLocation();

  // Close the sheet whenever the route changes
  useEffect(() => {
    setMoreOpen(false);
  }, [location.pathname]);

  // One of the "more" routes is currently active
  const moreActive = moreLinks.some((l) => location.pathname.startsWith(l.to));

  return (
    <>
      {moreOpen && <MoreSheet onClose={() => setMoreOpen(false)} />}

      {/* In-flow bar (rendered as the last child of the shell's column): the
          shell is fixed inset-0, so this sits flush on the physical bottom
          edge in iOS standalone — fixed bottom-0 could land short of it.
          pb-safe keeps taps above the home-indicator zone. */}
      <nav className="md:hidden flex-none w-full bg-surface/95 backdrop-blur border-t border-border pb-safe">
        <div className="grid grid-cols-5 h-14">
          {tabs.map((t) => {
            const Icon = t.icon;
            return (
              <NavLink
                key={t.to}
                to={t.to}
                end={t.end}
                className={({ isActive }) =>
                  `flex flex-col items-center justify-center gap-0.5 text-[11px] transition-colors ${
                    isActive ? 'text-blue-400' : 'text-gray-500 active:text-gray-300'
                  }`
                }
              >
                <Icon className="w-5 h-5" />
                {t.label}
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
            更多
          </button>
        </div>
      </nav>
    </>
  );
}

function MoreSheet({ onClose }: { onClose: () => void }) {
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
          <span className="text-sm font-semibold text-gray-200">更多</span>
          <button
            onClick={onClose}
            className="p-2 -mr-2 text-gray-500 hover:text-gray-300 active:text-gray-100"
            aria-label="关闭"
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
                {l.label}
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
