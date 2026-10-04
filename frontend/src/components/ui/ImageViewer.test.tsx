/// <reference types="vitest/globals" />
import { fireEvent, render, screen } from '@testing-library/react';
import { ImageViewer } from './ImageViewer';

/**
 * Regression tests for the chat image lightbox (2026-10-03 phone fixes):
 * - progressive load: the cached thumbnail renders instantly, the full-size
 *   original fades in on load (the 175KB original stalls on the tailscale
 *   relay — the viewer must never be blank while it loads);
 * - close/download buttons sit BELOW the status-bar touch dead zone
 *   (offset by env(safe-area-inset-top)) so they are tappable;
 * - the download link points at ?download=1 (attachment disposition).
 */

const URL = '/api/v1/upload/abc123.jpeg';

describe('ImageViewer', () => {
  it('renders the thumbnail layer immediately (before the full image loads)', () => {
    render(<ImageViewer url={URL} onClose={() => {}} />);
    const thumb = screen.getByAltText('');
    expect(thumb).toBeTruthy();
    expect(getComputedStyle(thumb as HTMLImageElement).visibility).not.toBe('hidden');
  });

  it('download link points at ?download=1 with the download attribute', () => {
    render(<ImageViewer url={URL} onClose={() => {}} />);
    const link = screen.getByLabelText('Download image').closest('a');
    expect(link?.getAttribute('href')).toBe(`${URL}?download=1`);
    expect(link?.hasAttribute('download')).toBe(true);
  });

  it('close button calls onClose', () => {
    let closed = false;
    render(<ImageViewer url={URL} onClose={() => { closed = true; }} />);
    fireEvent.click(screen.getByLabelText('Close image'));
    expect(closed).toBe(true);
  });

  it('buttons sit below the safe-area top (status-bar dead zone)', () => {
    render(<ImageViewer url={URL} onClose={() => {}} />);
    const bar = screen.getByLabelText('Download image').parentElement as HTMLElement;
    // jsdom may normalize the calc operand order — check both terms present
    const top = bar.style.top;
    expect(top).toContain('env(safe-area-inset-top)');
    expect(top).toContain('8px');
  });

  it('full layer becomes opaque after the image loads', () => {
    render(<ImageViewer url={URL} onClose={() => {}} />);
    const full = screen.getByAltText('Receipt full view');
    expect((full as HTMLImageElement).style.opacity).toBe('0');
    fireEvent.load(full);
    expect((full as HTMLImageElement).style.opacity).toBe('1');
  });
});
