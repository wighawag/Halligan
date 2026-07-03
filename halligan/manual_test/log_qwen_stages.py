#!/usr/bin/env python
"""
log_qwen_stages.py -- run ONE solve pass against a live challenge with the LOCAL
VLM and LOG EACH STAGE's raw model reply verbatim, so we can see exactly what the
model emitted (and where it goes wrong, e.g. relate(frame_id=, frame_id=)).

It wraps the agent so every agent(prompt, images) call is captured: the prompt
size, image count, and the FULL response text, written to a log file and stderr.

Usage:
    pixi run python manual_test/log_qwen_stages.py --cdp http://127.0.0.1:9333 \
        [--out /tmp/qwen_stages.log] [--openai]

Default uses the local VLM (Qwen). --openai uses the OpenAI key instead.
"""

from __future__ import annotations

import os
import sys
import argparse

# Decide endpoint BEFORE importing halligan.
_USE_OPENAI = "--openai" in sys.argv
if not _USE_OPENAI:
    import iamhuman_local_vlm  # noqa: F401  side-effect: redirect endpoint

from io import BytesIO  # noqa: E402
from PIL import Image  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

import iamhuman_solve as S  # noqa: E402
from halligan.utils.layout import get_frames  # noqa: E402
import halligan.utils.action_tools as action_tools  # noqa: E402
from halligan.agents import GPTAgent  # noqa: E402
from halligan.stages.stage1 import objective_identification  # noqa: E402
from halligan.stages.stage2 import structure_abstraction  # noqa: E402
from halligan.stages.stage3 import solution_composition  # noqa: E402

if not _USE_OPENAI:
    iamhuman_local_vlm.apply()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cdp", default="http://127.0.0.1:9333")
    ap.add_argument("--out", default="/tmp/qwen_stages.log")
    ap.add_argument("--openai", action="store_true")
    args = ap.parse_args()

    log = open(args.out, "w")

    def emit(*a):
        line = " ".join(str(x) for x in a)
        print(line, file=sys.stderr)
        log.write(line + "\n")
        log.flush()

    # Wrap the agent so every call's prompt + raw reply is logged.
    call_no = {"n": 0}

    class LoggingAgent(GPTAgent):
        def __call__(self, prompt, images=None, image_captions=None):
            images = images or []
            call_no["n"] += 1
            n = call_no["n"]
            emit(f"\n===== AGENT CALL {n}: {len(images)} image(s), prompt {len(prompt)} chars =====")
            emit(f"----- PROMPT (first 600 chars) -----\n{prompt[:600]}")
            content, meta = super().__call__(prompt, images, image_captions)
            emit(f"----- RAW REPLY -----\n{content}")
            emit(f"----- meta tokens={meta.get('total_tokens')} -----")
            return content, meta

    # Attach to the live challenge.
    with sync_playwright() as p:
        b = p.chromium.connect_over_cdp(args.cdp)
        page = b.contexts[0].pages[0]
        r = S._discover_cross_origin_challenge_region(page)
        if not r:
            emit("NO challenge present; open it first (run the spike).")
            return 1
        region, note = r
        emit(f"discovery: {note}")
        x, y = region["x"], region["y"]
        captcha = Image.open(BytesIO(page.screenshot(clip=region)))
        action_tools.set_page(page)
        frames = get_frames(x, y, captcha)
        emit(f"frames extracted: {len(frames)}")

        agent = LoggingAgent(api_key=os.getenv("OPENAI_API_KEY"))

        try:
            emit("\n######## STAGE 1: objective_identification ########")
            objective = objective_identification(agent, frames)
            agent.reset()
            emit(f"\n>>> OBJECTIVE: {objective}")

            emit("\n######## STAGE 2: structure_abstraction ########")
            structure_abstraction(agent, frames, objective)
            agent.reset()

            emit("\n######## STAGE 3: solution_composition ########")
            solution_composition(agent, frames, objective)
            agent.reset()
            emit("\n>>> STAGE 3 DONE (clicks performed if the script ran).")
        except Exception as e:
            import traceback
            emit(f"\n!!! STAGE ERROR: {type(e).__name__}: {e}")
            emit(traceback.format_exc())

        b.close()

    log.close()
    print(f"\n[log] full transcript written to {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
