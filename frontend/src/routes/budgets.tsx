import { useState } from 'react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { api } from '../lib/api';
import { useUserId } from '../lib/auth';

export function Budgets() {
  const qc = useQueryClient();
  const userId = useUserId();
  const [form, setForm] = useState({ total_limit: '', period: '202607' });

  const { data: budgets } = useQuery<any[]>({ queryKey: ['budgets'], queryFn: () => api.get(`/budgets/?user_id=${userId}`) });
  // Note: budget endpoints are not yet implemented in backend — placeholder for now

  return (
    <div className="space-y-6">
      <h2 className="text-2xl font-bold">💰 Budgets</h2>
      <div className="bg-surface-light border border-border rounded-lg p-6 text-center text-gray-400">
        <p className="text-lg mb-2">📋 Budget management coming soon</p>
        <p className="text-sm">Set monthly budgets, track spending by category, and get alerts when you exceed your limits.</p>
      </div>
    </div>
  );
}
