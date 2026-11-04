/// <reference types="vitest/globals" />
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { ImageViewer } from './ImageViewer';

/**
 * Regression tests for the chat image lightbox (2026-10-03 phone fixes):
 * - progressive load: the cached thumbnail renders instantly, the full-size
 *   original fades in on load (the 175KB original stalls on the tailscale
 *   relay — the viewer must never be blank while it loads);
 * - both image layers fit against the overlay's definite height directly —
 *   an auto-height wrapper breaks the max-height % chain (tall images render
 *   at natural height, top-stuck under the viewport);
 * - close/download buttons sit BELOW the status-bar touch dead zone
 *   (offset by env(safe-area-inset-top)) so they are tappable;
 * - the download button saves via fetch + share-sheet / blob anchor — a
 *   plain <a download> href navigates the iOS standalone-PWA webview to the
 *   file preview, which has no way back after the save-to-Files sheet;
 * - the full-size original sits inside a full-bleed pointer-events-none
 *   wrapper so its box hugs the fitted picture: backdrop taps still reach
 *   the overlay and close, while iOS long-press "存入相册" — which saves
 *   the img under the finger — targets the original, not the hidden thumb.
 */

const IMG_URL = '/api/v1/upload/abc123.jpeg';

// jsdom's Blob lacks the stream undici Response needs — stub the response
// shape saveFile consumes instead of constructing a real Response
const stubFetch = () =>
  vi.spyOn(globalThis, 'fetch').mockResolvedValue({
    ok: true,
    status: 200,
    blob: async () => new Blob(['img'], { type: 'image/jpeg' }),
  } as unknown as Response);

const stubNavigator = (props: Record<string, unknown>) => {
  for (const [k, v] of Object.entries(props))
    Object.defineProperty(navigator, k, { configurable: true, value: v });
};

afterEach(() => vi.restoreAllMocks());

describe('ImageViewer', () => {
  it('renders the thumbnail layer immediately, dimmed until the full image loads', () => {
    render(<ImageViewer url={IMG_URL} onClose={() => {}} />);
    const thumb = screen.getByAltText('');
    expect(thumb.classList.contains('opacity-60')).toBe(true);
    fireEvent.load(screen.getByAltText('票据大图'));
    expect(thumb.classList.contains('opacity-0')).toBe(true);
  });

  it('swaps hit-testing to the full image after load — long-press saves the original, not the thumb', () => {
    render(<ImageViewer url={IMG_URL} onClose={() => {}} />);
    const thumb = screen.getByAltText('') as HTMLElement;
    const full = screen.getByAltText('票据大图') as HTMLElement;
    const wrap = full.parentElement as HTMLElement;
    // the full img is picture-sized inside a full-bleed pe-none wrapper —
    // never a hittable inset-0 layer covering the backdrop. pointer-events
    // inherits, so the re-enable class on the img itself is load-bearing
    expect(wrap.classList.contains('pointer-events-none')).toBe(true);
    expect(full.className).not.toContain('absolute');
    expect(full.className).toContain('pointer-events-auto');
    // before load: the thumb is the hittable layer
    expect(thumb.classList.contains('invisible')).toBe(false);
    fireEvent.load(full);
    // after load: the thumb is fully out of hit-testing (opacity-0 alone
    // still hit-tests), the original takes the long-press / save callout
    expect(thumb.classList.contains('invisible')).toBe(true);
    expect(thumb.classList.contains('pointer-events-none')).toBe(true);
  });

  it('fits both layers against the overlay directly (no auto-height wrapper)', () => {
    render(<ImageViewer url={IMG_URL} onClose={() => {}} />);
    const overlay = screen.getByAltText('').parentElement as HTMLElement;
    // the overlay ports to document.body — an AppShell ancestor transform
    // (keyboard pinning) must never become the fixed containing block
    expect(overlay.parentElement).toBe(document.body);
    expect(overlay.className).toContain('fixed');
    // 100dvh keeps the overlay on the VISIBLE viewport — inset-0 alone spans
    // the iOS Safari layout viewport (content reads high when toolbars show)
    expect(overlay.className).toContain('h-[100dvh]');
    expect(overlay.className).toContain('flex');
    expect(overlay.className).toContain('items-center');
    // the thumb is a direct flex child of the definite-height overlay
    expect(screen.getByAltText('').className).toContain('max-h-full');
    const full = screen.getByAltText('票据大图');
    const wrap = full.parentElement as HTMLElement;
    // the wrapper is full-bleed with DEFINITE height (inset-0, not the
    // auto-height wrapper that broke the max-% chain) and never hittable
    expect(wrap.className).toContain('absolute');
    expect(wrap.className).toContain('inset-0');
    expect(wrap.className).toContain('pointer-events-none');
    expect(full.className).toContain('max-h-full');
  });

  it('tap on the image keeps the viewer open; tap on the backdrop closes it', () => {
    let closed = false;
    render(<ImageViewer url={IMG_URL} onClose={() => { closed = true; }} />);
    fireEvent.click(screen.getByAltText(''));
    expect(closed).toBe(false);
    // after load the full image takes the taps — it must also stop
    // propagation, or tapping the picture would close the viewer; its
    // wrapper is pe-none, so backdrop taps still reach the overlay
    // (jsdom cannot hit-test — the picture-sized-box classes are pinned
    // in the swap test)
    const full = screen.getByAltText('票据大图');
    fireEvent.load(full);
    fireEvent.click(full);
    expect(closed).toBe(false);
    const overlay = screen.getByAltText('').parentElement as HTMLElement;
    fireEvent.click(overlay);
    expect(closed).toBe(true);
  });

  it('download button opens the native share sheet with the fetched file (iOS path)', async () => {
    stubFetch();
    const share = vi.fn().mockResolvedValue(undefined);
    stubNavigator({ canShare: () => true, share });
    render(<ImageViewer url={IMG_URL} onClose={() => {}} />);
    fireEvent.click(screen.getByLabelText('下载图片'));
    await waitFor(() => expect(share).toHaveBeenCalledTimes(1));
    const file = share.mock.calls[0][0].files[0] as File;
    expect(file.name).toBe('abc123.jpeg');
    expect(file.type).toBe('image/jpeg');
  });

  it('download button falls back to a blob-URL anchor when sharing files is unavailable', async () => {
    stubFetch();
    stubNavigator({ canShare: undefined, share: undefined });
    // jsdom ships no URL.createObjectURL — stub the statics the fallback uses
    Object.defineProperty(URL, 'createObjectURL', { configurable: true, value: () => 'blob:mock' });
    Object.defineProperty(URL, 'revokeObjectURL', { configurable: true, value: () => {} });
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    render(<ImageViewer url={IMG_URL} onClose={() => {}} />);
    fireEvent.click(screen.getByLabelText('下载图片'));
    await waitFor(() => expect(click).toHaveBeenCalledTimes(1));
    const a = click.mock.instances[0] as unknown as HTMLAnchorElement;
    expect(a.getAttribute('href')).toBe('blob:mock');
    expect(a.download).toBe('abc123.jpeg');
  });

  it('close button calls onClose', () => {
    let closed = false;
    render(<ImageViewer url={IMG_URL} onClose={() => { closed = true; }} />);
    fireEvent.click(screen.getByLabelText('关闭图片'));
    expect(closed).toBe(true);
  });

  it('buttons sit below the safe-area top (status-bar dead zone)', () => {
    render(<ImageViewer url={IMG_URL} onClose={() => {}} />);
    const bar = screen.getByLabelText('下载图片').parentElement as HTMLElement;
    // jsdom may normalize the calc operand order — check both terms present
    const top = bar.style.top;
    expect(top).toContain('env(safe-area-inset-top)');
    expect(top).toContain('8px');
  });

  it('full layer becomes opaque after the image loads', () => {
    render(<ImageViewer url={IMG_URL} onClose={() => {}} />);
    const full = screen.getByAltText('票据大图');
    expect((full as HTMLImageElement).style.opacity).toBe('0');
    fireEvent.load(full);
    expect((full as HTMLImageElement).style.opacity).toBe('1');
  });
});
