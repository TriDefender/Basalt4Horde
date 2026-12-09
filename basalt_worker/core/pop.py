"""The exact registration body for the AI-Horde text pop, assembled only from a model card.

The horde routes strictly by the declared fields, so the pop body never reads engine facts
directly — only card values (plan §3.2). Image-only declarations are never invented, and
``extra_slow_worker`` is never sent: the horde does not parse it on the text pop endpoint.
"""

from __future__ import annotations

from typing import Any

from basalt_worker.constants import BRIDGE_AGENT
from basalt_worker.core.model_card import ModelCard


def build_pop_body(card: ModelCard, *, worker_name: str) -> dict[str, Any]:
    """The body for POST /api/v2/generate/text/pop; ValueError when the card is not ready."""
    if not card.is_ready():
        raise ValueError("card is not ready")
    body: dict[str, Any] = {
        "name": worker_name,
        "models": list(card.get("models") or []),
        "max_length": card.get("max_length"),
        "max_context_length": card.get("max_context_length"),
        "threads": card.get("threads"),
        "nsfw": card.get("nsfw"),
        "require_upfront_kudos": card.get("require_upfront_kudos"),
        "prompt_jobs": card.get("prompt_jobs"),
        "priority_usernames": list(card.get("priority_usernames") or []),
        "softprompts": [],
        "amount": 1,
        "bridge_agent": BRIDGE_AGENT,
    }
    if card.get("chat_jobs"):
        body["chat_jobs"] = True
        body["chat_features"] = list(card.features())
        body["chat_limits"] = dict(card.get("chat_limits") or {})
        body["model_id"] = card.get("model_id")
        transports = card.get("image_transports") or ()
        if transports:
            body["image_transports"] = list(transports)
    return body
