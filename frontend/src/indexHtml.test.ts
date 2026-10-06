/// <reference types="vitest/globals" />
import html from '../index.html?raw';
import manifestRaw from '../public/manifest.json?raw';

// Standalone-shell invariants that keep the iOS top bar crisp: exactly one
// status-bar-style meta, and the page must never draw under the status bar.
const metas = (name: string) =>
  [...html.matchAll(new RegExp(`<meta[^>]*\\bname="${name}"[^>]*>`, 'g'))].map((m) => m[0]);

describe('index.html standalone shell', () => {
  it('declares exactly one status-bar-style and it is black-translucent (no system backing)', () => {
    const styles = metas('apple-mobile-web-app-status-bar-style');
    expect(styles).toHaveLength(1);
    expect(styles[0]).toContain('content="black-translucent"');
  });

  it('viewport opts into full-bleed cover so safe-area insets are real', () => {
    const viewports = metas('viewport');
    expect(viewports).toHaveLength(1);
    expect(viewports[0]).toContain('viewport-fit=cover');
  });

  it('remains a standalone-capable web app', () => {
    expect(metas('apple-mobile-web-app-capable')).toHaveLength(1);
  });
});

describe('web app manifest', () => {
  const manifest = JSON.parse(manifestRaw) as {
    start_url: string;
    scope: string;
    display: string;
    icons: { src: string; sizes: string; type: string }[];
  };

  it('is linked from the shell', () => {
    expect(html).toMatch(/<link[^>]*rel="manifest"[^>]*href="\/manifest\.json"/);
  });

  it('installs standalone at the app root with a raster icon', () => {
    expect(manifest.display).toBe('standalone');
    expect(manifest.start_url).toBe('/');
    expect(manifest.scope).toBe('/');
    expect(manifest.icons.length).toBeGreaterThan(0);
    expect(manifest.icons.every((i) => i.type === 'image/png' && /\d+x\d+/.test(i.sizes))).toBe(true);
  });
});
