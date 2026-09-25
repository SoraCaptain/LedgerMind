import { useState } from 'react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { api } from '../../lib/api';
import { useUserId, useUser, useAuth, type AuthUser } from '../../lib/auth';

interface Ledger {
  id: number;
  name: string;
  currency: string;
}

export function LedgerSwitcher({ compact = false }: { compact?: boolean }) {
  const qc = useQueryClient();
  const userId = useUserId();
  const user = useUser();
  const { updateUser } = useAuth();
  const { data: ledgers } = useQuery<Ledger[]>({ queryKey: ['ledgers'], queryFn: () => api.get<Ledger[]>(`/ledgers/?user_id=${userId}`) });

  // Optimistic local selection; falls back to the auth-context value (refreshed after every switch).
  const [pendingId, setPendingId] = useState<number | null>(null);
  const currentId = pendingId ?? user?.last_ledger_id ?? ledgers?.[0]?.id ?? 0;

  const switchLedger = useMutation({
    mutationFn: (ledgerId: number) => api.post(`/ledgers/switch?user_id=${userId}`, { ledger_id: ledgerId }),
    onSuccess: async () => {
      try {
        updateUser(await api.get<AuthUser>('/auth/me')); // keep context + localStorage in sync
      } catch {
        /* auth refresh failure is non-fatal for the switch itself */
      }
      setPendingId(null);
      qc.invalidateQueries();
    },
    onError: () => setPendingId(null),
  });

  return (
    <div className="flex items-center gap-2 min-w-0">
      {!compact && <span className="text-sm text-gray-400 hidden sm:inline">账本:</span>}
      <select
        className="bg-surface-light border border-border text-sm rounded px-2 py-1.5 focus:outline-none focus:border-blue-500 max-w-[50vw] md:max-w-none truncate"
        value={String(currentId)}
        disabled={switchLedger.isPending}
        onChange={(e) => {
          const id = Number(e.target.value);
          setPendingId(id);
          switchLedger.mutate(id);
        }}
      >
        {(ledgers || []).map((l: Ledger) => (
          <option key={l.id} value={l.id}>
            {l.name} ({l.currency})
          </option>
        ))}
      </select>
    </div>
  );
}
