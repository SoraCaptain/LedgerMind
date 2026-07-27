import { Outlet, NavLink } from 'react-router-dom';

const links = [
  { to: '/', label: 'Dashboard', icon: '📊' },
  { to: '/transactions', label: 'Transactions', icon: '💳' },
  { to: '/accounts', label: 'Accounts', icon: '🏦' },
  { to: '/reports', label: 'Reports', icon: '📈' },
  { to: '/ledgers', label: 'Ledgers', icon: '📒' },
  { to: '/budgets', label: 'Budgets', icon: '💰' },
  { to: '/chat', label: 'AI Chat', icon: '🤖' },
];

export function Sidebar() {
  return (
    <aside className="w-56 h-screen bg-surface border-r border-border flex flex-col fixed left-0 top-0">
      <div className="p-4 text-xl font-bold border-b border-border">💰 LedgerMind</div>
      <nav className="flex-1 p-2 space-y-1">
        {links.map((l) => (
          <NavLink
            key={l.to}
            to={l.to}
            end={l.to === '/'}
            className={({ isActive }) =>
              `flex items-center gap-3 px-3 py-2 rounded text-sm transition ${isActive ? 'bg-surface-light text-white font-medium' : 'text-gray-400 hover:text-white hover:bg-surface-light/50'}`
            }
          >
            <span>{l.icon}</span> {l.label}
          </NavLink>
        ))}
      </nav>
    </aside>
  );
}
