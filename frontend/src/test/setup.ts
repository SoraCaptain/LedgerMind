import '@testing-library/jest-dom/vitest';

// jsdom lacks scroll APIs; components that programmatically scroll in
// effects (AppShell route change) would otherwise throw during tests.
if (!Element.prototype.scrollTo) {
  Element.prototype.scrollTo = () => {};
}

// Node ≥22 defines an inactive `localStorage` global (needs
// --localstorage-file) that shadows jsdom's — give tests a working one.
if (!globalThis.localStorage) {
  const store = new Map<string, string>();
  Object.defineProperty(globalThis, 'localStorage', {
    configurable: true,
    value: {
      getItem: (k: string) => store.get(k) ?? null,
      setItem: (k: string, v: string) => void store.set(k, String(v)),
      removeItem: (k: string) => void store.delete(k),
      clear: () => store.clear(),
    },
  });
}
