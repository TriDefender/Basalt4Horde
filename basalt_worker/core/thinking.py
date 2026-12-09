"""Helpers for reasoning models that wrap their private reasoning in `<think>...</think>`.

The bridge needs to know whether streamed text is currently inside a think block (so it can be
routed as reasoning instead of content) and to remove a leading think block (reasoning-only
retries, thinking budgets). Behaviour ported from the legacy bridge's `thinking_is_open` and
`strip_think`.
"""

THINK_OPEN = "<think>"
THINK_CLOSE = "</think>"


def thinking_is_open(text: str) -> bool:
    """True while `text` sits inside a think block: an opening tag after the last closing one."""
    return text.rfind(THINK_OPEN) > text.rfind(THINK_CLOSE)


def strip_think(text: str) -> str:
    """The text without a think block it opens with; "" when the block never closes; unchanged
    when it does not start with one."""
    if not text.lstrip().startswith(THINK_OPEN):
        return text
    end = text.find(THINK_CLOSE)
    return text[end + len(THINK_CLOSE) :].lstrip() if end >= 0 else ""
