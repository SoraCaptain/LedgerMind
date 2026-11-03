import { useEffect, useState } from 'react';
import { Download, X } from 'lucide-react';
import { useT } from '../../lib/i18n';
import { saveFile } from '../../lib/utils';

/**
 * Full-screen receipt image viewer (chat lightbox).
 *
 * - shows the cached thumbnail instantly; the full-size original (which can
 *   take a while over the tailscale relay) fades in when loaded;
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

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/80 p-4"
      onClick={() => close()}
    >
      <div className="relative max-w-full max-h-full" onClick={(e) => e.stopPropagation()}>
        <img
          src={thumbSrc}
          alt=""
          className={`max-w-full max-h-full object-contain rounded-lg shadow-2xl ${fullLoaded ? 'invisible' : 'visible opacity-60'}`}
        />
        <img
          src={url}
          alt={tr('imgv.fullAlt')}
          className="absolute inset-0 w-full h-full object-contain rounded-lg shadow-2xl"
          style={{ opacity: fullLoaded ? 1 : 0, transition: 'opacity 300ms ease' }}
          onLoad={() => setFullLoaded(true)}
        />
      </div>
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
    </div>
  );
}
