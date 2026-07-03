#!/usr/bin/env python
"""
iamhuman_smoke.py -- prove the CDP-attach + page-selection + region plumbing of
iamhuman_solve.solve() WITHOUT a real challenge and WITHOUT an OpenAI key.

What it does:
  1. Launches a throwaway local Chromium with a fixed --remote-debugging-port
     (this stands in for the caller's externally-launched Chrome that iamhuman
     hands us).
  2. Opens a trivial about:blank-ish page with a clickable element.
  3. STUBS the VLM agent and all three Halligan stages on the iamhuman_solve
     module, so no OpenAI call and no heavy model load happens. The stubbed
     stage3 performs a real page.mouse click via action_tools to prove the live
     page is actually being driven.
  4. Calls solve(cdp_url=...) and asserts it returns {"solved": null, "detail": ...}.

The real VLM solve (real models + OPENAI_API_KEY + a real challenge) stays a
separate MANUAL test; this smoke test only exercises the plumbing.

Run:
    pixi run python iamhuman_smoke.py
Exit code 0 = plumbing proven; non-zero = failure (message on stderr).
"""

from __future__ import annotations

import os
import sys
import socket
import subprocess
import urllib.request

# Some Halligan modules (e.g. halligan.utils.vision_tools) construct a GPTAgent /
# OpenAI client at IMPORT time, which raises if no API key is present. This smoke
# test must run WITHOUT a real key and makes NO OpenAI calls (stages are stubbed),
# so we plant a harmless placeholder before importing anything Halligan. A real
# run gets its real key from halligan/.env via iamhuman_solve.
os.environ.setdefault("OPENAI_API_KEY", "sk-smoke-placeholder-not-used")

from playwright.sync_api import sync_playwright

import iamhuman_solve
import halligan.utils.action_tools as action_tools


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _find_chromium_executable() -> str:
    """Use the Chromium that Playwright already installed for this env."""
    with sync_playwright() as p:
        path = p.chromium.executable_path
    if not path:
        raise RuntimeError("Could not locate a Playwright Chromium executable.")
    return path


def _wait_for_cdp(port: int, timeout_s: float = 20.0) -> str:
    """Poll the DevTools /json/version endpoint until the browser is ready."""
    import time

    deadline = time.time() + timeout_s
    url = f"http://127.0.0.1:{port}/json/version"
    last_err = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as resp:
                if resp.status == 200:
                    return f"http://127.0.0.1:{port}"
        except Exception as e:  # connection refused until it boots
            last_err = e
            time.sleep(0.2)
    raise RuntimeError(f"Chromium DevTools never came up on :{port}: {last_err}")


# ---------------------------------------------------------------------------
# Stubs: replace the VLM agent + the three stages so no OpenAI / model load.
# ---------------------------------------------------------------------------

class _StubAgent:
    def __init__(self, *args, **kwargs):
        pass

    def __call__(self, *args, **kwargs):
        return "", {}

    def reset(self):
        pass


_clicked = {"did": False}


def _stub_stage1(agent, frames):
    print("[smoke] stub stage1 (objective_identification)", file=sys.stderr)
    return "stub objective"


def _stub_stage2(agent, frames, objective):
    print("[smoke] stub stage2 (structure_abstraction)", file=sys.stderr)
    return None


def _stub_stage3(agent, frames, objective):
    # Prove the LIVE page is actually drivable through action_tools: click the
    # top-left-ish of the page via the same page.mouse path the real tools use.
    print("[smoke] stub stage3 (solution_composition) -> real click", file=sys.stderr)
    action_tools.page.mouse.click(20, 20)
    _clicked["did"] = True
    return None


def _install_stubs():
    iamhuman_solve.GPTAgent = _StubAgent
    iamhuman_solve.objective_identification = _stub_stage1
    iamhuman_solve.structure_abstraction = _stub_stage2
    iamhuman_solve.solution_composition = _stub_stage3


def main() -> int:
    port = _free_port()
    chromium = _find_chromium_executable()

    # Externally-launched Chromium with a remote-debugging port == the caller's
    # browser we attach to over CDP. --user-data-dir keeps it isolated/throwaway.
    import tempfile

    user_data_dir = tempfile.mkdtemp(prefix="iamhuman-smoke-")
    args = [
        chromium,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={user_data_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--headless=new",
        "--remote-allow-origins=*",
        "about:blank",
    ]
    print(f"[smoke] launching throwaway Chromium on CDP port {port}", file=sys.stderr)
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    try:
        cdp_url = _wait_for_cdp(port)
        print(f"[smoke] CDP ready at {cdp_url}", file=sys.stderr)

        # Put a trivial, clickable challenge-ish page in front of the attacher.
        # We do this via a short-lived Playwright attach of our own so the page
        # already exists when solve() attaches.
        with sync_playwright() as p:
            b = p.chromium.connect_over_cdp(cdp_url)
            ctx = b.contexts[0] if b.contexts else b.new_context()
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.set_content(
                """
                <html><body style="margin:0;background:#eee">
                  <button id="b" style="position:absolute;left:0;top:0;
                    width:120px;height:60px">click me</button>
                  <div id="out" style="margin-top:80px">untouched</div>
                  <script>
                    document.getElementById('b').addEventListener('click',
                      () => { document.getElementById('out').textContent = 'CLICKED'; });
                  </script>
                </body></html>
                """
            )
            page.wait_for_timeout(100)
            b.close()  # release our attach; the browser + page stay alive

        # Install stubs THEN call the real solve() plumbing.
        _install_stubs()
        result = iamhuman_solve.solve(cdp_url=cdp_url, region=None,
                                      target_id=None, captcha_type=None)

        print(f"[smoke] solve() returned: {result}", file=sys.stderr)

        # --- Assertions ---
        assert isinstance(result, dict), f"result not a dict: {result!r}"
        assert result.get("solved") is None, (
            f"expected solved=None for stubbed/non-benchmark run, got "
            f"{result.get('solved')!r}"
        )
        assert isinstance(result.get("detail"), str) and result["detail"], (
            "expected a non-empty detail string"
        )
        assert _clicked["did"], "stub stage3 did not run -> page was not driven"

        # Verify the live page actually received the click driven by action_tools.
        with sync_playwright() as p:
            b = p.chromium.connect_over_cdp(cdp_url)
            ctx = b.contexts[0]
            page = ctx.pages[0]
            out = page.locator("#out").inner_text()
            b.close()
        assert out == "CLICKED", (
            f"live page was not driven by action_tools click; #out={out!r}"
        )

        print("[smoke] PASS: CDP attach + page-selection + region plumbing + "
              "live-page drive all work; solved=null as expected.", file=sys.stderr)
        # Mirror the CLI's single-JSON-on-stdout discipline for easy scripting.
        import json
        print(json.dumps(result))
        return 0

    finally:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            proc.kill()


if __name__ == "__main__":
    sys.exit(main())
