import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  plugins: [react()],
  server: {
    host: '0.0.0.0',
    port: 5173,
    allowedHosts: ['ledgermind', 'ledgermind.tail2712a5.ts.net'],
    proxy: {
      '/api': 'http://localhost:8008',
    },
  },
  // Production-build preview for the phone / tailscale path: serves dist/ (a
  // few bundled files instead of dev-mode's per-module waterfall over VPN).
  // Keep dist fresh with:  npx vite build --watch
  preview: {
    host: '0.0.0.0',
    port: 4173,
    allowedHosts: ['ledgermind', 'ledgermind.tail2712a5.ts.net'],
    proxy: {
      '/api': 'http://localhost:8008',
    },
  },
})
