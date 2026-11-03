/// <reference types="vitest/globals" />
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { ImageViewer } from './ImageViewer';

/**
 * Regression tests for the chat image lightbox (2026-10-03 phone fixes):
 * - progressive load: the cached thumbnail renders instantly, the full-size
 *   original fades in on load (the 175KB original stalls on the tailscale
 *   relay — the viewer must never be blank while it loads);
 * - close/download buttons sit BELOW the status-bar touch dead zone
 *   (offset by env(safe-area-inset-top)) so they are tappable;
 * - the download button saves via fetch + share-sheet / blob anchor — a
 *   plain <a download> href navigates the iOS standalone-PWA webview to the
 *   file preview, which has no way back after the save-to-Files sheet.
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
  it('renders the thumbnail layer immediately (before the full image loads)', () => {
    render(<ImageViewer url={IMG_URL} onClose={() => {}} />);
    const thumb = screen.getByAltText('');
    expect(thumb).toBeTruthy();
    expect(getComputedStyle(thumb as HTMLImageElement).visibility).not.toBe('hidden');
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
