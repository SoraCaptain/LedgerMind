import { BrowserRouter, Routes, Route, Navigate } from 'react-router-dom';
import { Loader2 } from 'lucide-react';
import { AuthProvider, useAuth } from './lib/auth';
import { AppShell } from './components/layout/AppShell';
import { Dashboard } from './routes/dashboard';
import { Login } from './routes/login';
import { Transactions } from './routes/transactions';
import { Accounts } from './routes/accounts';
import { AccountDetail } from './routes/account-detail';
import { Reports } from './routes/reports';
import { Ledgers } from './routes/ledgers';
import { Budgets } from './routes/budgets';
import { Chat } from './routes/chat';

/** Gates all app routes: wait for token validation, then require a logged-in user. */
function RequireAuth({ children }: { children: React.ReactNode }) {
  const { user, initializing } = useAuth();
  if (initializing) {
    return (
      <div className="h-dvh flex items-center justify-center bg-surface text-gray-400">
        <Loader2 className="w-6 h-6 animate-spin" />
      </div>
    );
  }
  return user ? <>{children}</> : <Navigate to="/login" replace />;
}

export function App() {
  return (
    <AuthProvider>
      <BrowserRouter>
        <Routes>
          <Route path="/login" element={<Login />} />
          <Route
            element={
              <RequireAuth>
                <AppShell />
              </RequireAuth>
            }
          >
            <Route index element={<Dashboard />} />
            <Route path="transactions" element={<Transactions />} />
            <Route path="accounts" element={<Accounts />} />
            <Route path="accounts/:id" element={<AccountDetail />} />
            <Route path="reports" element={<Reports />} />
            <Route path="ledgers" element={<Ledgers />} />
            <Route path="budgets" element={<Budgets />} />
            <Route path="chat" element={<Chat />} />
          </Route>
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      </BrowserRouter>
    </AuthProvider>
  );
}
