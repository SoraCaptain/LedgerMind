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

  return (
    <div
      className="flex h-dvh"
      style={
        // Only while the keyboard is open: a persistent translate/height forces
        // a composited layer that iOS rasterizes below device scale (soft top bar).
        keyboardOpen && vvHeight
          ? {
              height: `${Math.round(vvHeight)}px`,
              transform: offsetTop ? `translateY(${offsetTop}px)` : undefined,
            }
          : undefined
      }
    >
      <Sidebar />
      <div className="flex-1 flex flex-col min-w-0 md:ml-56">
        <TopBar />
        {/* When the keyboard is open the shell already ends at the keyboard —
            zero bottom padding so the chat input sits flush on it. */}
        <main
          ref={mainRef}
          className={`flex-1 overflow-auto p-4 md:p-6 ${keyboardOpen ? 'pb-0' : 'pb-24 md:pb-6'}`}
        >
          <Outlet />
        </main>
      </div>
      {!keyboardOpen && <BottomNav />}
    </div>
  );
}
