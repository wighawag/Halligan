"""
iamhuman_solve: expose Halligan as a "solve the challenge on a browser I hand you
over CDP" capability.

This module is NEW and additive. It does NOT modify upstream Halligan behaviour
(halligan/halligan/**). It connects to an ALREADY-RUNNING Chromium over CDP
(the caller's browser, already sitting on the challenge), screenshots the
challenge region, and runs Halligan's three stages so Halligan DRIVES THE REAL
PAGE itself (via halligan.utils.action_tools, which click/drag page.mouse.*).

The single public entry point is `solve(...)`. Keep ALL real logic here so a
future serve.py (FastAPI/Flask POST /solve with the same JSON in/out) is a thin
~15-line wrapper over this exact function, and so the CLI (solve_one.py) stays a
dumb stdin/stdout shell.

Contract (see IAMHUMAN.md for the full spec):

    solve(cdp_url, region, target_id, captcha_type) -> {"solved": bool|None, "detail": str}

"solved" semantics:
    - True/False  : authoritative, only when a benchmark-style /submit response
                    was actually observed within a short bounded timeout.
    - None        : actions were performed on the real page; authoritative
                    success is the caller's to determine (the normal case for
                    real third-party targets that have no /submit endpoint).
"""

from __future__ import annotations

import os
import sys
import time
import logging
import traceback
import importlib.util
from io import BytesIO
from typing import Optional

from PIL import Image
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright, Page, Browser

# ---------------------------------------------------------------------------
# Paths / env
#
# IMPORTANT: load halligan/.env BEFORE importing any halligan.* module. Upstream
# halligan.utils.vision_tools constructs a GPTAgent (OpenAI client) AT IMPORT
# TIME, which raises if OPENAI_API_KEY is unset. So the env must be populated
# before the import chain below runs. We do not modify that upstream behaviour;
# we just make sure the key is available first.
# ---------------------------------------------------------------------------

BASE_PATH = os.path.abspath(os.path.dirname(__file__))
CACHE_PATH = os.path.join(BASE_PATH, "cache")

# Caller may also have exported the key; load_dotenv (override=False) won't clobber it.
load_dotenv(os.path.join(BASE_PATH, ".env"))

import halligan.utils.action_tools as action_tools  # noqa: E402
from halligan.agents import GPTAgent  # noqa: E402
from halligan.utils.layout import get_frames, get_observation  # noqa: E402
from halligan.stages.stage1 import objective_identification  # noqa: E402
from halligan.stages.stage2 import structure_abstraction  # noqa: E402
from halligan.stages.stage3 import solution_composition  # noqa: E402

# All non-result chatter must go to stderr so stdout stays a single clean JSON
# object for the CLI seam. We deliberately do NOT touch the root logger config
# here in a way that would print to stdout.
logger = logging.getLogger("iamhuman_solve")
if not logger.handlers:
    _h = logging.StreamHandler(stream=sys.stderr)
    _h.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
    logger.addHandler(_h)
logger.setLevel(logging.INFO)


# Bounded wait (ms) for a benchmark-style /submit response. Real third-party
# targets do NOT have /submit, so we must never hang waiting for one: absence is
# treated as "unknown" (solved = None), NOT as failure.
SUBMIT_WAIT_MS = 4000


class _SetupError(RuntimeError):
    """
    A HARD failure that happens BEFORE we drive the page (page selection,
    region resolution, screenshot, frame extraction). These are caller/input
    problems, so they propagate out of solve() as errors (CLI -> {"error": ...},
    non-zero exit) rather than being reported as a "completed attempt".
    """


# ---------------------------------------------------------------------------
# Page / target selection
# ---------------------------------------------------------------------------

def _page_target_id(page: Page) -> Optional[str]:
    """
    Best-effort resolution of a page's CDP/Playwright target id.

    Playwright's sync API does not expose the CDP targetId as a stable public
    attribute, so we try a few avenues and return None if none work (the caller
    then falls back to the first/active page and records that in `detail`).

    We try, in order:
      1. page.main_frame's private guid-ish handles (unstable, best-effort);
      2. a fresh CDP session's Target.getTargetInfo on this page.
    """
    # Avenue 1: ask the page's own CDP session who it is.
    try:
        ctx = page.context
        session = ctx.new_cdp_session(page)
        try:
            info = session.send("Target.getTargetInfo")
            target_info = info.get("targetInfo", {})
            tid = target_info.get("targetId")
            if tid:
                return str(tid)
        finally:
            # Detaching keeps things tidy; ignore if already gone.
            try:
                session.detach()
            except Exception:
                pass
    except Exception:
        pass

    return None


def _select_page(browser: Browser, target_id: Optional[str]) -> tuple[Page, str]:
    """
    Pick the page to drive.

    - If target_id is given, scan every context's pages and match on the page's
      CDP target id. If we cannot robustly resolve target ids, fall back to the
      active/first page and SAY SO in the returned note.
    - Else use the first context's first page.

    Returns (page, selection_note).
    """
    contexts = browser.contexts
    if not contexts:
        raise RuntimeError(
            "CDP browser exposes no contexts/pages. The caller's browser must "
            "already have the challenge page open."
        )

    all_pages: list[Page] = []
    for ctx in contexts:
        all_pages.extend(ctx.pages)

    if not all_pages:
        raise RuntimeError(
            "CDP browser exposes contexts but no open pages. The caller's "
            "browser must already have the challenge page open."
        )

    if target_id:
        resolved_any = False
        for page in all_pages:
            tid = _page_target_id(page)
            if tid is not None:
                resolved_any = True
                if tid == target_id:
                    return page, f"selected page by target id {target_id!r}"
        if resolved_any:
            # We could resolve ids but none matched: do not guess silently.
            raise RuntimeError(
                f"target_id {target_id!r} did not match any open page "
                f"(resolved {len(all_pages)} page target ids)."
            )
        # Could not resolve any target ids on this Playwright/Chromium build.
        page = all_pages[0]
        return page, (
            f"target_id {target_id!r} requested but page target ids could not "
            f"be resolved on this build; FELL BACK to first/active page."
        )

    page = all_pages[0]
    note = "no target_id given; used first context's first page"
    if len(all_pages) > 1:
        note += f" (of {len(all_pages)} open pages)"
    return page, note


# ---------------------------------------------------------------------------
# Region resolution
# ---------------------------------------------------------------------------

def _resolve_region(page: Page, region: Optional[dict],
                    discover: bool = False) -> tuple[dict, str]:
    """
    Resolve the on-screen challenge region (page pixels) to screenshot.

    Precedence:
      (a) caller-provided region dict {x, y, width, height}  -> use verbatim;
      (c) the cross-origin / IMPERVA deep-iframe case (opt-in via discover=True)
          -> _discover_cross_origin_challenge_region();
      (b) full-viewport fallback (let get_frames carve the challenge).

    Returns (region_dict, region_note).
    """
    # (a) Explicit region wins, used verbatim.
    if region:
        missing = [k for k in ("x", "y", "width", "height") if k not in region]
        if missing:
            raise ValueError(
                f"region is missing required keys {missing}; "
                f"expected {{x, y, width, height}}."
            )
        return (
            {
                "x": region["x"],
                "y": region["y"],
                "width": region["width"],
                "height": region["height"],
            },
            "region: caller-provided, used verbatim",
        )

    # (c) Cross-origin / Imperva deep-iframe discovery. Opt-in (discover=True)
    # so default behaviour is unchanged. Read-only; returns None if it cannot
    # confidently find a challenge frame, and we fall through to (b).
    discover_failed_note = ""
    if discover:
        # Poll briefly: the challenge iframe is parked off-screen (y=-9999) until
        # the checkbox-open animation finishes laying it out, so a single scan
        # right after openChallenge can race and find nothing (the integration's
        # observed full-viewport fallback). A short bounded poll absorbs that race
        # without changing behaviour when the popup is already open (first try
        # hits).
        discovered = None
        try:
            discovered = _discover_with_poll(page)
        except Exception as e:
            discovered = None
            logger.info("cross-origin discovery errored (%s); falling back", e)
        if discovered is not None:
            region_dict, frame_note = discovered
            return region_dict, f"region: cross-origin discovery ({frame_note})"
        # discover=True was requested but found NO visible challenge frame. This
        # is DISTINCT from discover not being wired at all: it almost always
        # means the hCaptcha popup was not OPEN when solve() ran (the challenge
        # iframe is parked off-screen until the checkbox is clicked), so the
        # caller must open the challenge BEFORE solve(discover=True). Make that
        # explicit in the log so a full-viewport fallback is never mistaken for a
        # wiring bug.
        discover_failed_note = (
            "region: discover=True requested but NO visible cross-origin "
            "challenge frame was found (is the hCaptcha popup OPEN?); "
        )

    # (b) Best-effort: Halligan has no robust *standalone* challenge-region
    # discovery decoupled from its own benchmark layout, so we screenshot the
    # full viewport and let get_frames() carve frames out of the whole page.
    # get_frames() itself trims uniform margins, so a full-viewport shot is a
    # reasonable default for a page that is mostly the challenge.
    viewport = page.viewport_size
    if viewport:
        width = int(viewport["width"])
        height = int(viewport["height"])
    else:
        # Headless-attached pages may report no viewport; fall back to the
        # natural screenshot size by probing once.
        probe = Image.open(BytesIO(page.screenshot()))
        width, height = probe.size

    return (
        {"x": 0, "y": 0, "width": width, "height": height},
        discover_failed_note
        + "region: none provided; using full viewport "
        f"({width}x{height}) and letting get_frames() carve the challenge",
    )


# hCaptcha challenge-frame signatures (generic; not Imperva-specific). Imperva
# just means the hcaptcha iframes are cross-origin and positioned by an outer
# page -- handled by reading the host iframe's top-level bounding box.
_HCAPTCHA_HOST_HINTS = ("hcaptcha.com",)
_HCAPTCHA_CHALLENGE_URL_HINTS = ("frame=challenge", "/captcha", "challenge")
# The checkbox/anchor frame is small (~300x78); the challenge popup is large.
_MIN_CHALLENGE_AREA = 200 * 200


def score_challenge_frame(info: dict) -> int:
    """
    Pure, testable scoring of one candidate frame for "is this the hCaptcha
    image CHALLENGE frame?". Higher is better; <= 0 means reject.

    info keys (all optional except url):
        url:        frame.url (str)
        box:        host iframe bounding box {x,y,width,height} or None
        has_grid:   bool -- frame appears to contain a tile grid / many images
        has_verify: bool -- frame has a Verify/Skip submit control
        text_hit:   bool -- frame text matches a challenge prompt pattern
    """
    url = (info.get("url") or "").lower()
    box = info.get("box")

    # HARD GATE 1: must look like an hCaptcha challenge frame -- either the
    # hCaptcha HOST, or a challenge-style URL hint (frame=challenge / /captcha).
    # Without this, the big same-origin Imperva/Incapsula WRAPPER frame (no
    # hcaptcha hint, full-page box) scores positive on size alone and is mistaken
    # for the challenge (observed live on an Imperva-fronted target when the challenge popup was
    # CLOSED). The wrapper is the whole app, not the challenge.
    host_hit = any(h in url for h in _HCAPTCHA_HOST_HINTS)
    url_hit = any(h in url for h in _HCAPTCHA_CHALLENGE_URL_HINTS)
    if not (host_hit or url_hit):
        return -1

    # HARD GATE 2: must have a visible box.
    if not box:
        return -1

    # HARD GATE 3: must be challenge-SIZED. The checkbox/anchor frame is small
    # (~302x76); the off-screen parked challenge is filtered earlier by its
    # negative y. A visible hcaptcha frame below the challenge-area threshold is
    # the checkbox, not the challenge.
    area = box.get("width", 0) * box.get("height", 0)
    if area < _MIN_CHALLENGE_AREA:
        return -1

    score = 3 if host_hit else 0  # hcaptcha host
    score += 3  # challenge-sized visible box
    if url_hit:
        score += 2
    if info.get("has_grid"):
        score += 2
    if info.get("has_verify"):
        score += 1
    if info.get("text_hit"):
        score += 1

    return score


def _frame_signals(frame) -> dict:
    """Best-effort, read-only probing of a live frame for challenge signals."""
    info = {"url": getattr(frame, "url", "") or ""}

    # Host iframe bounding box in TOP-LEVEL PAGE pixels (Playwright accumulates
    # nested cross-origin offsets for us).
    box = None
    try:
        el = frame.frame_element()
        box = el.bounding_box()  # None if not visible
    except Exception:
        box = None
    info["box"] = box

    # Lightweight content probes (guarded; cross-origin frames are still
    # queryable via Playwright's frame handle).
    def _safe(fn, default=False):
        try:
            return fn()
        except Exception:
            return default

    info["has_verify"] = _safe(
        lambda: frame.get_by_role("button", name=re.compile(r"verify|skip", re.I)).count() > 0
    )
    info["has_grid"] = _safe(
        lambda: frame.locator(".task, [class*=task], [class*=tile], [class*=challenge]").count() >= 4
    )
    info["text_hit"] = _safe(
        lambda: frame.get_by_text(re.compile(r"click|select|please|choose", re.I)).count() > 0
    )
    return info


def _discover_with_poll(page: Page, *, tries: int = 6, interval_s: float = 0.5):
    """
    Run _discover_cross_origin_challenge_region repeatedly for a short, bounded
    window so the challenge popup has time to finish opening (the iframe is parked
    off-screen until the open animation lays it out). Returns the first non-None
    result, or None after the budget. Read-only; first try succeeds when the
    popup is already open, so this adds no latency in the common case.
    """
    for attempt in range(tries):
        found = _discover_cross_origin_challenge_region(page)
        if found is not None:
            if attempt > 0:
                logger.info(
                    "cross-origin discovery succeeded on poll attempt %d/%d",
                    attempt + 1, tries,
                )
            return found
        if attempt < tries - 1:
            time.sleep(interval_s)
    return None


def _discover_cross_origin_challenge_region(page: Page):
    """
    Find the hCaptcha image-CHALLENGE region in TOP-LEVEL PAGE PIXELS, even when
    the challenge is nested in cross-origin iframes (the Imperva case).

    Approach:
      - Halligan drives with page.mouse.* at top-level viewport pixels, and
        Playwright's ElementHandle.bounding_box() already returns top-level
        coordinates for elements in nested cross-origin frames. So we just need
        to identify the challenge frame and read its host iframe's bounding box;
        the existing top-level clicking then reaches the nested challenge
        (Playwright's own docs click via bounding_box this way). No action_tools
        change and no manual offset math is required.

    Returns (region_dict, note) for the best-scoring challenge frame, or None.
    Read-only.

    Collects candidates from TWO sources and scores them uniformly:
      (1) page.frames -- works for simple/same-process nestings (and the
          synthetic test).
      (2) DOM <iframe> elements scanned inside EVERY frame -- REQUIRED for real
          Imperva, where the hcaptcha iframes are out-of-process and do NOT
          appear in page.frames, but ARE reachable as <iframe> DOM elements in
          the Incapsula frame, with correct top-level bounding boxes (live
          finding 2026-06-29).
    """
    candidates = []  # (score, info, source)

    # Source 1: navigable frames.
    for frame in page.frames:
        if frame == page.main_frame:
            continue
        info = _frame_signals(frame)
        s = score_challenge_frame(info)
        if s > 0 and info.get("box"):
            candidates.append((s, info, "frame"))

    # Source 2: <iframe> DOM elements inside each frame (the real-Imperva path).
    for frame in page.frames:
        try:
            iframes = frame.locator("iframe")
            count = iframes.count()
        except Exception:
            continue
        for i in range(count):
            el = iframes.nth(i)
            try:
                src = el.get_attribute("src") or ""
            except Exception:
                src = ""
            if not any(h in src.lower() for h in _HCAPTCHA_HOST_HINTS):
                continue
            try:
                box = el.bounding_box()  # top-level coords; None if not laid out
            except Exception:
                box = None
            if not box:
                continue
            # Reject the off-screen parked challenge (y far negative); the small
            # checkbox is disfavoured by the area score below.
            if box.get("y", 0) <= -1000 or box.get("x", 0) <= -1000:
                continue
            info = {
                "url": src,
                "box": box,
                # We cannot descend into these OOPIFs to probe content, so rely
                # on url + size signals only.
                "has_grid": False,
                "has_verify": False,
                "text_hit": False,
            }
            s = score_challenge_frame(info)
            if s > 0:
                candidates.append((s, info, "dom-iframe"))

    if not candidates:
        return None

    # Highest score wins; tie-break on larger visible area.
    candidates.sort(
        key=lambda c: (c[0], (c[1]["box"]["width"] * c[1]["box"]["height"])),
        reverse=True,
    )
    score, info, source = candidates[0]
    box = info["box"]
    region = {
        "x": int(box["x"]),
        "y": int(box["y"]),
        "width": int(box["width"]),
        "height": int(box["height"]),
    }
    note = (
        f"challenge via {source} score={score} url={info['url'][:60]!r} "
        f"box=({region['x']},{region['y']},{region['width']},{region['height']})"
    )
    return region, note


def _prune_noise_frames(frames, min_dim: int = 80, keep_max: int = 16):
    """
    Drop tiny noise frames that hCaptcha's textured tiles produce. get_frames'
    connected-component segmentation splits text-overlay tiles ("SUGAR", "Root
    Beer") into many tiny letter-blob frames -- e.g. 53 frames where only ~11 are
    real (1 whole + 1 instruction + 9 tiles) and 42 are <60px noise. Sending all
    53 images blows the VLM token budget AND dilutes reasoning.

    Keep:
      - frame 0 ALWAYS (get_frames puts the whole-image frame first; the stages
        rely on it),
      - any frame whose smaller dimension >= min_dim (instruction + real tiles),
      - capped at keep_max total (largest-first) as a safety bound.
    Order is preserved so frame indices the agent reasons about stay meaningful
    relative to the kept set.
    """
    if not frames:
        return frames
    kept = []
    for i, f in enumerate(frames):
        w, h = f.image.size
        if i == 0 or min(w, h) >= min_dim:
            kept.append(f)
    # Safety cap: if still too many, keep the largest by area (preserve order).
    if len(kept) > keep_max:
        biggest = sorted(kept, key=lambda f: f.image.size[0] * f.image.size[1],
                         reverse=True)[:keep_max]
        keep_set = set(id(f) for f in biggest)
        kept = [f for f in kept if id(f) in keep_set]
    return kept


def _screenshot_settled(page: Page, region: dict, *, tries: int = 4,
                        interval_s: float = 0.4, tol: float = 0.005):
    """
    Screenshot `region` only once it has visually SETTLED. hCaptcha animates the
    challenge in (loading bars / striped transitions), and a mid-render shot makes
    get_frames over-segment (e.g. 41 frames instead of ~11) -> huge multi-image
    requests that blow token limits. We poll until two consecutive shots are
    nearly identical (mean abs pixel diff < tol), then return that image.

    Returns (PIL.Image, settled: bool). settled=False means it never stabilised
    within the budget (we still return the last shot).
    """
    import numpy as np

    prev = None
    last_img = None
    for _ in range(tries):
        img = Image.open(BytesIO(page.screenshot(clip=region))).convert("RGB")
        last_img = img
        arr = np.asarray(img, dtype=np.float32) / 255.0
        if prev is not None and prev.shape == arr.shape:
            diff = float(np.abs(arr - prev).mean())
            if diff < tol:
                return img, True
        prev = arr
        time.sleep(interval_s)
    return last_img, False


def challenge_present(page: Page) -> bool:
    """
    Read-only: is a (cross-origin) hCaptcha challenge currently visible on the
    page? Reuses the discovery scan. Callers use this to loop a multi-page
    hCaptcha: keep solving while True, stop when the challenge frame is gone (the
    flow has advanced / the captcha cleared). Generic; no clicks.
    """
    try:
        return _discover_cross_origin_challenge_region(page) is not None
    except Exception:
        return False


class _SelectionTracker:
    """
    Wrap action_tools.select to COUNT how many tiles stage-3 selected, and
    (when own_submit=True) swallow stage-3's own NEXT/click submit so the caller
    can make the SINGLE authoritative submit decision (geometric confirm /
    refresh-on-empty). Restores the originals on exit. Patches both the module
    attrs AND the shared toolkit `dependencies` dict (stage3 execs against that;
    same gotcha iamhuman_debug documents).
    """

    def __init__(self, own_submit: bool):
        self.own_submit = own_submit
        self.select_count = 0
        self._orig = {}

    def __enter__(self):
        import halligan.utils.action_tools as at
        self._at = at
        self._orig["select"] = at.select
        self._orig["click"] = at.click

        def select(choice):
            self.select_count += 1
            return self._orig["select"](choice)

        def click(target):
            # Swallow stage-3's own submit of a NEXT/interactable when we own the
            # submit decision: prevents an empty/wrong early submit and a double
            # click. Non-NEXT clicks (rare in select challenges) pass through.
            if self.own_submit:
                return None
            return self._orig["click"](target)

        at.select = select
        at.click = click
        try:
            deps = at.dependencies
            deps["select"] = select
            deps["click"] = click
        except Exception:
            pass
        return self

    def __exit__(self, *exc):
        at = self._at
        for name in ("select", "click"):
            if name in self._orig:
                setattr(at, name, self._orig[name])
                try:
                    at.dependencies[name] = self._orig[name]
                except Exception:
                    pass
        return False


def _refresh_click_region(page: Page, region: dict) -> str:
    """
    Click the hCaptcha REFRESH/reload icon (bottom-LEFT of the challenge region)
    to fetch a NEW challenge. Used when the agent selected NOTHING on a
    select-type page: submitting an empty answer is a GUARANTEED fail (hCaptcha
    select sets always have >=1 target), which wastes the attempt and trips
    'Please try again'. Reloading instead gives a fresh set to try. Geometry: the
    refresh icon sits at the bottom-left, inset ~28px from the left edge and ~28px
    up from the bottom (mirror of the Verify button on the right).
    """
    x = int(region["x"]) ; y = int(region["y"])
    w = int(region["width"]) ; h = int(region["height"])
    cx = x + min(w, 52)
    cy = y + max(0, h - 28)
    page.mouse.click(cx, cy)
    return f"refresh: clicked region bottom-left ({cx},{cy}) -- 0 tiles selected"


def _confirm_click_region(page: Page, region: dict) -> str:
    """
    Click the hCaptcha NEXT/Verify/Skip control by GEOMETRY: it sits at the
    bottom-right corner of the challenge region. This is the RELIABLE submit for
    the cross-origin/Imperva case, where stage-2 frequently fails to mark the
    submit control as a NEXT interactable, so stage-3's
    Frame.get_interactable(...) silently falls back to clicking a whole frame's
    CENTRE and the submit never lands (observed live: the set stayed on page 1
    because the trailing click missed the button). A top-level page.mouse click
    reaches the nested OOPIF tiles (proven live), so it reaches
    the nested Next button too.

    The button is a small control inset from the bottom-right of the region. We
    aim a little inside that corner. Read region geometry live.
    Returns a note describing where it clicked.
    """
    x = int(region["x"]) ; y = int(region["y"])
    w = int(region["width"]) ; h = int(region["height"])
    # hCaptcha's Verify/Next/Skip button is bottom-right; inset ~40px from the
    # right edge and ~28px up from the bottom puts the cursor on the control for
    # the standard 400x600 popup. Clamp to stay inside the region.
    cx = x + max(0, w - 40)
    cy = y + max(0, h - 28)
    page.mouse.click(cx, cy)
    return f"confirm: clicked region bottom-right ({cx},{cy})"


# ---------------------------------------------------------------------------
# Cache loading (optional, mirrors execute.py)
# ---------------------------------------------------------------------------

def _load_cache(captcha_type: Optional[str]):
    """
    Optionally load a cached cache/<captcha_type>.py solution script, exactly as
    execute.py does (cache file name has '/' replaced by '_'). Returns the loaded
    module or None when captcha_type is not given / no cache file exists.
    """
    if not captcha_type:
        return None

    cache_file = os.path.join(CACHE_PATH, f"{captcha_type.replace('/', '_')}.py")
    if not os.path.isfile(cache_file):
        logger.info("No cache file for captcha_type=%r at %s", captcha_type, cache_file)
        return None

    spec = importlib.util.spec_from_file_location("iamhuman_cache", cache_file)
    cache = importlib.util.module_from_spec(spec)
    # Mirror execute.py: register under the captcha_type name before exec.
    sys.modules[captcha_type] = cache
    spec.loader.exec_module(cache)
    logger.info("Loaded cache script %s", cache_file)
    return cache


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def solve(
    cdp_url: str,
    region: Optional[dict] = None,
    target_id: Optional[str] = None,
    captcha_type: Optional[str] = None,
    confirm_nudge: bool = False,
    use_cache: bool = True,
    watch_submit: Optional[bool] = None,
    discover: bool = False,
    settle: bool = True,
    prune_frames: bool = True,
    confirm_click_region: Optional[bool] = None,
    require_challenge: Optional[bool] = None,
) -> dict:
    """
    Attach to an already-running Chromium over CDP and have Halligan DRIVE the
    real page to solve the challenge currently shown.

    Args:
        cdp_url:     CDP endpoint of the caller's already-running Chromium, e.g.
                     "http://127.0.0.1:9222" or a ws:// devtools endpoint. This
                     is passed straight to chromium.connect_over_cdp(). We do NOT
                     launch a browser and do NOT navigate anywhere.
        region:      {"x","y","width","height"} in page pixels, or None. If
                     given it is used verbatim; otherwise it is discovered
                     best-effort (see _resolve_region).
        target_id:   CDP/Playwright target id of the page to drive, or None to
                     use the first context's first page.
        captcha_type:Optional hint. If a cache/<captcha_type>.py script exists it
                     is used for the stages (as execute.py does). It also gates
                     whether we bother to watch for a benchmark-style /submit.
        confirm_nudge: CALLER-CONTROLLED. When True, augment the stage-3 prompt
                     with a generic instruction to click the NEXT/submit
                     interactable (if one exists) at the end, so the agent
                     CONFIRMS its answer instead of selecting and stopping. Off
                     by default; solve() stays generic and the caller owns this
                     policy. No effect on cached runs or challenges without a
                     NEXT control. See iamhuman_prompt_nudge.
        use_cache:   When True (default) and captcha_type has a cache/<type>.py,
                     use the cached script. Set False to FORCE the agent (VLM)
                     path even when a cache exists -- useful to exercise a real
                     model (e.g. a local VLM) while still passing captcha_type
                     for the /submit watch.
        watch_submit: Tri-state control of the bounded /submit observation.
                     None (default) = auto heuristic (watch iff a cache module
                     was loaded). True = always watch (bounded). False = never
                     watch. Decoupling this from caching lets a caller run the
                     agent path AND still read an authoritative benchmark result.
        discover:    When True (and no explicit region given), attempt
                     cross-origin / Imperva deep-iframe challenge-region
                     discovery (find the hCaptcha challenge frame and use its
                     top-level bounding box). Off by default; falls back to the
                     full-viewport behaviour if nothing is found. See
                     _discover_cross_origin_challenge_region.
        settle:      When True (default), wait for the challenge region to stop
                     animating before screenshotting. hCaptcha animates the
                     challenge in; a mid-render shot makes get_frames
                     over-segment (41 vs ~11 frames) and blow token limits.
        require_challenge: Tri-state SAFETY guard. None (default) = auto: when
                     discover is on, REFUSE to drive the page if no cross-origin
                     challenge frame is found (the page is not a captcha right
                     now; driving it would make the model act on the app's own
                     UI, e.g. type hallucinated form values into a real login).
                     True = always require a discovered challenge; False = never
                     (legacy full-viewport fallback even with discover on). Only
                     affects the discover path. Returns solved=null + a clear
                     "no challenge present" detail when it bails.
        confirm_click_region: Tri-state RELIABLE submit. None (default) = auto:
                     click the hCaptcha Next/Verify/Skip control by GEOMETRY
                     (bottom-right of the region) iff the region was DISCOVERED
                     (cross-origin case) AND confirm_nudge is on AND the agent
                     path ran. True = always do the geometric confirm click;
                     False = never (rely solely on stage-3's own NEXT click).
                     This compensates for stage-2 frequently not marking the
                     submit control as NEXT, which makes stage-3's submit click
                     miss (it clicks a frame centre). See _confirm_click_region.

    Returns:
        {"solved": bool|None, "detail": str}
    """
    detail_parts: list[str] = []
    region_was_discovered = False

    with sync_playwright() as p:
        # --- Attach over CDP (Chromium-only) ---
        try:
            browser = p.chromium.connect_over_cdp(cdp_url)
        except Exception as e:
            raise RuntimeError(f"Failed to connect_over_cdp({cdp_url!r}): {e}") from e

        # connect_over_cdp only speaks the Chromium DevTools Protocol. If the
        # reached engine is not Chromium, fail loudly rather than silently
        # misbehaving.
        browser_type_name = getattr(browser.browser_type, "name", "chromium")
        if browser_type_name != "chromium":
            browser.close()
            raise RuntimeError(
                f"connect_over_cdp reached a non-Chromium engine "
                f"({browser_type_name!r}); CDP attach is Chromium-only."
            )

        try:
            # --- SETUP (hard failures here propagate as errors): selecting the
            #     wrong/missing page, an invalid region, or a failed screenshot
            #     are caller/input problems, not "attempted but unknown". They
            #     raise so the CLI reports {"error": ...} with a non-zero exit.
            #     We have NOT driven the page yet at this point. ---
            try:
                page, sel_note = _select_page(browser, target_id)
                detail_parts.append(sel_note)
                logger.info(sel_note)

                region_dict, region_note = _resolve_region(page, region, discover=discover)
                detail_parts.append(region_note)
                logger.info(region_note)
                # Did the region come from cross-origin discovery (vs explicit /
                # full-viewport)? Gates the default geometric confirm click.
                region_was_discovered = region_note.startswith(
                    "region: cross-origin discovery"
                )

                # SAFETY BAIL-OUT: discover was requested but found NO challenge
                # frame. The page is NOT a captcha right now (e.g. the multi-page
                # loop over-ran and the challenge already cleared to the app's own
                # form). Driving Halligan here would screenshot + ACT ON a
                # non-captcha page -- e.g. the model hallucinates form values and
                # types them into the real app (observed live on the target login
                # form). Refuse to drive: return solved=null so the caller's loop
                # re-classifies and moves on. Opt out with
                # require_challenge=False; default ON whenever discover is used.
                want_require = (
                    require_challenge
                    if require_challenge is not None
                    else discover
                )
                if want_require and discover and not region_was_discovered:
                    note = (
                        "no challenge present (discover found no cross-origin "
                        "challenge frame); refusing to drive a non-captcha page"
                    )
                    detail_parts.append(note)
                    logger.info(note)
                    return {"solved": None, "detail": "; ".join(detail_parts)}

                x, y = region_dict["x"], region_dict["y"]
                if settle:
                    captcha_image, did_settle = _screenshot_settled(page, region_dict)
                    detail_parts.append(
                        "region settled" if did_settle else "region did NOT settle"
                    )
                else:
                    captcha_image = Image.open(BytesIO(page.screenshot(clip=region_dict)))

                # Bind Halligan's action tools to the LIVE page.
                action_tools.set_page(page)

                frames = get_frames(x, y, captcha_image)
                raw_n = len(frames)
                if prune_frames:
                    frames = _prune_noise_frames(frames)
                detail_parts.append(
                    f"extracted {raw_n} frame(s)"
                    + (f" -> pruned to {len(frames)}" if len(frames) != raw_n else "")
                )

                # Load optional cached solution script (mirror execute.py).
                # use_cache=False forces the agent path even if a cache exists.
                cache = _load_cache(captcha_type) if use_cache else None
                if not use_cache:
                    detail_parts.append("cache: disabled by caller")
            except Exception as setup_err:
                logger.error("solve() setup failed: %s", setup_err)
                raise _SetupError(
                    f"solve setup failed before driving the page: {setup_err}"
                ) from setup_err

            # --- Stage 1: objective identification ---
            agent = GPTAgent(api_key=os.getenv("OPENAI_API_KEY"))
            if cache and hasattr(cache, "stage1"):
                objective = cache.stage1(frames)
                detail_parts.append("stage1: cached")
            else:
                objective = objective_identification(agent, frames)
                detail_parts.append("stage1: agent")
            agent.reset()

            # --- Stage 2: structure abstraction ---
            if cache and hasattr(cache, "stage2"):
                cache.stage2(frames)
                detail_parts.append("stage2: cached")
            else:
                structure_abstraction(agent, frames, objective)
                detail_parts.append("stage2: agent")
            agent.reset()

            # Decide the SUBMIT policy up front. The geometric confirm click
            # (bottom-right of the discovered region) is the RELIABLE submit; the
            # stage-3 NEXT-nudge is the model-driven one that frequently MISSES
            # (stage-2 rarely marks NEXT, so get_interactable falls back to a
            # frame centre). When the geometric confirm is active we SUPPRESS the
            # stage-3 nudge so a misfired model NEXT click cannot stray onto a
            # tile and toggle the wrong answer -- geometry owns the submit.
            is_agent_path = not (cache and hasattr(cache, "stage3"))
            do_confirm_click = (
                confirm_click_region
                if confirm_click_region is not None
                else (confirm_nudge and region_was_discovered and is_agent_path)
            )

            # --- Stage 3: solution composition (this performs the real
            #     clicks/drags on the page) ---
            # Caller-controlled, generic confirm nudge: only meaningful for the
            # agent (uncached) path; harmless otherwise. Restored in finally.
            nudge_active = False
            if confirm_nudge and is_agent_path and not do_confirm_click:
                try:
                    from iamhuman_prompt_nudge import enable_confirm_nudge
                    nudge_active = enable_confirm_nudge(True)
                    detail_parts.append("confirm_nudge: on")
                except Exception as e:
                    detail_parts.append(f"confirm_nudge: failed to enable ({e})")
            elif do_confirm_click and confirm_nudge:
                detail_parts.append(
                    "confirm_nudge: suppressed (geometric confirm owns submit)"
                )
            # Track selections during stage-3. When the geometric confirm owns
            # the submit (do_confirm_click), also SWALLOW stage-3's own NEXT click
            # so the single authoritative submit happens below -- and we can
            # refuse to submit an EMPTY selection (guaranteed fail -> 'Please try
            # again'), reloading the challenge instead.
            tracker = _SelectionTracker(own_submit=do_confirm_click)
            try:
                with tracker:
                    solved = _run_stage3_and_maybe_observe_submit(
                        page=page,
                        agent=agent,
                        frames=frames,
                        objective=objective,
                        cache=cache,
                        captcha_type=captcha_type,
                        detail_parts=detail_parts,
                        watch_submit=watch_submit,
                    )
            finally:
                if nudge_active:
                    try:
                        from iamhuman_prompt_nudge import enable_confirm_nudge
                        enable_confirm_nudge(False)
                    except Exception:
                        pass

            # Caller-side GEOMETRIC confirm: reliably click the hCaptcha
            # Next/Verify/Skip control (bottom-right of the discovered region)
            # after the agent finishes (policy decided above as do_confirm_click).
            if do_confirm_click:
                try:
                    # Re-read the region from DISCOVERY so we click the live
                    # challenge box, NOT a full-viewport re-resolve. Critical: if
                    # stage-3's own NEXT click already submitted and the challenge
                    # cleared, a full-viewport _resolve_region would return
                    # (0,0,1920,905) and we'd click the far page corner
                    # (1880,877) -- a wild stray click into the app (observed
                    # live). Re-discover instead: None => the challenge is GONE,
                    # so skip the confirm entirely (nothing to submit).
                    fresh = None
                    try:
                        fresh = _discover_cross_origin_challenge_region(page)
                    except Exception:
                        fresh = None
                    if fresh is not None:
                        live_region, _ = fresh
                    elif region_was_discovered:
                        # Challenge no longer discoverable: it already cleared
                        # (stage-3 submitted) OR transitioned. Do NOT click a
                        # stale/guessed location.
                        live_region = None
                    else:
                        live_region = region_dict
                    if live_region is None:
                        note = (
                            "confirm: skipped (challenge already cleared/gone "
                            "after stage-3; no stray click)"
                        )
                        detail_parts.append(note)
                        logger.info(note)
                    elif tracker.select_count == 0:
                        # The agent selected NOTHING. Submitting empty is a
                        # guaranteed fail on a select set; reload for a fresh
                        # challenge instead of burning the attempt.
                        note = _refresh_click_region(page, live_region)
                        detail_parts.append(note)
                        logger.info(note)
                    else:
                        note = _confirm_click_region(page, live_region)
                        detail_parts.append(
                            f"{note} ({tracker.select_count} tile(s) selected)"
                        )
                        logger.info(note)
                except Exception as e:
                    detail_parts.append(f"confirm: click failed ({e})")
            agent.reset()

            detail = "; ".join(detail_parts)
            return {"solved": solved, "detail": detail}

        except _SetupError:
            # Hard setup failure (bad target_id, bad region, failed screenshot):
            # propagate so the CLI emits {"error": ...} with a non-zero exit.
            raise
        except Exception as e:
            # A failure DURING stage execution (after we committed to driving the
            # page) is still a "completed attempt" from the CLI's perspective
            # (exit 0), with solved unknown.
            logger.error("solve() failed during stages: %s", e)
            logger.error(traceback.format_exc())
            detail_parts.append(f"error during solve: {e}")
            return {"solved": None, "detail": "; ".join(detail_parts)}

        finally:
            # Never close the caller's pages/contexts: we attached to THEIR
            # browser. Only release our client-side CDP connection.
            try:
                browser.close()
            except Exception:
                pass


def _run_stage3_and_maybe_observe_submit(
    page: Page,
    agent,
    frames,
    objective: str,
    cache,
    captcha_type: Optional[str],
    detail_parts: list[str],
    watch_submit: Optional[bool] = None,
):
    """
    Run stage 3 (which drives the real page). Decide whether to watch for a
    benchmark-style /submit response.

    - Only benchmark-style targets have a /submit endpoint. Real third-party
      targets do not, so for those we MUST NOT wait on one. We treat the absence
      of /submit as "unknown" (None), never as failure.
    - watch_submit tri-state: None = auto (watch iff a cache module was loaded,
      the benchmark-style heuristic); True = always watch; False = never. This
      lets a caller run the AGENT path and still read an authoritative /submit
      (e.g. captcha_type set for the watch, use_cache=False for real reasoning).

    Returns bool when /submit was observed, else None.
    """
    def do_stage3():
        if cache and hasattr(cache, "stage3"):
            obs_frames, _, _, _, _, _ = get_observation(frames)
            cache.stage3(obs_frames)
            detail_parts.append("stage3: cached")
        else:
            solution_composition(agent, frames, objective)
            detail_parts.append("stage3: agent")

    if watch_submit is None:
        watch_submit = bool(cache)  # auto: benchmark-style heuristic
    if not watch_submit:
        do_stage3()
        detail_parts.append(
            "no /submit watched (non-benchmark target); solved=null = actions "
            "performed, caller decides"
        )
        return None

    # Benchmark-style: watch for /submit but with a SHORT bounded timeout so we
    # never hang. Absence -> None (unknown), not False.
    try:
        with page.expect_response(
            lambda r: "/submit" in r.url, timeout=SUBMIT_WAIT_MS
        ) as response_info:
            do_stage3()
        response = response_info.value
        data = response.json()
        solved = data.get("solved", None)
        detail_parts.append(f"/submit observed: solved={solved}")
        return solved
    except Exception:
        # No /submit within the bounded window: actions were still performed.
        detail_parts.append(
            f"no /submit within {SUBMIT_WAIT_MS}ms; treating as unknown (null)"
        )
        return None
