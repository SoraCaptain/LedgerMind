import { NavLink } from 'react-router-dom';
import {
  LayoutDashboard,
  CreditCard,
  Wallet,
  BarChart3,
  BookOpen,
  PiggyBank, CalendarClock,
  Tags,
  Bot,
} from 'lucide-react';
import { useT } from '../../lib/i18n';
import type { TfKey } from '../../lib/i18n';

const links: { to: string; labelKey: TfKey; icon: typeof Wallet; end?: boolean }[] = [
  { to: '/', labelKey: 'nav.dashboard', icon: LayoutDashboard, end: true },
  { to: '/transactions', labelKey: 'nav.transactions', icon: CreditCard },
  { to: '/accounts', labelKey: 'nav.accounts', icon: Wallet },
  { to: '/reports', labelKey: 'nav.reports', icon: BarChart3 },
  { to: '/ledgers', labelKey: 'nav.ledgers', icon: BookOpen },
  { to: '/categories', labelKey: 'nav.categories', icon: Tags },
  { to: '/budgets', labelKey: 'nav.budgets', icon: PiggyBank },
  { to: '/scheduled', labelKey: 'nav.scheduled', icon: CalendarClock },
  { to: '/chat', labelKey: 'nav.chat', icon: Bot },
];

export function Sidebar() {
  const tr = useT();
  return (
    <aside className="hidden md:flex w-56 inset-y-0 bg-surface border-r border-border flex-col fixed left-0">
      {/* Mirrors the TopBar structure (fixed h-14 bar + border on the container):
       * border-box would take the 1px out of h-14 and put this line a pixel high */}
      <div className="border-b border-border">
        <div className="flex h-14 items-center px-4 text-xl font-bold">💰 LedgerMind</div>
      </div>
      <nav className="flex-1 p-2 space-y-1">
        {links.map((l) => {
          const Icon = l.icon;
          return (
            <NavLink
              key={l.to}
              to={l.to}
              end={l.end}
              className={({ isActive }) =>
                `flex items-center gap-3 px-3 py-2 rounded text-sm transition ${
                  isActive
                    ? 'bg-surface-light text-gray-100 font-medium'
                    : 'text-gray-400 hover:text-gray-100 hover:bg-surface-light/50'
                }`
              }
            >
              <Icon className="w-4 h-4" />
              {tr(l.labelKey)}
            </NavLink>
          );
        })}
      </nav>
    </aside>
  );
}
