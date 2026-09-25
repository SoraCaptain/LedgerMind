import { LedgerSwitcher } from '../ledger/LedgerSwitcher';

export function TopBar() {
  return (
    <header className="h-12 md:h-14 border-b border-border flex items-center justify-between px-4 md:px-6 bg-surface flex-shrink-0">
      <h1 className="text-base md:text-lg font-semibold">LedgerMind</h1>
      <LedgerSwitcher />
    </header>
  );
}
