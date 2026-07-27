import { LedgerSwitcher } from '../ledger/LedgerSwitcher';

export function TopBar() {
  return (
    <header className="h-14 border-b border-border flex items-center justify-between px-6 bg-surface">
      <h1 className="text-lg font-semibold">LedgerMind</h1>
      <LedgerSwitcher />
    </header>
  );
}
