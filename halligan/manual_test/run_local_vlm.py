#!/usr/bin/env python
"""
run_local_vlm.py -- MANUAL test driver: run solve() against a LOCAL
OpenAI-compatible VLM (e.g. llama.cpp serving Qwen) instead of OpenAI.

It is the local-model counterpart of run_uncached.py:
  - imports iamhuman_local_vlm FIRST so OPENAI_BASE_URL is set before any
    halligan import (and before vision_tools builds its import-time agent);
  - calls iamhuman_local_vlm.apply() to override the model on the already-built
    agents;
  - disables the cache so the local VLM actually does the reasoning;
  - forces the bounded /submit watch so we still get an authoritative result on
    the benchmark target.

Usage:
    pixi run python manual_test/run_local_vlm.py < manual_test/request.json

Config (env, llama.cpp defaults in iamhuman_local_vlm.py):
    HALLIGAN_VLM_BASE_URL, HALLIGAN_VLM_MODEL, HALLIGAN_VLM_API_KEY
"""

from __future__ import annotations

import sys
import json

# 1. Import the shim FIRST -- this sets OPENAI_BASE_URL / OPENAI_API_KEY at
#    import time, BEFORE any halligan.* module is imported below.
import iamhuman_local_vlm  # noqa: E402  (intentional import-for-side-effects, first)

# 2. Now import the solver (pulls in halligan, builds vision_tools.agent).
import iamhuman_solve  # noqa: E402
from iamhuman_solve import solution_composition, SUBMIT_WAIT_MS  # noqa: E402

# 3. Override the MODEL on the already-built agents.
iamhuman_local_vlm.apply()


def _force_uncached_with_submit_watch(page, agent, frames, objective, cache,
                                      captcha_type, detail_parts):
    def do_stage3():
        solution_composition(agent, frames, objective)
        detail_parts.append("stage3: agent (local VLM)")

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

    # Disable cache (local VLM does the reasoning) + force /submit watch.
    iamhuman_solve._load_cache = lambda captcha_type: None
    iamhuman_solve._run_stage3_and_maybe_observe_submit = _force_uncached_with_submit_watch

    print("[local_vlm] cache disabled; stages run via the LOCAL VLM",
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
