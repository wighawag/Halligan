"""
iamhuman_local_vlm: opt-in shim to run Halligan against a local OpenAI-compatible
VLM server (e.g. llama.cpp serving a Qwen vision model) instead of OpenAI.

WHY THIS IS A SHIM (and the proper fix):
    Upstream GPTAgent hardcodes model="gpt-4o-2024-11-20" and constructs an
    OpenAI client with no base_url. Worse, halligan.utils.vision_tools builds a
    module-level GPTAgent AT IMPORT TIME, so by the time any of our code runs
    that agent already exists with the default model. The OpenAI SDK does honor
    the OPENAI_BASE_URL env var, so redirecting the endpoint is free; only the
    MODEL NAME must be overridden on the already-built agent(s).

    The PROPER fix is to teach Halligan to take a custom base_url + model
    (constructor args / env) in GPTAgent itself. That is recorded as a TODO in
    work/ (see capture-signal). Until then, this shim does the minimum, without
    editing halligan/halligan/**:

      1. set OPENAI_BASE_URL + OPENAI_API_KEY in the environment (must happen
         BEFORE importing any halligan.* module, so the SDK clients and the
         import-time vision_tools agent point at the local server);
      2. after import, override the model on the upstream vision_tools agent and
         patch GPTAgent so any later instantiation uses the local model too.

USAGE (two supported styles):

    A. Import this FIRST, before iamhuman_solve, then call apply():
           import iamhuman_local_vlm           # sets env at import time
           iamhuman_local_vlm.apply()          # call AFTER halligan import
           import iamhuman_solve

       In practice apply() is safe to call any time after halligan import; it
       fixes the already-built vision_tools.agent in place.

    B. Let the harness driver call configure_and_apply() at the right moment.

CONFIG (env vars, with sane llama.cpp defaults):
    HALLIGAN_VLM_BASE_URL  default http://192.168.1.150:8080/v1
    HALLIGAN_VLM_MODEL     default Qwen3.6-35B-A3B-Uncensored-Aggressive
    HALLIGAN_VLM_API_KEY   default sk-noauth   (llama.cpp ignores it, SDK needs
                                                a non-empty string)
"""

from __future__ import annotations

import os
import sys


DEFAULT_BASE_URL = "http://192.168.1.150:8080/v1"
DEFAULT_MODEL = "Qwen3.6-35B-A3B-Uncensored-Aggressive"
DEFAULT_API_KEY = "sk-noauth"

# Reasoning-model handling. Qwen3.6 is a REASONING model: it emits a long
# `reasoning_content` (thinking) BEFORE the answer in `content`. Halligan only
# reads `content` AND hardcodes max_tokens=1024, so on its complex multi-frame
# stage prompts the model spends the whole 1024-token budget thinking and gets
# cut off (finish_reason=length) before writing ANY content -> empty script ->
# stage2 KeyError('process'). Two fixes, both verified working:
#   - disable thinking so the whole budget goes to the answer (cheapest), and/or
#   - raise max_tokens so it can finish thinking AND answer.
# We apply BOTH by default; tune via env.
DEFAULT_DISABLE_THINKING = True   # HALLIGAN_VLM_DISABLE_THINKING=0 to keep thinking
DEFAULT_MAX_TOKENS = 8192         # HALLIGAN_VLM_MAX_TOKENS to override
# Upstream GPTAgent hardcodes a 30s client timeout, too tight for a local model's
# COLD START (llama.cpp loads a 35B on first call, often >30s) and for big
# multi-image stage requests. Raise it for the local path.
DEFAULT_TIMEOUT_S = 180           # HALLIGAN_VLM_TIMEOUT_S to override
# QWEN-SPECIFIC prompt help. Weak local models (esp. Qwen3.6) generate
# API-INCORRECT Halligan code that GPT-4o does not: e.g. Frame.set_element_as
# (that is an Element method; Frames use set_frame_as; split() returns Frames),
# relate(frame_id=, frame_id=) (the params are frame_id1/frame_id2), and
# re-clicking a toggle. These reminders are injected ONLY on the local-VLM path
# (this shim), so OpenAI is NEVER touched. Set HALLIGAN_VLM_API_HINTS=0 to skip.
DEFAULT_API_HINTS = True


def _base_url() -> str:
    return os.getenv("HALLIGAN_VLM_BASE_URL", DEFAULT_BASE_URL)


def _model() -> str:
    return os.getenv("HALLIGAN_VLM_MODEL", DEFAULT_MODEL)


def _api_key() -> str:
    return os.getenv("HALLIGAN_VLM_API_KEY", DEFAULT_API_KEY)


def _disable_thinking() -> bool:
    v = os.getenv("HALLIGAN_VLM_DISABLE_THINKING")
    if v is None:
        return DEFAULT_DISABLE_THINKING
    return v not in ("0", "false", "False", "no", "")


def _max_tokens() -> int:
    try:
        return int(os.getenv("HALLIGAN_VLM_MAX_TOKENS", str(DEFAULT_MAX_TOKENS)))
    except ValueError:
        return DEFAULT_MAX_TOKENS


def _timeout_s() -> float:
    try:
        return float(os.getenv("HALLIGAN_VLM_TIMEOUT_S", str(DEFAULT_TIMEOUT_S)))
    except ValueError:
        return DEFAULT_TIMEOUT_S


def _api_hints() -> bool:
    v = os.getenv("HALLIGAN_VLM_API_HINTS")
    if v is None:
        return DEFAULT_API_HINTS
    return v not in ("0", "false", "False", "no", "")


# --- Step 1: redirect the SDK endpoint AT IMPORT TIME -----------------------
# This must run before halligan.* (and its import-time GPTAgent) is imported, so
# importing this module early is what makes the endpoint take effect. The OpenAI
# SDK reads OPENAI_BASE_URL / OPENAI_API_KEY from the environment.
os.environ["OPENAI_BASE_URL"] = _base_url()
os.environ.setdefault("OPENAI_API_KEY", _api_key())
# Some setups also look at OPENAI_API_BASE (older convention); set both.
os.environ.setdefault("OPENAI_API_BASE", _base_url())

print(
    f"[local_vlm] endpoint -> {_base_url()} ; model -> {_model()}",
    file=sys.stderr,
)


def apply() -> dict:
    """
    Override the MODEL on the already-constructed upstream agents and on the
    GPTAgent class default. Safe to call multiple times. Returns a small report.

    Call this AFTER halligan modules are imported (so vision_tools.agent exists).
    """
    report = {"base_url": _base_url(), "model": _model(), "patched": []}

    model = _model()

    # 1. Patch the GPTAgent class so any FUTURE instantiation uses the local
    #    model (and base_url via env). We rebind __init__ defaults by wrapping.
    try:
        from halligan.agents import agent as agent_mod

        GPTAgent = agent_mod.GPTAgent
        if not getattr(GPTAgent, "_local_vlm_patched", False):
            orig_init = GPTAgent.__init__
            local_model = model

            def patched_init(self, api_key=None, model=None, _orig=orig_init,
                             _local=local_model):
                # Force the local model. Callers in this codebase always rely on
                # the default, so we ignore the incoming model and use the local
                # one; the SDK endpoint is redirected via OPENAI_BASE_URL.
                _orig(self, api_key=api_key, model=_local)

            GPTAgent.__init__ = patched_init
            GPTAgent._local_vlm_patched = True
            report["patched"].append("GPTAgent.__init__ default model")
    except Exception as e:  # pragma: no cover
        report["patched"].append(f"GPTAgent patch FAILED: {e}")

    # 2. Fix the ALREADY-BUILT module-level agent in vision_tools (used by
    #    ask/compare/rank/mark in stage3). Just set its .model in place.
    try:
        from halligan.utils import vision_tools

        if getattr(vision_tools, "agent", None) is not None:
            vision_tools.agent.model = model
            report["patched"].append("vision_tools.agent.model")
    except Exception as e:  # pragma: no cover
        report["patched"].append(f"vision_tools.agent patch FAILED: {e}")

    # 3. Reasoning-model request shaping: inject extra_body (disable thinking)
    #    and raise max_tokens, since GPTAgent.__call__ hardcodes max_tokens=1024
    #    and passes no extra_body. We wrap the bound create() on each agent's
    #    client so the change is local to these agents.
    try:
        n = _patch_request_shaping()
        report["disable_thinking"] = _disable_thinking()
        report["max_tokens"] = _max_tokens()
        report["timeout_s"] = _timeout_s()
        report["patched"].append(f"request shaping on {n} client(s)")
    except Exception as e:  # pragma: no cover
        report["patched"].append(f"request shaping FAILED: {e}")

    # 4. QWEN-SPECIFIC prompt API hints (local path only; OpenAI untouched).
    if _api_hints():
        try:
            stages = _apply_api_hints()
            report["api_hints"] = stages
            report["patched"].append(f"api hints on stage(s) {stages}")
        except Exception as e:  # pragma: no cover
            report["patched"].append(f"api hints FAILED: {e}")

    print(f"[local_vlm] apply(): {report}", file=sys.stderr)
    return report


# QWEN-SPECIFIC stage prompt augmentations. Marked + revertible: stored originals
# in _orig_templates; remove_api_hints() restores them. Only invoked from this
# shim's apply(), so the OpenAI path never sees them.
_orig_templates = {}

_STAGE1_API_HINT = """

## API correctness (CRITICAL - follow EXACTLY, these are the common crashes)
- Call each function ONCE per line: describe(...), relate(...), objective(...).
- relate's parameters are named frame_id1 and frame_id2 (with the digits 1 and 2), NOT frame_id. ALWAYS use POSITIONAL args: write relate(1, 2, "..."). NEVER write relate(frame_id=1, frame_id=2, ...) -- repeating the keyword frame_id is a SyntaxError ('keyword argument repeated') that crashes stage 1.
- describe takes (frame_id, description) positionally: write describe(0, "..."). objective takes one string: objective("...").
- Emit ONE ```python ... ``` block containing only these calls; define no new names.
"""

_STAGE2_API_HINT = """

## API correctness (CRITICAL - follow EXACTLY, these are the common crashes)
- Your ENTIRE answer MUST be ONE ```python``` block that DEFINES a function with this EXACT name and signature: `def structure_abstraction(frames):`. If you do not define `structure_abstraction`, stage 2 crashes with KeyError('process'). Put all the marking calls INSIDE that function body.
- This is a DIFFERENT stage from the description step. The functions describe(...), relate(...), objective(...) DO NOT EXIST here -- calling them crashes with NameError. Do NOT re-describe the frames. Only mark interactables inside structure_abstraction(frames).
- To mark a tile/option choice, call frames[i].set_frame_as('SELECTABLE') on the frame DIRECTLY. This is almost always what you want. Do NOT use split() or grid() for a normal image-grid challenge.
- A Frame has set_frame_as(...) ONLY. A Frame has NO .set_element_as and NO .select. Calling frame.set_element_as(...) crashes with "'Frame' object has no attribute 'set_element_as'".
- Frame.grid(tiles) returns a 2D LIST (list of rows). Iterating it gives LISTS, not elements -- list.set_element_as does not exist. AVOID grid() unless you flatten it. Prefer set_frame_as on each frame.
- In describe(...) and relate(...), call each function ONCE per line. relate's params are frame_id1 and frame_id2 -- NEVER write relate(frame_id=.., frame_id=..) (duplicate keyword = SyntaxError). Use POSITIONAL args only: describe(0, "..."), relate(0, 1, "...").
"""

_STAGE3_API_HINT = """

## API correctness (CRITICAL - follow EXACTLY, these are the common crashes)
- select and click are standalone FUNCTIONS, not methods. Write select(frames[i]) and click(target). NEVER write frames[i].select() or frames[i].click() -- a Frame has no .select/.click and it crashes.
- A SELECTABLE choice is a TOGGLE: select(frames[i]) it AT MOST ONCE; selecting the same one twice DESELECTS it.
- Submit LAST: end solve() with exactly one click(...) on the NEXT/submit interactable, as the VERY LAST statement, after all select(...) calls. Get it via frames[0].get_interactable(0).
- Use only the actual frames[...] given and variables you define; do not copy the example or reference undefined names.
"""


def _apply_api_hints():
    """Append API-correctness reminders to the stage1/stage2/stage3 templates
    (weak local models). Stage 1 was added after Ornith-1.0-35B crashed EVERY
    page on relate(frame_id=, frame_id=) (duplicate-kwarg SyntaxError) before any
    stage2/3 hint could apply."""
    from halligan import prompts as P
    from halligan.utils.constants import Stage

    done = []
    for stage, hint in ((Stage.OBJECTIVE_IDENTIFICATION, _STAGE1_API_HINT),
                        (Stage.STRUCTURE_ABSTRACTION, _STAGE2_API_HINT),
                        (Stage.SOLUTION_COMPOSITION, _STAGE3_API_HINT)):
        if stage in _orig_templates:
            continue  # already applied
        from string import Template
        orig = P._TEMPLATES[stage]
        _orig_templates[stage] = orig
        P._TEMPLATES[stage] = Template(orig.template + hint)
        done.append(stage.name)
    return done


def remove_api_hints():
    """Restore the original stage templates (revert the Qwen-specific hints)."""
    from halligan import prompts as P
    for stage, orig in list(_orig_templates.items()):
        P._TEMPLATES[stage] = orig
    _orig_templates.clear()


def _patch_request_shaping() -> int:
    """
    Wrap chat.completions.create on the agents' OpenAI clients to (a) raise
    max_tokens and (b) optionally disable thinking via chat_template_kwargs.
    Returns the number of clients patched.

    We patch the specific client INSTANCES used by Halligan (the vision_tools
    agent's client, and -- via a class wrap -- any GPTAgent's client) rather
    than the global SDK, to stay narrowly scoped.
    """
    disable_thinking = _disable_thinking()
    max_tokens = _max_tokens()
    timeout_s = _timeout_s()

    def wrap_client(client) -> bool:
        comp = client.chat.completions
        if getattr(comp, "_local_vlm_shaped", False):
            return False
        orig_create = comp.create

        def create(*args, **kwargs):
            # Raise the token budget (only if caller asked for less).
            if kwargs.get("max_tokens") is None or kwargs.get("max_tokens", 0) < max_tokens:
                kwargs["max_tokens"] = max_tokens
            # Raise the per-request timeout (upstream hardcodes 30s on the
            # client; cold model load / big requests exceed it).
            if kwargs.get("timeout") is None:
                kwargs["timeout"] = timeout_s
            if disable_thinking:
                eb = dict(kwargs.get("extra_body") or {})
                ctk = dict(eb.get("chat_template_kwargs") or {})
                ctk.setdefault("enable_thinking", False)
                eb["chat_template_kwargs"] = ctk
                kwargs["extra_body"] = eb
            return orig_create(*args, **kwargs)

        comp.create = create
        comp._local_vlm_shaped = True
        return True

    count = 0

    # vision_tools agent's client
    try:
        from halligan.utils import vision_tools
        if getattr(vision_tools, "agent", None) is not None:
            if wrap_client(vision_tools.agent.client):
                count += 1
    except Exception:
        pass

    # Patch GPTAgent so every instance's client gets shaped on construction.
    try:
        from halligan.agents import agent as agent_mod
        GPTAgent = agent_mod.GPTAgent
        if not getattr(GPTAgent, "_local_vlm_shaped_init", False):
            prev_init = GPTAgent.__init__

            def shaped_init(self, *a, _prev=prev_init, **kw):
                _prev(self, *a, **kw)
                try:
                    wrap_client(self.client)
                except Exception:
                    pass

            GPTAgent.__init__ = shaped_init
            GPTAgent._local_vlm_shaped_init = True
    except Exception:
        pass

    return count


def configure_and_apply() -> dict:
    """Convenience: env is already set at import; just run the post-import patch."""
    return apply()
