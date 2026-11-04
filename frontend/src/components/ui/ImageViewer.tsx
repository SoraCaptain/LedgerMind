import { useEffect, useState } from 'react';
import { createPortal } from 'react-dom';
import { Download, X } from 'lucide-react';
import { useT } from '../../lib/i18n';
import { saveFile } from '../../lib/utils';

/**
 * Full-screen receipt image viewer (chat lightbox).
 *
 * - shows the cached thumbnail instantly; the full-size original (which can
 *   take a while over the tailscale relay) fades in when loaded;
 * - both image layers fit against the overlay's definite height directly —
 *   an auto-height wrapper breaks the max-height % chain (tall images render
 *   at natural height, top-stuck under the viewport);
 * - the overlay height is 100dvh: plain inset-0 spans the iOS Safari LAYOUT
 *   viewport, which sits taller than the visible area while toolbars are
 *   shown — centered content then reads high;
 * - the overlay portals to document.body — a transform on any AppShell
 *   ancestor (keyboard-open shell pinning) hijacks fixed positioning into
 *   that ancestor's box and leaves the image high after the keyboard lifts.
 * - long-press the image for the native iOS save sheet, or tap 下载;
 * - close/download buttons sit BELOW the status-bar touch dead zone —
 *   top-4 in a viewport-fit=cover standalone PWA lands under the status
 *   bar, where taps never reach the page.
 */
export function ImageViewer({ url, onClose }: { url: string; onClose: () => void }) {
  const tr = useT();
  // true once the full-size image has finished loading in the viewer
  const [fullLoaded, setFullLoaded] = useState(false);
  useEffect(() => setFullLoaded(false), [url]);

  const sep = url.includes('?') ? '&' : '?';
  const thumbSrc = `${url}${sep}size=thumb`;

  const close = () => { onClose(); setFullLoaded(false); };

  return createPortal(
    <div
      className="fixed inset-0 h-[100dvh] z-50 flex items-center justify-center bg-black/80"
      onClick={() => close()}
    >
      <img
        src={thumbSrc}
        alt=""
        className={`max-w-full max-h-full object-contain rounded-lg shadow-2xl ${fullLoaded ? 'opacity-0' : 'opacity-60'}`}
        onClick={(e) => e.stopPropagation()}
      />
      <img
        src={url}
        alt={tr('imgv.fullAlt')}
        className="absolute inset-0 w-full h-full object-contain pointer-events-none"
        style={{ opacity: fullLoaded ? 1 : 0, transition: 'opacity 300ms ease' }}
        onLoad={() => setFullLoaded(true)}
      />
      <div
        className="absolute right-3 flex items-center gap-2"
        style={{
          top: 'calc(env(safe-area-inset-top) + 8px)',
          right: 'calc(env(safe-area-inset-right) + 12px)',
        }}
      >
        <button
          className="p-2 rounded-full bg-white/10 text-white hover:bg-white/20"
          aria-label={tr('imgv.download')}
          title={tr('imgv.download')}
          onClick={(e) => { e.stopPropagation(); void saveFile(url).catch(console.error); }}
        >
          <Download className="w-5 h-5" />
        </button>
        <button
          className="p-2 rounded-full bg-white/10 text-white hover:bg-white/20"
          aria-label={tr('imgv.close')}
          onClick={() => close()}
        >
          <X className="w-5 h-5" />
        </button>
      </div>
    </div>,
    document.body,
  );
}
