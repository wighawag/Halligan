# iamhuman: Halligan as a "solve the challenge on a browser I hand you" capability

This is an additive wrapper around Halligan. It does NOT change upstream
behaviour in `halligan/halligan/**`. It lets a caller hand Halligan an
ALREADY-RUNNING Chromium (over CDP, sitting on a challenge) and have Halligan
**drive the real page itself** to attempt the challenge.

Halligan is good at driving the live page: its action tools (`halligan/utils/
action_tools.py`) click/drag the page directly via `page.mouse.*`. We are NOT
extracting coordinates out of Halligan; we let it act.

## Files

| File | Role |
| --- | --- |
| `iamhuman_solve.py` | The capability. One pure function `solve(...)`. All real logic lives here. |
| `solve_one.py` | Thin stdin/stdout JSON CLI shell (the seam). No logic. |
| `iamhuman_smoke.py` | Plumbing smoke test: real CDP attach + stubbed stages, no OpenAI/models. |
| `iamhuman_local_vlm.py` | Opt-in shim to run against a local OpenAI-compatible VLM (e.g. llama.cpp/Qwen) instead of OpenAI. |
| `iamhuman_prompt_nudge.py` | Opt-in, generic stage-3 confirm nudge (caller-controlled via `confirmNudge`). |
| `serve.py` | HTTP RPC wrapper: `POST /solve` (same JSON as the CLI) over the SAME `solve()`. Stdlib only (OpenAI path). |
| `serve_local.py` | Same HTTP server wired to a LOCAL VLM (imports the shim first, reuses serve.py). |
| `IAMHUMAN.md` | This document. |

The CLI is deliberately dumb so a future `serve.py` (FastAPI/Flask `POST /solve`
with the same JSON in/out) is a ~15-line wrapper over the SAME `solve()`.

## The function

```python
solve(cdp_url: str,
      region: dict | None,
      target_id: str | None,
      captcha_type: str | None) -> dict
```

It:

1. Connects to an already-running Chromium with
   `p.chromium.connect_over_cdp(cdp_url)`. It does NOT launch a browser and does
   NOT `goto` any benchmark URL: the caller's browser is already on the
   challenge.
2. Selects the page to drive (see "targetId resolution" below).
3. Resolves the challenge region (see "Region resolution"), screenshots it, and
   builds `frames = get_frames(x, y, captcha_image)`.
4. Calls `action_tools.set_page(page)` and runs stage1 -> stage2 -> stage3
   against that page (mirrors `execute.py`'s non-cached path; can reuse a cached
   `cache/<captcha_type>.py` script when `captcha_type` is given and a cache file
   exists).
5. Returns `{"solved": <bool|null>, "detail": "<what happened>"}`.

`solve()` is synchronous (Halligan uses the Playwright sync API throughout) and
never closes the caller's pages/contexts. It only releases its own client-side
CDP connection.

## CLI contract (the seam)

`solve_one.py` reads ONE JSON object from stdin and prints EXACTLY ONE JSON
object to stdout. All logs go to stderr.

stdin:

```json
{
  "cdpUrl": "http://127.0.0.1:9222",
  "region": {"x": 473, "y": 85, "width": 398, "height": 598},
  "targetId": null,
  "captchaType": null
}
```

- `cdpUrl` (required, string): CDP endpoint of the caller's Chromium. Either the
  DevTools HTTP base (e.g. `http://127.0.0.1:9222`) or a `ws://` devtools
  endpoint; both are accepted by `connect_over_cdp`.
- `region` (object or null): `{x, y, width, height}` in page pixels.
- `targetId` (string or null): CDP/Playwright target id of the page to drive.
- `captchaType` (string or null): optional hint; enables cache reuse and gates
  the `/submit` watch.
- `confirmNudge` (bool, default false): CALLER-CONTROLLED. When true, augment the
  agent (uncached) stage-3 prompt with a generic instruction to click the
  NEXT/submit interactable (if one exists) at the end, so the model CONFIRMS its
  answer instead of selecting and stopping. `solve()` stays generic; the caller
  owns this policy. No effect on cached runs or challenges without a NEXT
  control. See `iamhuman_prompt_nudge.py`.
- `useCache` (bool, default true): when false, force the agent (VLM) path even if
  a `cache/<captchaType>.py` exists. Lets you exercise a real model while still
  passing `captchaType` for the `/submit` watch.
- `watchSubmit` (bool or null, default null): tri-state control of the bounded
  `/submit` observation. null = auto (watch iff a cache was loaded); true =
  always watch; false = never. Decoupled from caching so the agent path can also
  read an authoritative benchmark result.
- `discover` (bool, default false): when true and no explicit `region` is given,
  attempt cross-origin / Imperva deep-iframe challenge discovery (find the
  hCaptcha challenge frame, use its top-level bounding box). Falls back to full
  viewport if nothing is found. See the Imperva section below.

stdout, success:

```json
{"solved": null, "detail": "selected page ...; region: ...; stage3: agent; ..."}
```

stdout, hard error:

```json
{"error": "Failed to connect_over_cdp('http://127.0.0.1:9222'): ..."}
```

Exit codes:

- `0`  -> a completed attempt (even if `solved` is `null` or `false`).
- `2`  -> bad input (empty/invalid stdin, missing `cdpUrl`).
- `1`  -> hard runtime error (CDP connect failure, non-Chromium engine).

Run:

```bash
pixi run python solve_one.py < request.json
```

### HTTP server (same seam, same solve())

`serve.py` exposes the exact same JSON contract over HTTP, stdlib only (no new
deps), calling the SAME `solve()`:

```bash
pixi run python serve.py --host 127.0.0.1 --port 8754
#   GET  /health -> {"status":"ok"}
#   POST /solve  -> body = the request JSON above; response = {"solved","detail"}
#                   bad input -> 400 {"error"}; CDP/engine/setup -> 502 {"error"}
```

Verified end to end: `POST /solve` against the benchmark hCaptcha returns HTTP
200 `{"solved": true, ...}` with an authoritative `/submit`, identical to the
CLI path.

For a LOCAL VLM, use `serve_local.py` (imports `iamhuman_local_vlm` first, then
reuses serve.py):

```bash
pixi run python serve_local.py --port 8755     # HALLIGAN_VLM_* env applies
```

Verified end to end against local Qwen: `POST /solve` with
`{"useCache": false, "watchSubmit": true, "confirmNudge": true, "captchaType":
"hcaptcha", ...}` runs ALL THREE stages via Qwen, the model submits, `/submit`
fires, and an authoritative result is returned over HTTP.

## `solved` semantics ("null = actions performed, caller decides")

- `true` / `false` : **authoritative**, and ONLY emitted when a benchmark-style
  `/submit` response was actually observed within a short bounded timeout.
- `null` : actions WERE performed on the real page; authoritative success is the
  **caller's** to determine.

This matters because real third-party targets (e.g. an hCaptcha behind a WAF) do
NOT have the benchmark's `/submit` XHR. So `solve()` never relies on, and never
hangs waiting for, a `/submit` that will not come. It only watches for `/submit`
when it looks benchmark-style (a `cache/<captchaType>.py` was loaded), and even
then with a short bounded timeout. Absence of `/submit` is treated as **unknown
(`null`)**, never as failure.

## Region resolution (precedence)

1. **Caller-provided `region`** -> used verbatim.
2. **Cross-origin / Imperva discovery** (opt-in via `discover: true`) -> find the
   hCaptcha challenge frame among `page.frames` and use its host iframe's
   top-level bounding box. See below.
3. **Full-viewport fallback** -> screenshot the whole viewport and let
   `get_frames()` carve the challenge (it trims uniform margins). Used when no
   region given and discovery is off or finds nothing.

## Imperva / cross-origin deep-iframe (IMPLEMENTED, opt-in)

Function: `_discover_cross_origin_challenge_region(page)` in `iamhuman_solve.py`
Enable per request with `"discover": true`
(default off, so existing behaviour is unchanged).

KEY FINDING that made this small: Halligan drives with `page.mouse.*` at
**top-level viewport pixels**, and Playwright's `ElementHandle.bounding_box()`
already returns **top-level** coordinates for elements inside nested
cross-origin frames (it accumulates the iframe offsets for us). A top-level
`page.mouse.click` also hit-tests through cross-origin iframes to the content
behind the pixel. So:

- **No manual offset math** is needed: read the challenge host iframe's
  `bounding_box()` -> that IS the top-level region.
- **No `action_tools` change** is needed: top-level clicking already reaches the
  nested challenge. (Verified: `manual_test/test_cross_origin_discovery.py`
  builds a real cross-origin nesting, asserts the discovered region equals the
  iframe position AND that a top-level click activates a button inside the nested
  cross-origin frame.)

The remaining work was just **identifying** the challenge frame among many (WAF,
analytics, the hCaptcha checkbox vs the challenge popup). `score_challenge_frame`
(pure, unit-tested) scores frames on hCaptcha host/url hints, visible box size
(rejects the small checkbox / invisible frames), and grid/verify/text signals.

RESIDUAL RISKS (honest):
- Heuristic identification: tuned for hCaptcha signatures; a very different real
  page may need tweaks. Returns None -> safe fallback to full viewport.
- DRAG/SLIDE challenges that span coordinates: top-level clicking is proven;
  drag/slide across a nested frame is the same pixel approach but untested on a
  real nested target. Clicks first.
- Discovery must run when the challenge popup is already OPEN (the prepare step /
  caller opens it); a closed challenge has no visible box and scores out.

## Non-obvious decisions (recorded per task constraints)

- **targetId resolution.** Playwright's sync API does not expose a page's CDP
  `targetId` as a stable public attribute. `solve()` resolves it best-effort via
  a fresh CDP session: `page.context.new_cdp_session(page)` then
  `Target.getTargetInfo` -> `targetInfo.targetId`. Behaviour:
  - if `targetId` matches a page -> that page is driven;
  - if ids resolve but none match -> hard error (`_SetupError`; we do not
    silently guess);
  - if ids cannot be resolved on this build -> fall back to the first/active
    page and SAY SO in `detail`.
  With no `targetId`, the first context's first page is used.
- **`/submit` wait bound.** `SUBMIT_WAIT_MS = 4000`. Only watched when a cache
  module was loaded (benchmark-style heuristic). On timeout we return `null`
  (unknown), never `false`. This guarantees we never hang on a real target.
- **Engine check.** `connect_over_cdp` is Chromium-only. If the reached engine
  is not Chromium, `solve()` fails loudly with a clear message.
- **No teardown of caller state.** `solve()` only does `browser.close()` on its
  own CDP client connection; it never closes the caller's pages/contexts.
- **Hard vs soft errors.** `solve()` splits failures into two classes:
  - **Hard** (raise -> CLI `{"error": ...}`, exit non-zero): bad input, CDP
    connect failure, non-Chromium engine, AND any *setup* failure that happens
    BEFORE the page is driven (unresolvable/non-matching `targetId`, an invalid
    `region`, a failed screenshot, frame extraction). These are caller/input
    problems, surfaced via an internal `_SetupError`.
  - **Soft** (`{"solved": null, ...}` with the error in `detail`, CLI exit 0): a
    failure DURING stage execution, i.e. after we committed to driving the page.
    That is a *completed attempt* with unknown outcome.

## Local VLM (llama.cpp / Qwen) instead of OpenAI

`iamhuman_local_vlm.py` lets you point Halligan at a local OpenAI-compatible VLM
server. It works because the OpenAI SDK honors `OPENAI_BASE_URL`, so only the
model name needs overriding. Config via env (llama.cpp defaults shown):

- `HALLIGAN_VLM_BASE_URL` (default `http://192.168.1.150:8080/v1`)
- `HALLIGAN_VLM_MODEL` (default `Qwen3.6-35B-A3B-Uncensored-Aggressive`)
- `HALLIGAN_VLM_API_KEY` (default `sk-noauth`; llama.cpp ignores it)

The model MUST be vision-capable (Halligan sends images every call). See
`manual_test/README.md` for how to A/B it against OpenAI on the benchmark.

### TODO: do this properly upstream (recorded signal)

This is a SHIM. Upstream `GPTAgent` hardcodes `model="gpt-4o-2024-11-20"` and an
OpenAI client with no `base_url`, and `halligan.utils.vision_tools` builds a
`GPTAgent` AT IMPORT TIME. The shim therefore (1) sets `OPENAI_BASE_URL` before
import and (2) monkeypatches the model on the already-built `vision_tools.agent`
plus `GPTAgent.__init__`. The PROPER fix is to give `GPTAgent` first-class
`base_url` + `model` parameters (constructor args and/or env), make
`vision_tools` build its agent lazily, and thread the choice through. That change
belongs in `halligan/halligan/**` and should replace this shim. Until then, keep
the shim isolated to the iamhuman files.

## Environment

`solve()` loads `halligan/.env` (and respects already-exported env). It needs:

- `OPENAI_API_KEY` -> the GPT VLM agent (`halligan/agents/agent.py`).
- The downloaded models -> `bash get_models.sh` (CLIP / FastSAM / DINOv2), which
  are loaded lazily by the real stages.

`.env` stays gitignored. Do not commit secrets.

## Testing

Plumbing (no key, no models, no real challenge):

```bash
pixi run python iamhuman_smoke.py
```

This launches a throwaway local Chromium with a remote-debugging port, opens a
trivial clickable page, STUBS the agent + three stages, and asserts `solve()`
returns `{"solved": null, "detail": ...}` while the stubbed stage3 actually
drives a real `page.mouse` click on the live page (verified via the page's DOM).

The real VLM, real-challenge solve (needs models + `OPENAI_API_KEY`) is a
separate **manual** step.
