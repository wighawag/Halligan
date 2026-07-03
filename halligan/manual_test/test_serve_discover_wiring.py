#!/usr/bin/env python
"""
test_serve_discover_wiring.py -- prove the request knobs (esp. `discover`) thread
from the HTTP POST body all the way into solve(), WITHOUT a browser, OpenAI, or a
live target. This is the guard for the "discover NOT taking effect" problem #1
("discover NOT taking effect"): it pins that serve.py reads `discover` from the
JSON body and passes discover=True to solve(), so a full-viewport fallback can
only ever come from discovery finding nothing live (the popup not open), never
from a lost flag.

It feeds serve._run_solve the EXACT body the iamhuman strategy builds for a page
(see iamhuman repo packages/playwright-driver/src/solve-strategy.ts + the
examples/basic requestOverrides): {cdpUrl, discover, watchSubmit, confirmNudge,
useCache}. solve() is monkeypatched to capture its kwargs (no real attach).

Run:
    PYTHONPATH=. .pixi/envs/default/bin/python manual_test/test_serve_discover_wiring.py
"""

from __future__ import annotations

import sys


def main() -> int:
    import iamhuman_solve
    import serve

    captured: dict = {}

    def fake_solve(**kwargs):
        captured.update(kwargs)
        # Mimic solve()'s {solved, detail} shape so _run_solve returns 200.
        return {"solved": None, "detail": "fake solve (wiring test)"}

    # serve._run_solve calls the `solve` name imported into the serve module.
    serve.solve = fake_solve  # type: ignore[assignment]

    # The body the iamhuman cdpHalliganStrategy POSTs per page (strategy defaults
    # {discover:true, watchSubmit:false} merged with the example's
    # requestOverrides {confirmNudge:true, useCache:false, discover:true}).
    body = {
        "cdpUrl": "http://127.0.0.1:9333",
        "discover": True,
        "watchSubmit": False,
        "confirmNudge": True,
        "useCache": False,
        "confirmClickRegion": True,
        "requireChallenge": True,
    }

    status, resp = serve._run_solve(body)

    failures = []
    if status != 200:
        failures.append(f"expected HTTP 200, got {status} ({resp})")
    if captured.get("discover") is not True:
        failures.append(f"discover did NOT reach solve(): got {captured.get('discover')!r}")
    if captured.get("confirm_nudge") is not True:
        failures.append(f"confirm_nudge lost: got {captured.get('confirm_nudge')!r}")
    if captured.get("use_cache") is not False:
        failures.append(f"use_cache lost: got {captured.get('use_cache')!r}")
    if captured.get("watch_submit") is not False:
        failures.append(f"watch_submit lost: got {captured.get('watch_submit')!r}")
    if captured.get("cdp_url") != "http://127.0.0.1:9333":
        failures.append(f"cdp_url lost: got {captured.get('cdp_url')!r}")
    if captured.get("confirm_click_region") is not True:
        failures.append(
            f"confirm_click_region lost: got {captured.get('confirm_click_region')!r}"
        )
    if captured.get("require_challenge") is not True:
        failures.append(
            f"require_challenge lost: got {captured.get('require_challenge')!r}"
        )

    # Also pin the DEFAULT: an omitted discover must default to False (so the flag
    # is genuinely load-bearing, not always-on).
    captured.clear()
    serve._run_solve({"cdpUrl": "http://127.0.0.1:9333"})
    if captured.get("discover") is not False:
        failures.append(
            f"omitted discover should default False, got {captured.get('discover')!r}"
        )
    if captured.get("confirm_click_region") is not None:
        failures.append(
            "omitted confirmClickRegion should default None (auto), got "
            f"{captured.get('confirm_click_region')!r}"
        )
    if captured.get("require_challenge") is not None:
        failures.append(
            "omitted requireChallenge should default None (auto), got "
            f"{captured.get('require_challenge')!r}"
        )

    if failures:
        for f in failures:
            print(f"[wiring] FAIL: {f}")
        return 1

    print(
        "[wiring] PASS: POST body -> serve._run_solve -> solve(): discover=True, "
        "confirm_nudge=True, use_cache=False, watch_submit=False, "
        "confirm_click_region=True all threaded; omitted discover defaults "
        "False and confirmClickRegion defaults None (auto)."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
