#!/usr/bin/env bash
#
# make_request.sh -- build the JSON request for solve_one.py by querying the
# running Chrome's DevTools endpoint for the active page target.
#
# Usage:
#   ./make_request.sh [PORT] [CAPTCHA_TYPE] > request.json
#
# Defaults: PORT=9222, CAPTCHA_TYPE=null (no cache, no /submit watch).
#
# It picks the first DevTools target of type "page" and uses its target id, so
# solve() drives exactly that tab. region is left null so solve() uses its
# best-effort full-viewport path (good enough for the local demo target; pass a
# region in the JSON yourself if you want to clip a specific area).
#
# Output goes to STDOUT (one JSON object); status notes go to STDERR.
set -euo pipefail

PORT="${1:-9222}"
CAPTCHA_TYPE="${2:-}"

DEVTOOLS_JSON="http://127.0.0.1:${PORT}/json"

if ! command -v curl >/dev/null 2>&1; then
  echo "ERROR: curl is required." >&2
  exit 1
fi

RAW="$(curl -fsS "$DEVTOOLS_JSON" 2>/dev/null || true)"
if [ -z "$RAW" ]; then
  echo "ERROR: could not reach Chrome DevTools at $DEVTOOLS_JSON." >&2
  echo "       Is launch_chrome_cdp.sh running on port $PORT?" >&2
  exit 1
fi

CDP_URL="http://127.0.0.1:${PORT}"

# Use python (available via the env) to pick the first page target + build JSON.
python3 - "$RAW" "$CDP_URL" "$CAPTCHA_TYPE" <<'PY'
import sys, json
raw, cdp_url, captcha_type = sys.argv[1], sys.argv[2], sys.argv[3]
targets = json.loads(raw)
pages = [t for t in targets if t.get("type") == "page"]
if not pages:
    sys.stderr.write("ERROR: no 'page' targets found in DevTools list.\n")
    sys.exit(1)
# Prefer a non-devtools, non-blank page if several exist.
def score(t):
    url = t.get("url", "")
    return (0 if url.startswith("devtools://") else 1,
            0 if url in ("about:blank", "") else 1)
pages.sort(key=score, reverse=True)
chosen = pages[0]
sys.stderr.write(f"[make_request] chosen target: {chosen.get('url','?')} "
                 f"(id {chosen.get('id')})\n")
req = {
    "cdpUrl": cdp_url,
    "region": None,
    "targetId": chosen.get("id"),
    "captchaType": captcha_type if captcha_type else None,
}
print(json.dumps(req, indent=2))
PY
