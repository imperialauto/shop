/** Tailwind v3 config for the prebuilt app/static/tw.css (see scripts/build_css.sh).
 *
 * Replaces the in-browser Play CDN. Preflight stays on (the default), so pages look the
 * same as they did with the CDN script.
 */
module.exports = {
  content: {
    relative: true, // paths below are from this file, not from where the build runs
    files: [
      './app/templates/**/*.html',
      './app/static/**/*.js',
      '!./app/static/vendor/**', // third-party code (htmx), not our class names
      './app/**/*.py',
    ],
  },
  // Classes whose names are put together at runtime (e.g. f"text-{color}-400"), so the
  // build can't see them in the source. Keep in step with SAFELIST in
  // tests/test_tailwind_build.py.
  safelist: [],
  theme: {
    extend: {
      colors: {
        // Brand names for the few Tailwind color classes templates use.
        gold: { 500: '#CBB06B', 400: '#B39545', 300: '#8C7434' },
        plum: { 900: '#16111C', 800: '#362E40', 700: '#463C52', 600: '#5A4E68' },
      },
    },
  },
  plugins: [],
};
