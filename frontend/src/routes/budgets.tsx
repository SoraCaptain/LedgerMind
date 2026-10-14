import { useState } from 'react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { api } from '../lib/api';
import { useT } from '../lib/i18n';

export function Budgets() {
  const tr = useT();
  const qc = useQueryClient();
  const [form, setForm] = useState({ total_limit: '', period: '202607' });

  const { data: budgets } = useQuery<any[]>({ queryKey: ['budgets'], queryFn: () => api.get('/budgets/') });
  // Note: budget endpoints are not yet implemented in backend — placeholder for now

  return (
    <div className="space-y-6">
      <h2 className="text-2xl font-bold">{tr('budget.title')}</h2>
      <div className="bg-surface-light border border-border rounded-lg p-6 text-center text-gray-400">
        <p className="text-lg mb-2">{tr('budget.comingSoon')}</p>
        <p className="text-sm">{tr('budget.blurb')}</p>
      </div>
    </div>
  );
}
