#!/usr/bin/env bash
#
# launch_chrome_cdp.sh -- launch a real system Chrome with a CDP
# remote-debugging port, open a target URL, and print the CDP base URL that
# iamhuman_solve.solve() / solve_one.py can attach to.
#
# This mirrors how the real caller (iamhuman) launches system Chrome and then
# hands the CDP URL over to the solver. It is a MANUAL-TEST helper.
#
# Usage:
#   ./launch_chrome_cdp.sh [URL] [PORT]
#
# Defaults:
#   URL  = http://127.0.0.1:3334/hcaptcha/15   (local benchmark hCaptcha target;
#          run ./manual_test/run_benchmark_server.sh first)
#   PORT = 9222
#
# It leaves Chrome RUNNING in the foreground (Ctrl-C to stop). In another
# terminal, build the request and run the solver, e.g.:
#
#   cd halligan
#   ./manual_test/make_request.sh > manual_test/request.json
#   pixi run python solve_one.py < manual_test/request.json
#
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

URL="${1:-http://127.0.0.1:3334/hcaptcha/15}"
PORT="${2:-9222}"

# Pick a real system Chrome (the solver attaches over CDP, Chromium-only).
CHROME=""
for cand in google-chrome google-chrome-stable chromium chromium-browser; do
  if command -v "$cand" >/dev/null 2>&1; then CHROME="$(command -v "$cand")"; break; fi
done
if [ -z "$CHROME" ]; then
  echo "ERROR: no system Chrome/Chromium found on PATH." >&2
  exit 1
fi

# Throwaway, isolated profile so we never touch your real Chrome profile.
PROFILE_DIR="$(mktemp -d -t iamhuman-cdp-XXXXXX)"

cleanup() {
  echo "" >&2
  echo "[launch] cleaning up throwaway profile $PROFILE_DIR" >&2
  rm -rf "$PROFILE_DIR" 2>/dev/null || true
}
trap cleanup EXIT

echo "[launch] Chrome:  $CHROME" >&2
echo "[launch] URL:     $URL" >&2
echo "[launch] CDP port:$PORT" >&2
echo "[launch] profile: $PROFILE_DIR (throwaway)" >&2
echo "[launch] -> CDP base URL for the solver: http://127.0.0.1:${PORT}" >&2
echo "[launch] (leave this running; Ctrl-C to stop)" >&2
echo >&2

# --remote-allow-origins=* is required for Playwright connect_over_cdp on
# recent Chrome. Headful (no --headless) so you can SEE Halligan act and so the
# hCaptcha challenge renders like a real session. Remove "$URL" at the end if
# you prefer to navigate manually.
exec "$CHROME" \
  --remote-debugging-port="${PORT}" \
  --remote-allow-origins=* \
  --user-data-dir="${PROFILE_DIR}" \
  --no-first-run \
  --no-default-browser-check \
  --new-window \
  "$URL"
