#!/usr/bin/env bash
# Rebuilds app/static/tw.css, the prebuilt Tailwind stylesheet that replaced the in-browser
# Play CDN (cdn.tailwindcss.com). The file is committed; Railway does not run this.
#
# Rerun it, and commit the new app/static/tw.css, whenever you:
#   - add or change a Tailwind class (text-*, bg-*, flex, p-4, md:..., etc.) in a template,
#     a static .js file, or HTML built in Python;
#   - change tailwind.config.js (brand colors, safelist).
# tests/test_tailwind_build.py fails when a template uses a Tailwind class that tw.css lacks,
# which usually means this script wasn't rerun.
#
# Needs Node/npx on your machine (not on the server). Usage: scripts/build_css.sh
set -euo pipefail

TAILWIND_VERSION="3.4.19"  # Tailwind v3, the same major version as the old Play CDN
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

# No -i: the default input is "@tailwind base; @tailwind components; @tailwind utilities;",
# the same CSS the Play CDN generated.
npx --yes "tailwindcss@${TAILWIND_VERSION}" \
  --config tailwind.config.js \
  --output app/static/tw.css \
  --minify

echo "Built app/static/tw.css ($(wc -c < app/static/tw.css) bytes). Commit it with your template change."
