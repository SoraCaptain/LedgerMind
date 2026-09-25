import colors from 'tailwindcss/colors';

/**
 * Theme strategy: semantic tokens are driven by CSS variables defined in
 * src/index.css (`:root` = light, `.dark` = dark). The `dark:` variant works
 * via `darkMode: 'class'` (toggled on <html> by ThemeProvider).
 *
 * Remapped palette shades (gray ramp + accent 300/400s) exist so the SAME
 * utility classes (e.g. `text-green-400`, `text-gray-400`) meet contrast
 * requirements in both modes without dark: variants at every call site.
 *   - dark values  = default Tailwind palette (unchanged appearance)
 *   - light values = darkened equivalents (e.g. green-400 → green-600)
 */
const v = (name: string) => `rgb(var(--c-${name}) / <alpha-value>)`;

/** @type {import('tailwindcss').Config} */
export default {
  content: ['./index.html', './src/**/*.{js,ts,jsx,tsx}'],
  darkMode: 'class',
  theme: {
    extend: {
      height: { dvh: '100dvh' },
      colors: {
        surface: { DEFAULT: v('surface'), light: v('surface-light'), muted: v('surface-muted') },
        border: v('border'),
        gray: {
          50: v('gray-50'), 100: v('gray-100'), 200: v('gray-200'), 300: v('gray-300'),
          400: v('gray-400'), 500: v('gray-500'), 600: v('gray-600'), 700: v('gray-700'),
          800: v('gray-800'), 900: v('gray-900'),
        },
        // Accent shades used as text on themed surfaces — darkened in light mode.
        red: { ...colors.red, 300: v('red-300'), 400: v('red-400') },
        blue: { ...colors.blue, 300: v('blue-300'), 400: v('blue-400') },
        green: { ...colors.green, 400: v('green-400') },
        emerald: { ...colors.emerald, 400: v('emerald-400') },
        purple: { ...colors.purple, 400: v('purple-400') },
        yellow: { ...colors.yellow, 400: v('yellow-400') },
        orange: { ...colors.orange, 400: v('orange-400') },
        amber: { ...colors.amber, 400: v('amber-400') },
      },
    },
  },
  plugins: [],
};
