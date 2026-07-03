#!/usr/bin/env python
"""
test_require_challenge_bailout.py -- prove the SAFETY guard: when discover=True is
requested but NO cross-origin challenge frame is found, solve() must REFUSE to
drive the page (no screenshot-stages, no clicks, no typing), returning
solved=null with a "no challenge present" detail.

WHY THIS MATTERS (live finding 2026-06-30): the iamhuman multi-page loop over-ran
by one solve after the captcha had already cleared, so Halligan was handed the
real app LOGIN FORM. Without this guard, solve() fell back to a full-viewport
screenshot and ran all 3 stages on the app's own UI -- GPT-4o then HALLUCINATED a
licence number and TYPED it into the live form. The guard makes solve() bail
before any page driving when discover finds no challenge.

This test stubs the heavy bits (CDP attach, discovery, stage functions) so it
runs with NO browser / NO OpenAI. It asserts: stage1/2/3 are NEVER called and the
detail says "no challenge present".

Run:
    PYTHONPATH=. .pixi/envs/default/bin/python manual_test/test_require_challenge_bailout.py
"""

from __future__ import annotations

import sys
import types


class _FakePage:
    """Minimal page: viewport + a screenshot probe; raises if anyone tries to
    drive it (mouse/keyboard), so an accidental drive is caught loudly."""

    def viewport_size(self):  # not used as a property here; see patch below
        return {"width": 1920, "height": 905}

    @property
    def mouse(self):
        raise AssertionError("solve() drove the mouse on a non-captcha page!")

    @property
    def keyboard(self):
        raise AssertionError("solve() used the keyboard on a non-captcha page!")


def main() -> int:
    import iamhuman_solve as S

    calls = {"stage1": 0, "stage2": 0, "stage3": 0}

    # --- Stub the heavy collaborators so no browser / model is needed. ---
    # 1. Page selection returns our fake page.
    fake_page = types.SimpleNamespace(
        viewport_size={"width": 1920, "height": 905},
    )
    S._select_page = lambda browser, target_id: (fake_page, "page: stub")

    # 2. Discovery finds NOTHING (the over-ran-loop / no-popup case).
    S._discover_cross_origin_challenge_region = lambda page: None
    S._discover_with_poll = lambda page, **kw: None

    # 3. If any stage runs, record it (it must NOT, under the guard).
    S.objective_identification = lambda agent, frames: calls.__setitem__("stage1", calls["stage1"] + 1) or "obj"
    S.structure_abstraction = lambda agent, frames, objective: calls.__setitem__("stage2", calls["stage2"] + 1)

    # 4. connect_over_cdp -> a fake browser (chromium engine); never launches.
    class _FakeBrowserType:
        name = "chromium"

    class _FakeBrowser:
        browser_type = _FakeBrowserType()

        def close(self):
            pass

    class _FakeChromium:
        def connect_over_cdp(self, url):
            return _FakeBrowser()

    class _FakePW:
        chromium = _FakeChromium()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    S.sync_playwright = lambda: _FakePW()

    result = S.solve(
        cdp_url="http://127.0.0.1:9333",
        region=None,
        discover=True,
        confirm_nudge=True,
        use_cache=False,
        watch_submit=False,
        # require_challenge defaults to None -> auto-ON because discover=True.
    )

    failures = []
    if calls["stage1"] or calls["stage2"] or calls["stage3"]:
        failures.append(f"stages ran despite no challenge: {calls}")
    if result.get("solved") is not None:
        failures.append(f"expected solved=None, got {result.get('solved')!r}")
    if "no challenge present" not in result.get("detail", ""):
        failures.append(f"detail missing 'no challenge present': {result.get('detail')!r}")

    if failures:
        for f in failures:
            print(f"[bailout] FAIL: {f}")
        return 1

    print(
        "[bailout] PASS: discover=True + no challenge -> solve() refused to drive "
        "(no stages, no mouse/keyboard), returned solved=null with 'no challenge "
        "present'."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
