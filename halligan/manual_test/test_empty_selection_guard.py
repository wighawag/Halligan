#!/usr/bin/env python
"""
test_empty_selection_guard.py -- unit-test the pieces of the empty-selection
guard added after the 2026-06-30 live run, where the agent selected NOTHING on a
'slow animals' page, submitted empty, and hCaptcha replied 'Please try again'.

Pins (no browser / no OpenAI):
  1. _SelectionTracker counts select() calls and (own_submit=True) SWALLOWS
     stage-3's own click() so the caller owns the single submit; with
     own_submit=False both pass through unchanged.
  2. _confirm_click_region targets the region BOTTOM-RIGHT (Verify), and
     _refresh_click_region targets the region BOTTOM-LEFT (reload) -- so a 0-tile
     page reloads instead of submitting a guaranteed-fail empty answer.

Run:
    PYTHONPATH=. .pixi/envs/default/bin/python manual_test/test_empty_selection_guard.py
"""

from __future__ import annotations

import sys
import types


def main() -> int:
    import iamhuman_solve as S
    import halligan.utils.action_tools as at

    failures = []

    # --- 1. _SelectionTracker ---
    orig_select_calls = []
    orig_click_calls = []
    at.select = lambda c: orig_select_calls.append(c)
    at.click = lambda t: orig_click_calls.append(t)
    # action_tools execs stage3 against the shared deps dict.
    at.dependencies["select"] = at.select
    at.dependencies["click"] = at.click

    # own_submit=True: select counted, click swallowed.
    with S._SelectionTracker(own_submit=True) as tr:
        at.dependencies["select"]("tileA")
        at.dependencies["select"]("tileB")
        at.dependencies["click"]("NEXT")
    if tr.select_count != 2:
        failures.append(f"select_count expected 2, got {tr.select_count}")
    if orig_click_calls:
        failures.append(f"own_submit=True should SWALLOW click, but {orig_click_calls} passed through")
    if len(orig_select_calls) != 2:
        failures.append(f"select should still pass through (2), got {orig_select_calls}")

    # own_submit=False: both pass through.
    orig_select_calls.clear(); orig_click_calls.clear()
    with S._SelectionTracker(own_submit=False) as tr2:
        at.dependencies["select"]("tileA")
        at.dependencies["click"]("NEXT")
    if tr2.select_count != 1:
        failures.append(f"own_submit=False select_count expected 1, got {tr2.select_count}")
    if orig_click_calls != ["NEXT"]:
        failures.append(f"own_submit=False should pass click through, got {orig_click_calls}")

    # Tracker must RESTORE the originals on exit (deps dict too).
    if at.dependencies.get("click") is not at.click:
        failures.append("tracker did not restore deps['click']")

    # --- 2. geometry helpers: confirm=bottom-right, refresh=bottom-left ---
    clicks = []
    fake_page = types.SimpleNamespace(
        mouse=types.SimpleNamespace(click=lambda x, y: clicks.append((x, y)))
    )
    region = {"x": 858, "y": 49, "width": 400, "height": 600}

    clicks.clear()
    S._confirm_click_region(fake_page, region)
    cx, cy = clicks[0]
    if not (cx > region["x"] + region["width"] * 0.6):
        failures.append(f"confirm click not in right half: {(cx, cy)}")
    if not (cy > region["y"] + region["height"] * 0.6):
        failures.append(f"confirm click not in bottom half: {(cx, cy)}")

    clicks.clear()
    S._refresh_click_region(fake_page, region)
    rx, ry = clicks[0]
    if not (rx < region["x"] + region["width"] * 0.4):
        failures.append(f"refresh click not in left half: {(rx, ry)}")
    if not (ry > region["y"] + region["height"] * 0.6):
        failures.append(f"refresh click not in bottom half: {(rx, ry)}")

    if failures:
        for f in failures:
            print(f"[empty-guard] FAIL: {f}")
        return 1

    print(
        "[empty-guard] PASS: _SelectionTracker counts selects + swallows submit "
        "when it owns it (restores on exit); confirm=bottom-right, "
        "refresh=bottom-left so a 0-tile page reloads instead of empty-submitting."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
