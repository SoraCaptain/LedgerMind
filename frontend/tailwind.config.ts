/** @type {import('tailwindcss').Config} */
export default {
  content: ['./index.html', './src/**/*.{js,ts,jsx,tsx}'],
  darkMode: 'class',
  theme: {
    extend: {
      height: { dvh: '100dvh' },
      colors: {
        surface: { DEFAULT: '#0F172A', light: '#1E293B', muted: '#334155' },
        border: '#1E293B',
      },
    },
  },
  plugins: [],
}
