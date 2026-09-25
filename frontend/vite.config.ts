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
})
