import { BrowserRouter, Routes, Route } from 'react-router-dom';
import { AppShell } from './components/layout/AppShell';
import { Dashboard } from './routes/dashboard';
import { Transactions } from './routes/transactions';
import { Accounts } from './routes/accounts';
import { AccountDetail } from './routes/account-detail';
import { Reports } from './routes/reports';
import { Ledgers } from './routes/ledgers';
import { Budgets } from './routes/budgets';
import { Chat } from './routes/chat';

export function App() {
  return (
    <BrowserRouter>
      <Routes>
        <Route element={<AppShell />}>
          <Route index element={<Dashboard />} />
          <Route path="transactions" element={<Transactions />} />
          <Route path="accounts" element={<Accounts />} />
          <Route path="accounts/:id" element={<AccountDetail />} />
          <Route path="reports" element={<Reports />} />
          <Route path="ledgers" element={<Ledgers />} />
          <Route path="budgets" element={<Budgets />} />
          <Route path="chat" element={<Chat />} />
        </Route>
      </Routes>
    </BrowserRouter>
  );
}
