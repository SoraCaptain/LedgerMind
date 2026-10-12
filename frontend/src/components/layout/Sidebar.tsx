import { NavLink } from 'react-router-dom';
import {
  LayoutDashboard,
  CreditCard,
  Wallet,
  BarChart3,
  BookOpen,
  PiggyBank,
  Tags,
  Bot,
} from 'lucide-react';

const links = [
  { to: '/', label: 'Dashboard', icon: LayoutDashboard, end: true },
  { to: '/transactions', label: 'Transactions', icon: CreditCard },
  { to: '/accounts', label: 'Accounts', icon: Wallet },
  { to: '/reports', label: 'Reports', icon: BarChart3 },
  { to: '/ledgers', label: 'Ledgers', icon: BookOpen },
  { to: '/categories', label: 'Categories', icon: Tags },
  { to: '/budgets', label: 'Budgets', icon: PiggyBank },
  { to: '/chat', label: 'AI Chat', icon: Bot },
];

export function Sidebar() {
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
              {l.label}
            </NavLink>
          );
        })}
      </nav>
    </aside>
  );
}
