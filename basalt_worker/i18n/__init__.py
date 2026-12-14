"""Presentation-only language services."""

from .detection import detect_language
from .runtime import language, state_label, tr, use_language

__all__ = ["detect_language", "language", "state_label", "tr", "use_language"]
