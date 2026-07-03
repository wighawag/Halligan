#!/usr/bin/env python
"""
prepare_target.py -- get an already-running CDP Chrome onto a challenge that is
READY TO SOLVE, then leave it there for solve_one.py to attach to.

This mirrors execute.py's prepare_captcha(): navigate to the benchmark challenge
URL and click the checkbox so the image challenge is revealed. We do NOT solve
here; we just stage the page so the manual solve test starts from the same point
execute.py does.

Usage:
    pixi run python manual_test/prepare_target.py \
        --cdp http://127.0.0.1:9222 \
        --url http://127.0.0.1:3334/hcaptcha/15 \
        --type hcaptcha

It prints the chosen page's CDP target id to stdout (handy for building the
request), and a viewport note to stderr.
"""

from __future__ import annotations

import sys
import argparse

from playwright.sync_api import sync_playwright


def prepare(page, captcha_type: str):
    """Mirror execute.py prepare_captcha for the revealed-challenge step."""
    if "recaptchav2" in captcha_type:
        page.frame_locator("#checkbox").locator("#recaptcha-anchor").click()
        page.wait_for_timeout(2000)
    elif "hcaptcha" in captcha_type:
        page.frame_locator("#checkbox").locator("#anchor").click()
        page.wait_for_timeout(2000)
    elif "arkose" in captcha_type:
        page.frame_locator("#funcaptcha").locator(".start-button").click()
    elif "mtcaptcha" in captcha_type:
        page.wait_for_timeout(2000)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cdp", default="http://127.0.0.1:9222")
    ap.add_argument("--url", default="http://127.0.0.1:3334/hcaptcha/15")
    ap.add_argument("--type", default="hcaptcha", dest="captcha_type")
    ap.add_argument("--viewport", default="1344x768",
                    help="WxH to set on the page so the fixed sample regions line up")
    args = ap.parse_args()

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(args.cdp)
        ctx = browser.contexts[0] if browser.contexts else browser.new_context()
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        # Match the benchmark viewport execute.py uses so samples.py regions align.
        try:
            w, h = (int(v) for v in args.viewport.lower().split("x"))
            page.set_viewport_size({"width": w, "height": h})
            print(f"[prepare] viewport set to {w}x{h}", file=sys.stderr)
        except Exception as e:
            print(f"[prepare] could not set viewport ({e}); continuing", file=sys.stderr)

        print(f"[prepare] navigating to {args.url}", file=sys.stderr)
        page.goto(args.url)
        page.wait_for_timeout(1000)

        print(f"[prepare] revealing challenge (type={args.captcha_type})", file=sys.stderr)
        try:
            prepare(page, args.captcha_type)
        except Exception as e:
            print(f"[prepare] prepare step warning: {e}", file=sys.stderr)

        # Resolve and print this page's CDP target id for request building.
        tid = None
        try:
            session = ctx.new_cdp_session(page)
            info = session.send("Target.getTargetInfo")
            tid = info.get("targetInfo", {}).get("targetId")
            session.detach()
        except Exception:
            pass

        print(f"[prepare] page is staged on the live challenge.", file=sys.stderr)
        # Release our attach; the Chrome window stays on the challenge.
        browser.close()

        if tid:
            print(tid)  # stdout: the target id
        return 0


if __name__ == "__main__":
    sys.exit(main())
