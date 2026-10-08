/// <reference types="vitest/globals" />
import { render } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { AppShell } from './AppShell';

const vv = vi.hoisted(() => ({ state: { height: 0, offsetTop: 0, keyboardOpen: false } }));

vi.mock('../../lib/hooks', () => ({ useVisualViewport: () => vv.state }));
vi.mock('./Sidebar', () => ({ Sidebar: () => null }));
vi.mock('./TopBar', () => ({ TopBar: () => null }));
vi.mock('./BottomNav', () => ({ BottomNav: () => null }));
// AppShell mounts the nav pages itself (keep-alive registry) — stub them out
vi.mock('../../routes/dashboard', () => ({ Dashboard: () => null }));
vi.mock('../../routes/transactions', () => ({ Transactions: () => null }));
vi.mock('../../routes/accounts', () => ({ Accounts: () => null }));
vi.mock('../../routes/reports', () => ({ Reports: () => null }));
vi.mock('../../routes/ledgers', () => ({ Ledgers: () => null }));
vi.mock('../../routes/budgets', () => ({ Budgets: () => null }));
vi.mock('../../routes/chat', () => ({ Chat: () => null }));

function renderShell() {
  return render(
    <MemoryRouter>
      <Routes>
        <Route path="/" element={<AppShell />} />
      </Routes>
    </MemoryRouter>,
  );
}

const shell = () => document.querySelector('.h-dvh') as HTMLElement;

describe('AppShell compositing', () => {
  it('carries NO inline height/transform at rest (iOS raster-blur regression)', () => {
    vv.state = { height: 812.3, offsetTop: 5, keyboardOpen: false };
    renderShell();
    expect(shell().getAttribute('style')).toBeNull();
  });

  it('pins to the visual viewport only while the keyboard is open', () => {
    vv.state = { height: 400.6, offsetTop: 120, keyboardOpen: true };
    renderShell();
    expect(shell().style.height).toBe('401px');
    expect(shell().style.transform).toBe('translateY(120px)');
  });

  it('omits the translate when the visual viewport is not offset', () => {
    vv.state = { height: 400, offsetTop: 0, keyboardOpen: true };
    renderShell();
    expect(shell().style.height).toBe('400px');
    expect(shell().style.transform).toBe('');
  });
});
