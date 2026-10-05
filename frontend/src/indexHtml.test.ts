/// <reference types="vitest/globals" />
import html from '../index.html?raw';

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
