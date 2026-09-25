import { createContext, useCallback, useContext, useEffect, useMemo, useState } from 'react';
import type { ReactNode } from 'react';
import { api } from './api';

export interface AuthUser {
  id: number;
  phone: string;
  name: string | null;
  base_currency: string;
  last_ledger_id: number | null;
}

interface AuthResponse {
  token: string;
  expires_in: number;
  user: AuthUser;
}

interface AuthContextValue {
  user: AuthUser | null;
  /** True until the stored token has been validated against /auth/me. */
  initializing: boolean;
  login: (phone: string, password: string) => Promise<void>;
  register: (phone: string, password: string, name?: string) => Promise<void>;
  logout: () => void;
  /** Update the cached user (e.g. after last_ledger_id changes server-side). */
  updateUser: (u: AuthUser) => void;
}

const TOKEN_KEY = 'lm_token';
const USER_KEY = 'lm_user';

const AuthContext = createContext<AuthUser | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<AuthUser | null>(() => {
    try {
      const raw = localStorage.getItem(USER_KEY);
      return raw ? (JSON.parse(raw) as AuthUser) : null;
    } catch {
      return null;
    }
  });
  const [initializing, setInitializing] = useState<boolean>(() => !!localStorage.getItem(TOKEN_KEY));

  const persist = useCallback((token: string, u: AuthUser) => {
    localStorage.setItem(TOKEN_KEY, token);
    localStorage.setItem(USER_KEY, JSON.stringify(u));
    setUser(u);
  }, []);

  const clear = useCallback(() => {
    localStorage.removeItem(TOKEN_KEY);
    localStorage.removeItem(USER_KEY);
    setUser(null);
  }, []);

  const updateUser = useCallback((u: AuthUser) => {
    localStorage.setItem(USER_KEY, JSON.stringify(u));
    setUser(u);
  }, []);

  // Validate any persisted token once on mount; drop it if stale/invalid.
  useEffect(() => {
    const token = localStorage.getItem(TOKEN_KEY);
    if (!token) return;
    api
      .get<AuthUser>('/auth/me')
      .then((u) => {
        localStorage.setItem(USER_KEY, JSON.stringify(u));
        setUser(u);
      })
      .catch(() => clear())
      .finally(() => setInitializing(false));
  }, [clear]);

  const login = useCallback(
    async (phone: string, password: string) => {
      const r = await api.post<AuthResponse>('/auth/login', { phone, password });
      persist(r.token, r.user);
    },
    [persist],
  );

  const register = useCallback(
    async (phone: string, password: string, name?: string) => {
      const r = await api.post<AuthResponse>('/auth/register', { phone, password, name: name || undefined });
      persist(r.token, r.user);
    },
    [persist],
  );

  const logout = useCallback(() => {
    clear();
    // Drop all cached queries so the next login doesn't see the previous user's data.
    void import('./queryClient').then(({ queryClient }) => queryClient.clear());
  }, [clear]);

  const value = useMemo<AuthContextValue>(
    () => ({ user, initializing, login, register, logout, updateUser }),
    [user, initializing, login, register, logout, updateUser],
  );

  // Separate contexts so useUser() can be a non-null assertion of membership.
  return (
    <AuthContext.Provider value={user}>
      <AuthActionsContext.Provider value={value}>{children}</AuthActionsContext.Provider>
    </AuthContext.Provider>
  );
}

const AuthActionsContext = createContext<AuthContextValue | null>(null);

/** Current user (null when logged out). */
export function useUser(): AuthUser | null {
  return useContext(AuthContext);
}

/** Auth actions + state. */
export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthActionsContext);
  if (!ctx) throw new Error('useAuth must be used inside <AuthProvider>');
  return ctx;
}

/** Current user's id — only call this inside <RequireAuth> routes. */
export function useUserId(): number {
  const user = useContext(AuthContext);
  if (!user) throw new Error('useUserId called without an authenticated user');
  return user.id;
}
