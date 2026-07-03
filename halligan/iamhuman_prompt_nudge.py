"""
iamhuman_prompt_nudge: optional, generic, CALLER-CONTROLLED stage-3 prompt nudge
that tells the model to confirm/submit after completing the task.

WHY THIS EXISTS
    Upstream's stage-3 prompt (halligan/prompts/solution_composition.prompt)
    never instructs the model to SUBMIT after acting. So for selection-style
    challenges the agent reliably selects the right cells and then stops, leaving
    the challenge unsubmitted (observed identically with GPT-4o and Qwen). That
    is why such runs return solved=null: actions performed, but never confirmed.

DESIGN (keeps solve() generic; the CALLER owns the policy)
    The caller decides whether to nudge (e.g. a benchmark scorer wants the
    submit; a real-target caller may prefer to confirm itself). When enabled, we
    AUGMENT the stage-3 prompt at runtime with a single GENERIC instruction:
    "if a NEXT/submit interactable exists, click it at the end of solve() to
    confirm." It is conditional on a NEXT existing, so it does NOT break
    challenges that auto-submit on release/drop (slide/drag) or have no submit
    button.

    This is done WITHOUT editing halligan/halligan/**: we replace the
    module-level template in halligan.prompts._TEMPLATES at runtime. The PROPER
    home for this wording is the upstream .prompt file; until then this is the
    additive, opt-in shim. (Recorded as a TODO in IAMHUMAN.md.)

USAGE
    from iamhuman_prompt_nudge import enable_confirm_nudge
    enable_confirm_nudge()        # call after halligan import, before stage3
    ...
    enable_confirm_nudge(False)   # restore the original template
"""

from __future__ import annotations

import sys
from string import Template


# Generic, type-agnostic confirm instruction appended to the stage-3 prompt.
# IMPORTANT: no literal "$" (string.Template would treat it as a placeholder).
_NUDGE_TEXT = """

## Confirming the answer
After you have finished acting on the task inside solve(), you MUST submit when a
submit/confirm control exists:
- If any frame or element is marked as the NEXT interactable (a submit/verify/skip
  control), call click(...) on it as the LAST step of solve() to confirm the
  answer. Use Frame.get_interactable(...) or the NEXT frame/element you were given.
- Only do this when a NEXT interactable is present. If the challenge submits
  automatically (for example a slider released or an item dropped), do NOT add a
  trailing click.
"""


_original_template: Template | None = None
_enabled = False


def enable_confirm_nudge(enabled: bool = True) -> bool:
    """
    Turn the stage-3 confirm nudge on or off by augmenting/restoring the
    upstream stage-3 prompt template at runtime. Returns the new enabled state.
    Safe to call repeatedly and idempotent.
    """
    global _original_template, _enabled

    try:
        from halligan import prompts as Prompts
        from halligan.utils.constants import Stage
    except Exception as e:  # pragma: no cover
        print(f"[nudge] could not import halligan.prompts: {e}", file=sys.stderr)
        return _enabled

    key = Stage.SOLUTION_COMPOSITION

    if enabled:
        if _enabled:
            return True
        # Stash the original once.
        if _original_template is None:
            _original_template = Prompts._TEMPLATES[key]
        base = _original_template.template
        Prompts._TEMPLATES[key] = Template(base + _NUDGE_TEXT)
        _enabled = True
        print("[nudge] stage-3 confirm nudge ENABLED", file=sys.stderr)
        return True
    else:
        if _original_template is not None:
            Prompts._TEMPLATES[key] = _original_template
        _enabled = False
        print("[nudge] stage-3 confirm nudge disabled", file=sys.stderr)
        return False
