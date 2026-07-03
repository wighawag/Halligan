#!/usr/bin/env bash
#
# run_benchmark_server.sh -- run Halligan's bundled benchmark Flask app
# standalone (NO Docker, NO browser container). It serves self-contained, static
# CAPTCHA challenge pages (hCaptcha sample id 15, etc.) that ALWAYS render the
# image challenge, plus a /submit endpoint that reports authoritative success.
#
# This is the reliable step-A target: unlike a live hCaptcha (whose server-side
# risk scoring may skip the image challenge), the benchmark always shows it.
#
# Usage:
#   ./manual_test/run_benchmark_server.sh
#
# Serves on http://127.0.0.1:3334  (hCaptcha at /hcaptcha/15).
# Leave running; Ctrl-C to stop.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BENCH_DIR="$(cd "${HERE}/../../benchmark" && pwd)"

# Flask is not in halligan's pixi env, so run the server with a throwaway venv
# (only needs flask). We reuse a cached venv under the system temp dir.
VENV="${TMPDIR:-/tmp}/iamhuman-benchmark-venv"
if [ ! -x "${VENV}/bin/python" ]; then
  echo "[bench] creating venv at ${VENV} (one-time)" >&2
  python3 -m venv "${VENV}"
  "${VENV}/bin/pip" install --quiet --upgrade pip
  "${VENV}/bin/pip" install --quiet "flask==3.0.2"
fi

echo "[bench] serving Halligan benchmark from ${BENCH_DIR}" >&2
echo "[bench] hCaptcha challenge URL: http://127.0.0.1:3334/hcaptcha/15" >&2
echo "[bench] (leave running; Ctrl-C to stop)" >&2
echo >&2

cd "${BENCH_DIR}"
exec "${VENV}/bin/python" server.py
