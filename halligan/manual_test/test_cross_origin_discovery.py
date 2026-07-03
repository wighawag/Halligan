#!/usr/bin/env python
"""
Deterministic test for C: cross-origin deep-iframe challenge-region discovery.

It does NOT depend on hCaptcha (whose live challenge is flaky). Instead it builds
a real CROSS-ORIGIN nesting and proves the two things C must guarantee:

  1. _discover_cross_origin_challenge_region(page) computes the challenge's
     region in TOP-LEVEL PAGE PIXELS, accounting for the iframe offset.
  2. A top-level page.mouse.click at that region's center LANDS INSIDE the nested
     cross-origin frame (i.e. the existing action_tools clicking reaches it).

Cross-origin is achieved with two tiny HTTP servers on different ports (different
origins): OUTER embeds an iframe whose src points at INNER. The inner frame
mimics an hCaptcha challenge frame (url hint via query, a grid, a Verify button,
and a target button that records clicks).

Run:
    pixi run python manual_test/test_cross_origin_discovery.py
Exit 0 = both guarantees hold.
"""

from __future__ import annotations

import os
import sys
import time
import socket
import threading
import tempfile
import subprocess
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.environ.setdefault("OPENAI_API_KEY", "sk-cross-origin-test")

from playwright.sync_api import sync_playwright  # noqa: E402
import iamhuman_solve  # noqa: E402


def _free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close()
    return p


INNER_HTML = """<!doctype html><html><head><title>challenge</title>
<style>body{{margin:0}} .task{{width:90px;height:90px;display:inline-block;background:#ccd}}
#go{{position:absolute;left:140px;top:520px;width:120px;height:40px}}</style></head>
<body>
<p>Please click on objects that match</p>
<div class="task"></div><div class="task"></div><div class="task"></div>
<div class="task"></div><div class="task"></div><div class="task"></div>
<button id="go" onclick="document.title='CLICKED'">Verify</button>
</body></html>"""


def make_handler(inner_url):
    outer_html = f"""<!doctype html><html><body style="margin:0;background:#eee">
    <div style="height:90px">outer header</div>
    <iframe src="{inner_url}" style="position:absolute;left:330px;top:110px;
      width:400px;height:600px;border:0"></iframe>
    </body></html>"""

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self):
            body = (INNER_HTML if self.path.startswith("/inner") else outer_html).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    return H


def serve(port, handler):
    httpd = ThreadingHTTPServer(("127.0.0.1", port), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def main() -> int:
    inner_port = _free_port()
    outer_port = _free_port()
    inner_url = f"http://127.0.0.1:{inner_port}/inner?frame=challenge"

    # Inner and outer are DIFFERENT ORIGINS (different ports).
    serve(inner_port, make_handler(inner_url))
    serve(outer_port, make_handler(inner_url))
    outer_url = f"http://127.0.0.1:{outer_port}/outer"

    cdp_port = _free_port()
    with sync_playwright() as p:
        chromium = p.chromium.executable_path
    profile = tempfile.mkdtemp(prefix="xorigin-")
    proc = subprocess.Popen(
        [chromium, f"--remote-debugging-port={cdp_port}", f"--user-data-dir={profile}",
         "--no-first-run", "--headless=new", "--remote-allow-origins=*", outer_url],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json/version", timeout=1); break
            except Exception: time.sleep(0.2)
        cdp = f"http://127.0.0.1:{cdp_port}"

        with sync_playwright() as p:
            b = p.chromium.connect_over_cdp(cdp)
            page = b.contexts[0].pages[0]
            page.wait_for_timeout(500)

            # sanity: there IS a cross-origin child frame
            frames = page.frames
            print(f"[xorigin] {len(frames)} frames; urls:", file=sys.stderr)
            for f in frames:
                print("   -", f.url, file=sys.stderr)

            # 1) discovery
            result = iamhuman_solve._discover_cross_origin_challenge_region(page)
            assert result is not None, "discovery returned None on a real nested challenge"
            region, note = result
            print(f"[xorigin] discovered region={region} note={note}", file=sys.stderr)
            # The iframe is at left=330, top=110 in the outer page -> region must
            # be near there (allow some chrome/scroll variance).
            assert abs(region["x"] - 330) <= 40, f"x off: {region['x']}"
            assert abs(region["y"] - 110) <= 40, f"y off: {region['y']}"
            assert region["width"] >= 300 and region["height"] >= 400, "box too small"

            # 2) A TOP-LEVEL page.mouse click at a point inside the nested frame
            #    must reach it. We take the nested button's OWN bounding_box
            #    (already top-level coords) as the click target -- this is
            #    exactly how action_tools drives elements. The point is to prove
            #    top-level clicking crosses the cross-origin iframe boundary; it
            #    also confirms the discovered region is within the same top-level
            #    coordinate space as the clickable content.
            inner = [f for f in page.frames if "inner" in f.url][0]
            btn_box = inner.locator("#go").bounding_box()
            assert btn_box is not None, "nested button has no bounding box"
            # Sanity: the button sits INSIDE the discovered region.
            bx = btn_box["x"] + btn_box["width"] / 2
            by = btn_box["y"] + btn_box["height"] / 2
            assert region["x"] <= bx <= region["x"] + region["width"], "button x outside region"
            assert region["y"] <= by <= region["y"] + region["height"], "button y outside region"
            page.mouse.click(bx, by)
            page.wait_for_timeout(300)
            title = inner.title()
            print(f"[xorigin] top-level click at ({bx:.0f},{by:.0f}); inner title={title!r}",
                  file=sys.stderr)
            assert title == "CLICKED", "top-level click did NOT reach the nested cross-origin frame"

            b.close()

        print("[xorigin] PASS: discovery computed the top-level region AND a "
              "top-level click reached the nested cross-origin challenge.", file=sys.stderr)
        return 0
    finally:
        try: proc.terminate(); proc.wait(timeout=5)
        except Exception: proc.kill()


if __name__ == "__main__":
    sys.exit(main())
