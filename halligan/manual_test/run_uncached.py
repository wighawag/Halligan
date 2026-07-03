#!/usr/bin/env python
"""
run_uncached.py -- MANUAL test driver: run solve() with the cache DISABLED so
the real GPT-4o stages do the reasoning (the true "Halligan figures it out"
path), while STILL watching /submit so we get authoritative success against the
benchmark target.

It does this without touching committed code, via two monkeypatches:
  1. _load_cache -> None         : forces stage1/2/3 to run via the agent.
  2. the stage-3 runner          : force the /submit watch on (normally gated to
                                   benchmark-style cache runs only).

Usage:
    pixi run python manual_test/run_uncached.py < manual_test/request.json
(reads the same request JSON as solve_one.py; captchaType is ignored for cache
but still echoed.)
"""

from __future__ import annotations

import sys
import json

import iamhuman_solve
from iamhuman_solve import get_observation, solution_composition, SUBMIT_WAIT_MS


def _force_uncached_with_submit_watch(page, agent, frames, objective, cache,
                                      captcha_type, detail_parts):
    """Always run stage3 via the agent AND always watch /submit (bounded)."""
    def do_stage3():
        solution_composition(agent, frames, objective)
        detail_parts.append("stage3: agent (forced uncached)")

    try:
        with page.expect_response(
            lambda r: "/submit" in r.url, timeout=SUBMIT_WAIT_MS
        ) as response_info:
            do_stage3()
        data = response_info.value.json()
        solved = data.get("solved", None)
        detail_parts.append(f"/submit observed: solved={solved}")
        return solved
    except Exception:
        detail_parts.append(
            f"no /submit within {SUBMIT_WAIT_MS}ms; treating as unknown (null)"
        )
        return None


def main() -> int:
    req = json.loads(sys.stdin.read())

    # Patch 1: disable cache -> uncached agent stages.
    iamhuman_solve._load_cache = lambda captcha_type: None
    # Patch 2: force /submit watch even though no cache was loaded.
    iamhuman_solve._run_stage3_and_maybe_observe_submit = _force_uncached_with_submit_watch

    print("[uncached] cache disabled; stages will run via GPT-4o agent",
          file=sys.stderr)
    print("[uncached] /submit watch forced on for authoritative result",
          file=sys.stderr)

    result = iamhuman_solve.solve(
        cdp_url=req["cdpUrl"],
        region=req.get("region"),
        target_id=req.get("targetId"),
        captcha_type=req.get("captchaType"),
        confirm_nudge=bool(req.get("confirmNudge", False)),
    )
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
