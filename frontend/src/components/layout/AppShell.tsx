import { useEffect, useRef } from 'react';
import { Outlet, useLocation } from 'react-router-dom';
import { Sidebar } from './Sidebar';
import { TopBar } from './TopBar';
import { BottomNav } from './BottomNav';
import { useVisualViewport } from '../../lib/hooks';

export function AppShell() {
  const mainRef = useRef<HTMLElement>(null);
  const location = useLocation();
  const { height: vvHeight, offsetTop, keyboardOpen } = useVisualViewport();

  // Scroll main back to top on route change (mobile scroll is page-level)
  useEffect(() => {
    mainRef.current?.scrollTo({ top: 0 });
  }, [location.pathname]);

  // iOS standalone-PWA bug: with black-translucent + viewport-fit=cover the
  // web view spans the FULL screen, but innerHeight/100dvh/vv height report
  // screen-minus-status-bar (812 vs 874) — sizing the shell from them leaves
  // a dead strip at the physical bottom. outerHeight reports the truth.
  const restHeight =
    typeof window !== 'undefined'
      ? Math.max(window.innerHeight, window.outerHeight || 0)
      : 0;

  return (
    <div
      // Keyboard open: shrink to the visual viewport and follow it within the
      // layout viewport. At rest: pin to the physical screen (see above).
      className="fixed top-0 left-0 right-0 flex"
      style={
        keyboardOpen && vvHeight
          ? {
              height: `${vvHeight}px`,
              transform: offsetTop ? `translateY(${offsetTop}px)` : undefined,
            }
          : { height: `${restHeight}px` }
      }
    >
      <Sidebar />
      <div className="flex-1 flex flex-col min-w-0 md:ml-56">
        <TopBar />
        {/* Keyboard open: the shell ends at the keyboard — zero bottom padding
            so the chat input sits flush on it.
            At rest: pb-safe keeps scrolled content clear of the home-indicator
            zone below the in-flow bottom nav. */}
        <main
          ref={mainRef}
          className={`flex-1 overflow-auto p-4 md:p-6 pb-safe ${keyboardOpen ? 'pb-0' : ''}`}
        >
          <Outlet />
        </main>
        {/* In-flow bottom nav (was fixed bottom-0): as the last child of the
            shell column it ends exactly where the shell ends — the physical
            bottom edge. pb-safe keeps taps above the home indicator. */}
        {!keyboardOpen && <BottomNav />}
      </div>
    </div>
  );
}
