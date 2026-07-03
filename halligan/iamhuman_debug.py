"""
iamhuman_debug: opt-in DEBUG aids for watching a live solve, without touching
upstream halligan/halligan/**.

Problem it solves: a solve runs in a flash, so you cannot SEE what the agent
selected before it submits (clicks NEXT). If the selections were wrong, you only
find out from the rejected result. These hooks make the run observable:

  - a visible on-page OVERLAY banner + countdown, injected via page.evaluate,
    announcing each select()/click() and pausing before the final submit;
  - configurable delays so selections linger on screen before NEXT is clicked.

Usage (call AFTER halligan is imported, BEFORE the solve):
    import iamhuman_debug
    iamhuman_debug.enable(select_delay=0.6, presubmit_pause=3.0, overlay=True)

Everything is a runtime monkeypatch on halligan.utils.action_tools; disable() or
just don't call enable() to get byte-identical upstream behaviour.
"""

from __future__ import annotations

import os
import sys
import time


_state = {"enabled": False, "select_delay": 0.0, "presubmit_pause": 0.0,
          "overlay": True, "shotdir": None, "shot_n": 0}
_orig = {}


def _save_shot(page, label: str) -> None:
    """
    Dump a full-page PNG to the configured shot dir so we can SEE where each
    select()/click() landed (the headed window flashes too fast to watch). Files
    are numbered + labelled: 0003-click-NEXT.png. Best-effort; never breaks a
    solve. Enabled by enable(shotdir=...) or the HALLIGAN_DEBUG_SHOTDIR env.
    """
    shotdir = _state.get("shotdir")
    if not shotdir:
        return
    try:
        os.makedirs(shotdir, exist_ok=True)
        _state["shot_n"] += 1
        safe = "".join(c if c.isalnum() or c in "-_" else "-" for c in label)[:40]
        path = os.path.join(shotdir, f"{_state['shot_n']:04d}-{safe}.png")
        page.screenshot(path=path)
        print(f"[debug] saved screenshot {path}", file=sys.stderr)
    except Exception as e:
        print(f"[debug] WARN could not save screenshot: {e}", file=sys.stderr)


def _overlay_js(text: str, seconds: float) -> str:
    # Inject a fixed banner with a countdown in the TOP-LEVEL page. Safe: pure
    # cosmetic DOM, removed after. Uses a data-attr id so we can update/remove.
    safe = text.replace("`", "'")
    return f"""
    (() => {{
      let el = document.getElementById('iamhuman-debug-overlay');
      if (!el) {{
        el = document.createElement('div');
        el.id = 'iamhuman-debug-overlay';
        el.style.cssText = [
          'position:fixed','top:8px','left:8px','z-index:2147483647',
          'background:rgba(0,0,0,0.82)','color:#0f0','font:14px/1.4 monospace',
          'padding:8px 12px','border:1px solid #0f0','border-radius:6px',
          'pointer-events:none','max-width:60vw','white-space:pre-wrap'
        ].join(';');
        document.documentElement.appendChild(el);
      }}
      el.textContent = `[iamhuman] {safe}` + ({seconds} > 0 ? `  (~{int(seconds)}s)` : '');
    }})()
    """


def _show(page, text: str, seconds: float = 0.0):
    if not _state["overlay"]:
        return
    try:
        page.evaluate(_overlay_js(text, seconds))
    except Exception:
        pass


def _clear(page):
    if not _state["overlay"]:
        return
    try:
        page.evaluate(
            "(() => { const e=document.getElementById('iamhuman-debug-overlay');"
            " if(e) e.remove(); })()"
        )
    except Exception:
        pass


def _is_next(target) -> bool:
    """Best-effort: is this click targeting a NEXT/submit interactable?"""
    try:
        return getattr(target, "interactable", None) == "NEXT"
    except Exception:
        return False


def enable(select_delay: float = 0.6, presubmit_pause: float = 3.0,
           overlay: bool = True, shotdir: str | None = None) -> None:
    """
    Wrap action_tools.click/select/point so each is announced on-page and a
    configurable pause happens BEFORE the final NEXT/submit click, so you can SEE
    the selections (and a countdown) before submission.

    shotdir: if set (or via the HALLIGAN_DEBUG_SHOTDIR env), a full-page PNG is
    saved to that directory on every select() and before/after the submit click,
    numbered + labelled, so the click landings can be inspected after the run.
    """
    import halligan.utils.action_tools as at

    shotdir = shotdir or os.environ.get("HALLIGAN_DEBUG_SHOTDIR") or None
    _state.update(enabled=True, select_delay=select_delay,
                  presubmit_pause=presubmit_pause, overlay=overlay,
                  shotdir=shotdir)
    if shotdir:
        print(f"[debug] screenshot saving ON -> {shotdir}", file=sys.stderr)

    if "click" in _orig:  # already wrapped
        return
    _orig["click"] = at.click
    _orig["select"] = at.select
    _orig["point"] = at.point

    def _countdown(page, label: str, secs: float):
        end = time.time() + secs
        while True:
            remaining = end - time.time()
            if remaining <= 0:
                break
            _show(page, label, remaining)
            time.sleep(min(0.5, remaining))

    def click(target):
        page = at.page
        if _is_next(target):
            pause = _state["presubmit_pause"]
            print(f"[debug] about to click NEXT/submit; pausing {pause}s "
                  f"(watch the selections)", file=sys.stderr)
            _countdown(page, "selections done -> clicking SUBMIT in", pause)
            _show(page, "clicking SUBMIT now", 0)
            _clear(page)
            _save_shot(page, "before-NEXT")
            r = _orig["click"](target)
            # Clear the overlay shortly after submit so it does NOT linger on the
            # next page (operator saw a stale 'clicking SUBMIT now').
            time.sleep(0.4)
            _save_shot(page, "after-NEXT")
            _clear(page)
            return r
        else:
            _show(page, "click", 0)
            _clear(page)
            _save_shot(page, "before-click")
            r = _orig["click"](target)
            time.sleep(0.2)
            _save_shot(page, "after-click")
            return r

    def select(choice):
        _show(at.page, "select tile", 0)
        r = _orig["select"](choice)
        if _state["select_delay"] > 0:
            time.sleep(_state["select_delay"])
        _clear(at.page)
        _save_shot(at.page, "after-select")
        return r

    def point(to):
        _show(at.page, "point", 0)
        return _orig["point"](to)

    at.click = click
    at.select = select
    at.point = point
    # CRUCIAL: stage3 runs exec(script, toolkit.dependencies); that dependencies
    # dict captured the ORIGINAL function refs at import. All toolkits share one
    # dict, so patch the entries there too, or the wraps never run.
    try:
        deps = at.dependencies
        deps["click"] = click
        deps["select"] = select
        deps["point"] = point
    except Exception as e:
        print(f"[debug] WARN could not patch toolkit deps: {e}", file=sys.stderr)
    print(f"[debug] enabled: select_delay={select_delay}s "
          f"presubmit_pause={presubmit_pause}s overlay={overlay}", file=sys.stderr)


def disable() -> None:
    import halligan.utils.action_tools as at
    for name in ("click", "select", "point"):
        if name in _orig:
            setattr(at, name, _orig[name])
            try:
                at.dependencies[name] = _orig[name]
            except Exception:
                pass
    _orig.clear()
    _state["enabled"] = False
    try:
        _clear(at.page)
    except Exception:
        pass
