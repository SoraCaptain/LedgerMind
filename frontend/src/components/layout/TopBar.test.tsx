/// <reference types="vitest/globals" />
import { fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { TopBar } from './TopBar';
import { ThemeProvider } from '../../lib/theme';

/**
 * Regression tests for the iOS "hazy top bar" saga (2026-10-05):
 * Chromium renders the bar crisp and high-contrast, so the haze came from
 * iOS-environment compositing, not the design. We lock in the invariants
 * that keep it that way:
 * - NO forced compositing on the header (translateZ / antialiased hacks
 *   can rasterize at the wrong scale on iOS and CAUSE blur);
 * - solid bg-surface with a plain border — no translucent backdrop-blur
 *   veils over the text.
 */

vi.mock('../../lib/auth', () => ({
  useAuth: () => ({ logout: vi.fn() }),
  useUser: () => ({ id: 1, name: 'Test', phone: '+8521' }),
}));
vi.mock('./ProfileDialog', () => ({
  ProfileDialog: () => <div data-testid="profile-dialog" />,
}));

function renderTopBar() {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <ThemeProvider>
      <QueryClientProvider client={qc}>
        <MemoryRouter>
          <TopBar />
        </MemoryRouter>
      </QueryClientProvider>
    </ThemeProvider>,
  );
}

describe('TopBar', () => {
  it('renders the LedgerMind title inside a header', () => {
    renderTopBar();
    const heading = screen.getByRole('heading', { level: 1, name: /LedgerMind/ });
    expect(heading).toBeTruthy();
    expect(heading.closest('header')).toBeTruthy();
  });

  it('uses a solid surface background — no backdrop-blur veil', () => {
    renderTopBar();
    const header = document.querySelector('header') as HTMLElement;
    const cls = header.className;
    expect(cls).toContain('bg-surface');
    expect(cls).not.toContain('backdrop-blur');
    expect(cls).not.toContain('bg-surface/');
  });

  it('pads below the status-bar glass bleed (iOS-26 white fade regression)', () => {
    renderTopBar();
    const cls = (document.querySelector('header') as HTMLElement).className;
    expect(cls).toContain('env(safe-area-inset-top)_+_24pt');
    expect(cls).toContain('md:pt-0');
  });

  it('carries no forced-compositing hacks (iOS raster-blur regression)', () => {
    renderTopBar();
    const cls = (document.querySelector('header') as HTMLElement).className;
    expect(cls).not.toContain('translateZ');
    expect(cls).not.toContain('[transform');
    expect(cls).not.toContain('will-change');
    expect(cls).not.toContain('antialiased');
  });

  it('title uses the strong text role', () => {
    renderTopBar();
    const heading = screen.getByRole('heading', { level: 1, name: /LedgerMind/ });
    expect(heading.className).toContain('text-gray-100');
    // gray-100 is the STRONG role (slate-900 light / slate-100 dark) — the
    // h1 must never fall back to a washed gray on any theme.
    expect(heading.textContent).toBe('LedgerMind');
  });

  it('chrome controls use the medium text role, not the muted one', () => {
    renderTopBar();
    const buttons = document.querySelectorAll('header button');
    expect(buttons.length).toBeGreaterThan(0);
    for (const b of Array.from(buttons)) {
      expect(b.className).not.toContain('text-gray-400');
      expect(b.className).not.toContain('text-gray-500');
      expect(b.className).not.toContain('text-gray-600');
    }
  });

  // The Sidebar brand row mirrors this bar's height (h-14) so the two
  // border-b dividers stay collinear — change one without the other and they step.
  it('pins the bar height the Sidebar brand row mirrors (divider alignment)', () => {
    renderTopBar();
    const bar = document.querySelector('header > div') as HTMLElement;
    expect(bar.className).toContain('md:h-14');
    // the border belongs to the header, outside the fixed-height bar
    expect(bar.className).not.toMatch(/\bborder-b\b/);
    expect(document.querySelector('header')?.className).toMatch(/\bborder-b\b/);
  });

  // Language toggle — tooltip names the NEXT language; aria names the action
  it('renders a language toggle whose tooltip flips after clicking', () => {
    renderTopBar();
    const btn = screen.getByRole('button', { name: '切换语言' });
    expect(btn.getAttribute('title')).toBe('切换到 English');
    fireEvent.click(btn);
    // re-query: same action name, tooltip now offering to switch back
    const back = screen.getByRole('button', { name: 'Switch language' });
    expect(back.getAttribute('title')).toBe('Switch to 中文');
    // restore for other tests in this file (module store is file-scoped)
    fireEvent.click(back);
  });

  it('opens the profile dialog when the avatar/name area is clicked', () => {
    renderTopBar();
    expect(screen.queryByTestId('profile-dialog')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '编辑资料' }));
    expect(screen.getByTestId('profile-dialog')).toBeTruthy();
  });
});
