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

  // iOS standalone-PWA quirk (measured via the debug overlay): the layout
  // viewport / ICB is innerHeight (812) even though the physical screen is
  // 874. Content laid out beyond the ICB gets CLIPPED (nav labels vanished
  // when the shell was sized 874), while the strip itself only paints the
  // body background — which matches the nav, so it reads as part of the bar.
  // Keep the shell at ICB size; keyboard-open pins to the visual viewport.

  return (
    <div
      className="fixed inset-0 flex"
      style={
        keyboardOpen && vvHeight
          ? {
              height: `${vvHeight}px`,
              transform: offsetTop ? `translateY(${offsetTop}px)` : undefined,
            }
          : undefined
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
            shell column it ends exactly where the shell (ICB) ends. The
            unpaintable dead strip below shows the body background, which
            matches the nav surface — visually seamless. */}
        {!keyboardOpen && <BottomNav />}
      </div>
    </div>
  );
}
