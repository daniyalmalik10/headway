#!/usr/bin/env bash
# Publish the page and a recorded demo to Cloudflare Pages. Run `wrangler login` first.
#   ./scripts/deploy_pages.sh [demo-dir]      (default: demo)
#   PAGES_PROJECT=name   Pages project to deploy to (default: headway)
#   DRY_RUN=1            only build dist/pages
#   ALLOW_SIM=1          publish a simulator recording (the page says so in its banner)
set -euo pipefail
cd "$(dirname "$0")/.."
demo=${1:-demo}
[[ -f "$demo/meta.json" ]] || { echo "no demo in $demo; run \`headway export-demo\` first" >&2; exit 1; }
if ! grep -q '"source":"vbb"' "$demo/meta.json" && [[ -z "${ALLOW_SIM:-}" ]]; then
  echo "$demo was recorded from the simulator, not VBB; set ALLOW_SIM=1 to publish it" >&2; exit 1
fi
out=dist/pages
rm -rf "$out" && mkdir -p "$out"
cp -R src/headway/api/static/. "$out/"
cp -R "$demo" "$out/demo"
echo "built $out ($(du -sh "$out" | cut -f1))"
[[ -n "${DRY_RUN:-}" ]] && exit 0
npx --yes wrangler@4 pages deploy "$out" --project-name "${PAGES_PROJECT:-headway}" --branch main
