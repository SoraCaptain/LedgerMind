/// <reference types="vitest/globals" />
import { StrictMode } from 'react';
import { render, screen, fireEvent, act } from '@testing-library/react';
import { MemoryRouter, Routes, Route } from 'react-router-dom';
import { AppShell } from './AppShell';

const vv = vi.hoisted(() => ({ state: { height: 0, offsetTop: 0, keyboardOpen: false } }));

vi.mock('../../lib/hooks', () => ({ useVisualViewport: () => vv.state }));
vi.mock('./Sidebar', () => ({ Sidebar: () => null }));
vi.mock('./TopBar', () => ({ TopBar: () => null }));
vi.mock('./BottomNav', () => ({ BottomNav: () => null }));
vi.mock('../../routes/dashboard', async () => ({
  Dashboard: (await import('./keepaliveProbes')).makeProbe('dashboard'),
}));
vi.mock('../../routes/transactions', async () => ({
  Transactions: (await import('./keepaliveProbes')).makeProbe('transactions'),
}));
vi.mock('../../routes/accounts', async () => ({
  Accounts: (await import('./keepaliveProbes')).makeProbe('accounts'),
}));
vi.mock('../../routes/reports', async () => ({
  Reports: (await import('./keepaliveProbes')).makeProbe('reports'),
}));
vi.mock('../../routes/ledgers', async () => ({
  Ledgers: (await import('./keepaliveProbes')).makeProbe('ledgers'),
}));
vi.mock('../../routes/budgets', async () => ({
  Budgets: (await import('./keepaliveProbes')).makeProbe('budgets'),
}));
vi.mock('../../routes/chat', async () => ({
  Chat: (await import('./keepaliveProbes')).makeProbe('chat'),
}));

// StrictMode double-fires effects — the registry must stay duplicate-free under
// it (regression: each page rendered twice, ghosted on screen).
function renderShell(initial = '/') {
  return render(
    <StrictMode>
      <MemoryRouter initialEntries={[initial]}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path="accounts/:id" element={<div data-testid="detail" />} />
            <Route path="*" element={<div data-testid="unknown" />} />
          </Route>
        </Routes>
      </MemoryRouter>
    </StrictMode>,
  );
}

const count = (name: string) => screen.getByTestId(`count-${name}`).textContent;
const inc = (name: string) => fireEvent.click(screen.getByTestId(`inc-${name}`));
const navigate = (id: string) => fireEvent.click(screen.getByTestId(id));
/** The keep-alive wrapper div owning this probe (visibility reflects active page). */
const wrapperOf = (name: string) => screen.getByTestId(`count-${name}`).parentElement as HTMLElement;

afterEach(() => {
  vi.useRealTimers();
});

describe('AppShell keep-alive', () => {
  it('keeps page state and mounts pages only after first visit', () => {
    renderShell('/');
    expect(screen.getByTestId('count-dashboard')).toBeVisible();
    expect(screen.queryByTestId('count-transactions')).toBeNull();

    inc('dashboard');
    inc('dashboard');
    expect(count('dashboard')).toBe('2');

    navigate('to-transactions');
    expect(count('transactions')).toBe('0');
    // Dashboard stays mounted but hidden, its state intact
    expect(wrapperOf('dashboard').style.visibility).toBe('hidden');
    expect(wrapperOf('transactions').style.visibility).toBe('');
    expect(count('dashboard')).toBe('2');

    navigate('to-dashboard');
    expect(count('dashboard')).toBe('2');
    expect(wrapperOf('dashboard').style.visibility).toBe('');
    expect(wrapperOf('transactions').style.visibility).toBe('hidden');
  });

  it('leaves outlet-routed pages (account detail) outside the registry', () => {
    renderShell('/');
    inc('dashboard');
    navigate('to-detail');
    expect(screen.getByTestId('detail')).toBeInTheDocument();
    // Nav page survives the outlet route untouched
    expect(wrapperOf('dashboard').style.visibility).toBe('hidden');
    expect(count('dashboard')).toBe('1');
    expect(screen.queryByTestId('detail')).toBeTruthy();
  });

  it('resets every page on a new local day', () => {
    vi.useFakeTimers({ now: new Date('2026-01-15T23:50:00') });
    renderShell('/');
    inc('dashboard');
    navigate('to-transactions');
    inc('transactions');
    navigate('to-dashboard');
    expect(count('dashboard')).toBe('1');

    act(() => {
      vi.setSystemTime(new Date('2026-01-16T00:10:00'));
      window.dispatchEvent(new Event('focus'));
    });

    // Day rollover: registry cleared, active page remounted with fresh state
    expect(count('dashboard')).toBe('0');
    expect(screen.queryByTestId('count-transactions')).toBeNull();
  });
});
