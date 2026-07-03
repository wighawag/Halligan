# manual_test: real-VLM, real-challenge harness for iamhuman_solve

MANUAL-TEST helpers (not the committed capability) for step A: prove Halligan
actually drives a real challenge through `solve()`, with real models + a real
`OPENAI_API_KEY`.

## Why the local benchmark (not a live hCaptcha)

A live hCaptcha decides server-side whether to show an image challenge; the
public test sitekey usually just auto-passes on the checkbox (no image grid), so
there is nothing for Halligan to solve. Halligan's bundled **benchmark** serves
self-contained, static challenge pages that ALWAYS render the image challenge,
and exposes a `/submit` that reports authoritative success. That is the reliable
step-A target.

## Prerequisites

- `OPENAI_API_KEY` in `halligan/.env` (paid API key with a little credit).
- Models downloaded (`bash get_models.sh`) and pixi env installed.
- A system Chrome/Chromium on PATH.
- `python3 -m venv` available (the server helper makes a tiny flask venv).

## Run it (three terminals)

Terminal 1 - the benchmark server (standalone Flask, no Docker):

```bash
cd halligan
./manual_test/run_benchmark_server.sh
# serves http://127.0.0.1:3334 ; hCaptcha at /hcaptcha/15
```

Terminal 2 - a real Chrome with a CDP port, pointed at the challenge:

```bash
cd halligan
./manual_test/launch_chrome_cdp.sh
# opens http://127.0.0.1:3334/hcaptcha/15 with --remote-debugging-port=9222
```

Terminal 3 - stage the challenge, build the request, run the solver:

```bash
cd halligan
# Navigate + click the checkbox so the image challenge is revealed
# (mirrors execute.py prepare_captcha), and capture the page target id:
TID=$(pixi run python manual_test/prepare_target.py \
        --cdp http://127.0.0.1:9222 \
        --url http://127.0.0.1:3334/hcaptcha/15 \
        --type hcaptcha)

# Build the request for that exact tab, with the hcaptcha hint
# (enables cache reuse + the bounded /submit watch for authoritative success):
./manual_test/make_request.sh 9222 hcaptcha > manual_test/request.json
cat manual_test/request.json

# Run the real solve:
pixi run python solve_one.py < manual_test/request.json
```

Watch the Chrome window: Halligan screenshots the challenge region, reasons over
the frames, and clicks/drags the live challenge. stdout is one JSON object. With
the `hcaptcha` hint against the benchmark, `/submit` is observed, so you may get
an authoritative `{"solved": true|false, ...}`. Against a non-benchmark target it
would be `{"solved": null, ...}` (actions performed, caller decides).

## Notes / knobs

- `run_benchmark_server.sh` - standalone benchmark on :3334 (Flask only).
- `launch_chrome_cdp.sh [URL] [PORT]` - throwaway-profile Chrome on a CDP port.
- `prepare_target.py` - navigate + reveal the challenge; prints the target id;
  sets viewport 1344x768 so samples.py regions line up if you pass a region.
- `make_request.sh [PORT] [CAPTCHA_TYPE]` - builds request.json from the active
  tab. Omit CAPTCHA_TYPE for the null / non-benchmark path.
- To clip a specific region instead of full viewport, edit request.json and set
  `"region": {"x":..,"y":..,"width":..,"height":..}` (hCaptcha sample 15 region
  from samples.py: x=473, y=85, width=398, height=598).
- These harness scripts are tracked. Only the generated `request.json` is
  gitignored (it may hold a live CDP target id and is rebuilt each run).
