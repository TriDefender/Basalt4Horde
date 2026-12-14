"""Read the local user's message language without changing the process locale."""

import os
import re
import sys
from collections.abc import Mapping

LANGUAGES = ("en", "zh", "fr", "ru")


def _primary(tag: str) -> str:
    name = tag.strip().split("@", 1)[0].split(".", 1)[0].lower().replace("_", "-")
    if not re.fullmatch(r"[a-z]{1,8}(?:-[a-z0-9]{1,8})*", name):
        return ""
    return name.partition("-")[0]


def _posix_language(env: Mapping[str, str]) -> str:
    locale = next((env[key] for key in ("LC_ALL", "LC_MESSAGES", "LANG") if env.get(key, "").strip()), "")
    primary = _primary(locale)
    if primary in {"c", "posix"}:
        return "en"
    for tag in env.get("LANGUAGE", "").split(":"):
        candidate = _primary(tag)
        if candidate in LANGUAGES:
            return candidate
    return primary if primary in LANGUAGES else "en"


def _windows_ui_id() -> int:
    import ctypes

    get_language = ctypes.WinDLL("kernel32").GetUserDefaultUILanguage
    get_language.argtypes = []
    get_language.restype = ctypes.c_ushort
    return get_language()


def detect_language() -> str:
    """Use the display language, never the ANSI code page or regional formats."""
    if sys.platform != "win32":
        return _posix_language(os.environ)
    try:
        # The low ten bits of LANGID identify the language across sublanguages.
        primary = _windows_ui_id() & 0x3FF
    except (AttributeError, OSError):
        return "en"
    return {0x04: "zh", 0x0C: "fr", 0x19: "ru"}.get(primary, "en")
