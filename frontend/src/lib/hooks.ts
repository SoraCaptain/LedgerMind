import { useEffect, useState } from 'react';

/** True when viewport is below the md breakpoint (768px) — i.e. mobile layout. */
export function useIsMobile(breakpoint = 768): boolean {
  const [isMobile, setIsMobile] = useState(
    () => typeof window !== 'undefined' && window.matchMedia(`(max-width: ${breakpoint - 1}px)`).matches,
  );

  useEffect(() => {
    const mq = window.matchMedia(`(max-width: ${breakpoint - 1}px)`);
    const onChange = (e: MediaQueryListEvent) => setIsMobile(e.matches);
    mq.addEventListener('change', onChange);
    return () => mq.removeEventListener('change', onChange);
  }, [breakpoint]);

  return isMobile;
}

/** Tracks the visual viewport (shrinks when the on-screen keyboard opens).
 *  `height`/`offsetTop` let the app shell pin itself to what the user actually
 *  sees; `keyboardOpen` gates chrome like the bottom nav. All zeros when the
 *  API is unavailable or on pointer-fine (desktop) devices. */
export function useVisualViewport() {
  const coarse =
    typeof window !== 'undefined' &&
    (window.matchMedia('(pointer: coarse)').matches || navigator.maxTouchPoints > 0);
  const [state, setState] = useState({ height: 0, offsetTop: 0, keyboardOpen: false });

  useEffect(() => {
    const vv = window.visualViewport;
    if (!vv || !coarse) return;

    let raf = 0;
    const update = () => {
      cancelAnimationFrame(raf);
      raf = requestAnimationFrame(() => {
        const keyboardOpen = vv.height < window.innerHeight - 120;
        // The shell already matches the visual viewport; any document scroll
        // iOS made to reveal the input would double-offset it — normalize it.
        if (keyboardOpen && window.scrollY !== 0) window.scrollTo(0, 0);
        setState({ height: vv.height, offsetTop: vv.offsetTop, keyboardOpen });
      });
    };

    update();
    vv.addEventListener('resize', update);
    vv.addEventListener('scroll', update);
    return () => {
      cancelAnimationFrame(raf);
      vv.removeEventListener('resize', update);
      vv.removeEventListener('scroll', update);
    };
  }, [coarse]);

  return state;
}
