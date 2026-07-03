#!/usr/bin/env python
"""
solve_one.py -- thin stdin/stdout JSON shell around iamhuman_solve.solve().

This is the SEAM. It contains NO solving logic: a future serve.py
(FastAPI/Flask POST /solve with the same JSON in/out) is a ~15-line wrapper over
the SAME solve() function. Keep it that way.

Contract:
    stdin  (one JSON object):
        {
          "cdpUrl": "http://127.0.0.1:9222",   # required
          "region": {"x":..,"y":..,"width":..,"height":..} | null,
          "targetId": "..." | null,
          "captchaType": "..." | null
        }

    stdout (EXACTLY one JSON object, nothing else):
        success: {"solved": true|false|null, "detail": "..."}
        error:   {"error": "..."}

    All logs go to stderr. Exit code:
        0  -> a completed attempt (even if solved is null/false)
        != 0 -> a hard error (bad input, CDP connect failure); stdout is {"error": ...}
"""

from __future__ import annotations

import sys
import json

# Importing iamhuman_solve pulls in the Halligan stack, which (upstream)
# constructs an OpenAI client at import time and therefore needs OPENAI_API_KEY
# (loaded from halligan/.env). If that fails we must still emit a single clean
# {"error": ...} JSON object on stdout rather than a raw traceback.
try:
    from iamhuman_solve import solve
except Exception as _import_err:  # pragma: no cover - exercised manually
    print(json.dumps({"error": f"failed to import solver: {_import_err}"}))
    sys.exit(1)


def _read_request() -> dict:
    raw = sys.stdin.read()
    if not raw or not raw.strip():
        raise ValueError("empty stdin; expected one JSON request object")
    try:
        req = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ValueError(f"stdin is not valid JSON: {e}") from e
    if not isinstance(req, dict):
        raise ValueError("stdin JSON must be an object")
    return req


def main() -> int:
    # --- Parse input (hard error on bad input) ---
    try:
        req = _read_request()
        cdp_url = req.get("cdpUrl")
        if not cdp_url or not isinstance(cdp_url, str):
            raise ValueError("'cdpUrl' is required and must be a string")
        region = req.get("region")
        if region is not None and not isinstance(region, dict):
            raise ValueError("'region' must be an object or null")
        target_id = req.get("targetId")
        captcha_type = req.get("captchaType")
        confirm_nudge = bool(req.get("confirmNudge", False))
        use_cache = bool(req.get("useCache", True))
        watch_submit = req.get("watchSubmit", None)  # None=auto, else bool
        if watch_submit is not None:
            watch_submit = bool(watch_submit)
        discover = bool(req.get("discover", False))
        confirm_click_region = req.get("confirmClickRegion", None)
        if confirm_click_region is not None:
            confirm_click_region = bool(confirm_click_region)
        require_challenge = req.get("requireChallenge", None)
        if require_challenge is not None:
            require_challenge = bool(require_challenge)
    except Exception as e:
        print(json.dumps({"error": str(e)}))
        return 2

    # --- Run the actual capability (all logic lives in solve()) ---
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
        # Hard error: e.g. CDP connect failure, non-Chromium engine.
        print(json.dumps({"error": str(e)}))
        return 1

    # --- Emit exactly one JSON object on stdout ---
    print(json.dumps({"solved": result.get("solved"), "detail": result.get("detail", "")}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
