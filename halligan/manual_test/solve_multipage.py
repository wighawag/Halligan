#!/usr/bin/env python
"""
solve_multipage.py -- MANUAL driver: loop solve() over a MULTI-PAGE hCaptcha until
the challenge is cleared (or a page cap is hit).

hCaptcha commonly serves several challenge pages in a row; one solve() pass
handles ONE page (reason + click tiles + click Next/confirm). This driver keeps
the loop policy OUT of solve() (which stays generic): it calls solve(discover=...)
repeatedly while iamhuman_solve.challenge_present(page) is True, stopping when the
challenge frame disappears (the flow advanced / captcha cleared) or after
maxPages.

Success = the challenge is GONE at the end (and/or the page URL advanced away from
the entry). hCaptcha has no benchmark /submit, so "solved" stays null per pass;
the authoritative signal is "challenge no longer present".

Usage (point at a CDP browser already sitting on an OPEN hCaptcha challenge, e.g.
the iamhuman spike):
    pixi run python manual_test/solve_multipage.py \
        --cdp http://127.0.0.1:9333 --max-pages 8

Uses the real OPENAI_API_KEY from .env (GPT-4o) by default. For a local VLM, run
via run_local-style env (import the shim) -- not wired here to keep it focused.
"""

from __future__ import annotations

import sys
import time
import argparse

# --local must redirect the endpoint BEFORE importing iamhuman_solve (the shim
# sets OPENAI_BASE_URL at import, before halligan builds its agents).
if "--local" in sys.argv:
    import iamhuman_local_vlm  # noqa: F401  (side-effect import, must be first)

from playwright.sync_api import sync_playwright

import iamhuman_solve as S

if "--local" in sys.argv:
    iamhuman_local_vlm.apply()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cdp", default="http://127.0.0.1:9333")
    ap.add_argument("--max-pages", type=int, default=8)
    ap.add_argument("--no-discover", action="store_true",
                    help="disable cross-origin discovery (use full viewport)")
    ap.add_argument("--local", action="store_true",
                    help="use the local VLM (llama.cpp/Qwen) via iamhuman_local_vlm")
    ap.add_argument("--debug", action="store_true",
                    help="on-page overlay + pause before submit so you can SEE selections")
    ap.add_argument("--presubmit-pause", type=float, default=3.0)
    args = ap.parse_args()

    if args.debug:
        import iamhuman_debug
        iamhuman_debug.enable(select_delay=0.6,
                              presubmit_pause=args.presubmit_pause, overlay=True)

    discover = not args.no_discover

    # First, read the entry URL. If no challenge is open, OPEN it by clicking the
    # hCaptcha checkbox (the challenge expires to the checkbox after inactivity).
    with sync_playwright() as p:
        b = p.chromium.connect_over_cdp(args.cdp)
        page = b.contexts[0].pages[0]
        entry_url = page.url
        present = S.challenge_present(page)
        if not present:
            print("[multipage] no challenge open; clicking checkbox to open it...",
                  file=sys.stderr)
            try:
                inc = [f for f in page.frames if "_Incapsula" in f.url]
                if inc:
                    cb = inc[0].locator("iframe").nth(0).bounding_box()
                    if cb:
                        page.mouse.click(cb["x"] + cb["width"] / 2,
                                         cb["y"] + cb["height"] / 2)
                        time.sleep(3)
                present = S.challenge_present(page)
            except Exception as e:
                print(f"[multipage] open-checkbox failed: {e}", file=sys.stderr)
        print(f"[multipage] entry url={entry_url} challenge_present={present}",
              file=sys.stderr)
        b.close()

    if not present:
        print('{"cleared": null, "detail": "no challenge present and could not open it"}')
        return 0

    pages_done = 0
    last = None
    for i in range(args.max_pages):
        # Each pass: solve ONE page (re-attaches inside solve()).
        result = S.solve(
            cdp_url=args.cdp,
            region=None,
            target_id=None,
            captcha_type=None,
            confirm_nudge=True,
            use_cache=False,
            watch_submit=False,
            discover=discover,
        )
        pages_done += 1
        print(f"[multipage] page {i+1}: {result['detail']}", file=sys.stderr)
        last = result

        # Brief pause for the page to advance/re-render, then re-check. Kept
        # short: the live hCaptcha challenge EXPIRES to the checkbox after
        # inactivity, so a slow loop races against expiry on multi-page sets.
        time.sleep(0.8)
        with sync_playwright() as p:
            b = p.chromium.connect_over_cdp(args.cdp)
            page = b.contexts[0].pages[0]
            cur_url = page.url
            still = S.challenge_present(page)
            b.close()
        print(f"[multipage] after page {i+1}: url={cur_url} challenge_present={still}",
              file=sys.stderr)
        # Did THIS page's solve actually run, or did stages error out?
        page_errored = "error during solve" in (last.get("detail") or "")
        if not still:
            advanced = cur_url != entry_url
            # HONEST success: the challenge is gone AND we did not just error our
            # way through it. A challenge that vanished after only failed solves
            # almost certainly EXPIRED (hCaptcha collapses to the checkbox after a
            # timeout), which is NOT a solve. Treat that as inconclusive.
            genuinely = advanced or not page_errored
            verdict = "CLEARED" if genuinely else "GONE-BUT-LIKELY-EXPIRED"
            print(f"[multipage] {verdict} after {pages_done} page(s); url now {cur_url}",
                  file=sys.stderr)
            import json
            print(json.dumps({
                "cleared": bool(genuinely),
                "reason": ("advanced" if advanced else
                           ("solved-then-gone" if not page_errored else
                            "challenge-expired-after-failed-solves")),
                "pages": pages_done,
                "finalUrl": cur_url,
                "advanced": advanced,
            }))
            return 0

    import json
    print(json.dumps({
        "cleared": False,
        "pages": pages_done,
        "detail": f"challenge still present after {pages_done} page(s) "
                  f"(maxPages={args.max_pages})",
    }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
