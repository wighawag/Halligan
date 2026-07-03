#!/usr/bin/env python
"""
serve_local.py -- HTTP RPC server (like serve.py) but wired to a LOCAL
OpenAI-compatible VLM (e.g. llama.cpp serving Qwen) instead of OpenAI.

It is the server counterpart of manual_test/run_local_vlm.py, and it adds NO new
server logic: it imports the local-VLM shim FIRST (so OPENAI_BASE_URL is set
before any halligan import, and before vision_tools builds its import-time
agent), then reuses serve.py's Handler / _run_solve / main() unchanged.

Why a separate file (not a flag on serve.py): the endpoint redirect MUST happen
at import time, before serve.py imports iamhuman_solve -> halligan. A runtime
flag on serve.py would be too late. Keeping this as a thin wrapper avoids
duplicating the HTTP machinery.

Run:
    pixi run python serve_local.py --host 127.0.0.1 --port 8755

Config (env; llama.cpp defaults live in iamhuman_local_vlm.py):
    HALLIGAN_VLM_BASE_URL   default http://192.168.1.150:8080/v1
    HALLIGAN_VLM_MODEL      default Qwen3.6-35B-A3B-Uncensored-Aggressive
    HALLIGAN_VLM_API_KEY    default sk-noauth
    HALLIGAN_VLM_DISABLE_THINKING / HALLIGAN_VLM_MAX_TOKENS   (reasoning models)

Same JSON contract as serve.py / solve_one.py:
    GET  /health -> {"status":"ok"}
    POST /solve  -> {"solved": true|false|null, "detail": "..."} (200)
                    bad input -> 400 {"error"}; CDP/engine/setup -> 502 {"error"}

NOTE: with a local model you will typically also want "confirmNudge": true in the
request so the agent submits (see IAMHUMAN.md).
"""

from __future__ import annotations

import sys

# 1. Import the shim FIRST -- sets OPENAI_BASE_URL / OPENAI_API_KEY at import
#    time, BEFORE serve.py imports iamhuman_solve -> halligan below.
import iamhuman_local_vlm  # noqa: E402  (import-for-side-effects, must be first)

# 2. Import serve (this imports iamhuman_solve -> halligan; the SDK clients pick
#    up OPENAI_BASE_URL, so even the import-time vision_tools agent points local).
import serve  # noqa: E402

# 3. Override the MODEL + request shaping (disable thinking, raise max_tokens) on
#    the already-built agents.
iamhuman_local_vlm.apply()


if __name__ == "__main__":
    # 4. Reuse serve.py's argv-driven server loop (Handler, /solve, /health).
    #    Different default port so it can run alongside the OpenAI server.
    if "--port" not in sys.argv:
        sys.argv += ["--port", "8755"]
    sys.exit(serve.main())
