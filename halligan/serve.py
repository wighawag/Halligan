#!/usr/bin/env python
"""
serve.py -- HTTP RPC wrapper exposing Halligan's solve() over POST /solve.

This is the "trivially promotable to an HTTP RPC server later" half of the
contract. It is the SAME seam as solve_one.py, just over HTTP instead of
stdin/stdout: it contains NO solving logic and calls the SAME solve() function.

It deliberately uses ONLY the Python standard library (http.server) so it adds
no dependencies to the pixi env. If you later want FastAPI/Flask, the body of
the handler is literally `solve(**request)` -> the swap is mechanical.

Endpoints:
    GET  /health  -> 200 {"status": "ok"}
    POST /solve   -> same JSON in/out as solve_one.py:
        request  (body): {"cdpUrl": "...", "region": {...}|null,
                          "targetId": "..."|null, "captchaType": "..."|null,
                          "confirmNudge": false}
        response 200   : {"solved": true|false|null, "detail": "..."}
        response 400   : {"error": "..."}   (bad input)
        response 502   : {"error": "..."}   (CDP connect / engine / hard error)

Why threaded + sync: solve() uses the Playwright SYNC API, so we run a threading
HTTP server and call solve() directly in the handler thread. One challenge solve
is long-running; concurrency is bounded by however many worker threads you want
(default: one solve at a time is usually what you want against a single browser,
but ThreadingHTTPServer will accept concurrent requests).

Run:
    pixi run python serve.py            # binds 127.0.0.1:8754 by default
    pixi run python serve.py --host 0.0.0.0 --port 9000

All logs go to stderr (same discipline as the CLI).

NOTE on env: importing solve pulls in the Halligan stack, which constructs an
OpenAI client at import time and needs OPENAI_API_KEY (from halligan/.env). To
serve a LOCAL VLM, set HALLIGAN_VLM_* and import the shim first (see
manual_test/run_local_vlm.py) -- a local-VLM serve variant is left as a thin
follow-up; this file is the canonical OpenAI-path server.
"""

from __future__ import annotations

import sys
import json
import argparse
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Importing the solver pulls in the Halligan stack (needs OPENAI_API_KEY via
# halligan/.env). Surface an import failure as a clear startup error, not a
# stack trace mid-request.
try:
    from iamhuman_solve import solve
except Exception as _import_err:  # pragma: no cover - exercised manually
    sys.stderr.write(f"serve.py: failed to import solver: {_import_err}\n")
    raise

# Opt-in DEBUG: when HALLIGAN_DEBUG_SHOTDIR (or HALLIGAN_DEBUG=1) is set, enable
# the screenshot-saving + on-page overlay hooks so a live integration solve can
# be inspected after the fact (where did each select()/NEXT click land?). This is
# a runtime monkeypatch on action_tools; with the env unset it is byte-identical
# upstream behaviour. serve_local.py reuses this same main()/Handler, so it picks
# this up too. See iamhuman_debug.py.
def _maybe_enable_debug() -> None:
    import os
    shotdir = os.environ.get("HALLIGAN_DEBUG_SHOTDIR")
    if not (shotdir or os.environ.get("HALLIGAN_DEBUG") == "1"):
        return
    try:
        import iamhuman_debug
        # presubmit_pause 0 by default in the integration (the app's loop is tight
        # and a long pause risks the set expiring); the operator can still set it.
        pause = float(os.environ.get("HALLIGAN_DEBUG_PRESUBMIT_PAUSE", "0") or 0)
        iamhuman_debug.enable(select_delay=0.0, presubmit_pause=pause,
                              overlay=True, shotdir=shotdir)
    except Exception as e:  # pragma: no cover
        sys.stderr.write(f"serve.py: could not enable debug hooks: {e}\n")


logger = logging.getLogger("iamhuman_serve")
if not logger.handlers:
    _h = logging.StreamHandler(stream=sys.stderr)
    _h.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
    logger.addHandler(_h)
logger.setLevel(logging.INFO)


def _run_solve(payload: dict) -> tuple[int, dict]:
    """
    Validate input and call solve(). Returns (http_status, body_dict).

    Mirrors solve_one.py's seam exactly:
      - bad input            -> (400, {"error": ...})
      - hard error in solve  -> (502, {"error": ...})   (CDP/engine/setup)
      - completed attempt    -> (200, {"solved": ..., "detail": ...})
    """
    if not isinstance(payload, dict):
        return 400, {"error": "request body must be a JSON object"}

    cdp_url = payload.get("cdpUrl")
    if not cdp_url or not isinstance(cdp_url, str):
        return 400, {"error": "'cdpUrl' is required and must be a string"}

    region = payload.get("region")
    if region is not None and not isinstance(region, dict):
        return 400, {"error": "'region' must be an object or null"}

    target_id = payload.get("targetId")
    captcha_type = payload.get("captchaType")
    confirm_nudge = bool(payload.get("confirmNudge", False))
    use_cache = bool(payload.get("useCache", True))
    watch_submit = payload.get("watchSubmit", None)  # None=auto, else bool
    if watch_submit is not None:
        watch_submit = bool(watch_submit)
    discover = bool(payload.get("discover", False))
    # Tri-state: None=auto (default), else bool.
    confirm_click_region = payload.get("confirmClickRegion", None)
    if confirm_click_region is not None:
        confirm_click_region = bool(confirm_click_region)
    require_challenge = payload.get("requireChallenge", None)
    if require_challenge is not None:
        require_challenge = bool(require_challenge)

    try:
        result = solve(
            cdp_url=cdp_url,
            region=region,
            target_id=target_id,
            captcha_type=captcha_type,
            confirm_nudge=confirm_nudge,
            use_cache=use_cache,
            watch_submit=watch_submit,
            discover=discover,
            confirm_click_region=confirm_click_region,
            require_challenge=require_challenge,
        )
    except Exception as e:
        # Hard error: CDP connect failure, non-Chromium engine, setup failure.
        logger.error("solve() hard error: %s", e)
        return 502, {"error": str(e)}

    return 200, {"solved": result.get("solved"), "detail": result.get("detail", "")}


class Handler(BaseHTTPRequestHandler):
    server_version = "iamhuman-serve/1.0"

    def _send(self, status: int, body: dict) -> None:
        data = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):  # route access logs to our logger/stderr
        logger.info("%s - %s", self.address_string(), fmt % args)

    def do_GET(self):
        if self.path.rstrip("/") == "/health":
            self._send(200, {"status": "ok"})
        else:
            self._send(404, {"error": f"not found: {self.path}"})

    def do_POST(self):
        if self.path.rstrip("/") != "/solve":
            self._send(404, {"error": f"not found: {self.path}"})
            return

        # Read body
        try:
            length = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            self._send(400, {"error": "invalid Content-Length"})
            return
        raw = self.rfile.read(length) if length > 0 else b""

        if not raw.strip():
            self._send(400, {"error": "empty body; expected one JSON request object"})
            return
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as e:
            self._send(400, {"error": f"body is not valid JSON: {e}"})
            return

        status, body = _run_solve(payload)
        self._send(status, body)


def main() -> int:
    ap = argparse.ArgumentParser(description="Halligan solve() over HTTP.")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8754)
    args = ap.parse_args()

    _maybe_enable_debug()
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    logger.info("iamhuman serve listening on http://%s:%d (POST /solve, GET /health)",
                args.host, args.port)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        logger.info("shutting down")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
