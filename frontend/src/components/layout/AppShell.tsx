import { useEffect, useRef } from 'react';
import { Outlet, useLocation } from 'react-router-dom';
import { Sidebar } from './Sidebar';
import { TopBar } from './TopBar';
import { BottomNav } from './BottomNav';
import { useVisualViewport } from '../../lib/hooks';
import { DebugViewport } from './DebugViewport'; // TEMP: diagnostic overlay

export function AppShell() {
  const mainRef = useRef<HTMLElement>(null);
  const location = useLocation();
  const { height: vvHeight, offsetTop, keyboardOpen } = useVisualViewport();
  // Pin the shell to the visual viewport only while the keyboard is open —
  // at rest iOS standalone PWAs report a vv height ≠ the layout viewport,
  // and following it would leave a gap at the bottom of the screen.

  // Scroll main back to top on route change (mobile scroll is page-level)
  useEffect(() => {
    mainRef.current?.scrollTo({ top: 0 });
  }, [location.pathname]);

  return (
    <div
      // Pinned to all edges of the layout viewport: immune to document scroll,
      // and to dvh/innerHeight quirks in standalone PWAs where 100dvh can be
      // shorter than the physical screen (leaves a gap at the bottom).
      // When the keyboard opens, the inline height overrules bottom (CSS
      // over-constrained rule) and shrinks the shell to the visual viewport.
      className="fixed inset-0 flex"
      style={
        keyboardOpen && vvHeight
          ? {
              height: `${vvHeight}px`,
              // Follow the visual viewport when iOS scrolls it within the layout viewport
              transform: offsetTop ? `translateY(${offsetTop}px)` : undefined,
            }
          : undefined
      }
    >
      <Sidebar />
      <div className="flex-1 flex flex-col min-w-0 md:ml-56">
        <TopBar />
        {/* When the keyboard is open the shell already ends at the keyboard —
            zero bottom padding so the chat input sits flush on it.
            pb-safe: on notched phones keep scrolled content clear of the
            home-indicator zone below the (in-flow) bottom nav. */}
        <main
          ref={mainRef}
          className={`flex-1 overflow-auto p-4 md:p-6 pb-safe ${keyboardOpen ? 'pb-0' : ''}`}
        >
          <Outlet />
        </main>
        {/* In-flow bottom nav (was fixed bottom-0): the shell itself is pinned
            inset-0 to the physical edges, so a flow child is GUARANTEED flush
            with the bottom — no iOS standalone fixed-viewport quirks. */}
        {!keyboardOpen && <BottomNav />}
      </div>
      <DebugViewport />
    </div>
  );
}
