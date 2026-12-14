"""CLI i18n: the four-language argparse output, fallbacks, and Windows pipe safety.

The i18n contract under test: ``from basalt_worker.i18n import tr, use_language``
with ``tr('command.key', name=value)`` and ``use_language('zh')`` as a context
manager. English is the baseline; every command row carries (en, zh, fr, ru) and
keeps the English named placeholders in every column.
"""

from __future__ import annotations

import io
import sys
from pathlib import Path

import pytest

from basalt_worker.cli import VERSION_LINE, main, parse_args, serve
from basalt_worker.config.paths import CONFIG_DIR_ENV
from basalt_worker.i18n import language, use_language
from basalt_worker.tui.messages import PANE_NAMES

HELP = {
    "en": ("usage:", "options:", "bridge", "invalid choice"),
    "zh": ("用法：", "选项:", "终端界面", "无效选项"),
    "fr": ("utilisation :", "options:", "pont", "choix invalide"),
    "ru": ("использование:", "параметры:", "мост", "недопустимое значение"),
}


def test_use_language_scopes_nests_and_restores() -> None:
    with use_language("fr"):
        with pytest.raises(RuntimeError), use_language("zh"):
            assert language() == "zh"
            raise RuntimeError
        assert language() == "fr"
    assert language() == "en"


@pytest.mark.parametrize("code", ["de", "C", ""])
def test_unsupported_language_scopes_english(code: str) -> None:
    """An unsupported or empty code means English, never a broken lookup."""
    with use_language(code):
        assert language() == "en"


@pytest.mark.parametrize("code", HELP)
def test_parse_args_help_is_translated_and_keeps_the_flags(code: str, capsys: pytest.CaptureFixture[str]) -> None:
    """--help carries the translated description and the untouched flag names."""
    with pytest.raises(SystemExit), use_language(code):
        parse_args(["--help"])
    out = capsys.readouterr().out
    usage, options, description, _ = HELP[code]
    assert out.startswith(usage)
    assert options in out
    assert description in out
    for flag in ("--version", "--config-dir", "--screenshot", "--pane", "BASALT_WORKER_CONFIG_DIR"):
        assert flag in out


@pytest.mark.parametrize("code", HELP)
def test_version_line_stays_frozen_in_every_language(code: str, capsys: pytest.CaptureFixture[str]) -> None:
    """--version prints exactly the frozen identity line whatever the language."""
    with use_language(code):
        assert main(["--version"]) == 0
    assert capsys.readouterr().out == f"{VERSION_LINE}\n"


@pytest.mark.parametrize("code", HELP)
def test_unknown_pane_refusal_keeps_the_machine_facing_shape(
    code: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A bad --pane exits 2; the diagnostic changes but the pane names stay untouched."""
    with use_language(code):
        assert main(["--screenshot", str(tmp_path), "--pane", "nope"]) == 2
    err = capsys.readouterr().err
    assert HELP[code][3] in err and "'nope'" in err
    for name in PANE_NAMES:
        assert name in err


async def test_serve_reports_a_settings_error_in_the_scoped_language(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """serve()'s stderr note is translated and the exit code stays 2."""
    monkeypatch.setenv(CONFIG_DIR_ENV, str(tmp_path))
    (tmp_path / "settings.toml").write_text("not [valid toml", encoding="utf-8")
    with use_language("zh"):
        assert await serve() == 2
    err = capsys.readouterr().err
    assert "无法加载设置" in err
    assert "settings.toml" in err


def test_main_help_survives_a_windows_ansi_pipe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Redirected output in a code page without the translation must not crash.

    A cp1252 pipe (Western Windows ANSI) cannot encode Russian; main() switches the
    streams to UTF-8 before the first translated byte, so the help lands as UTF-8.
    """
    raw = io.BytesIO()
    wrapper = io.TextIOWrapper(raw, encoding="cp1252", errors="backslashreplace")
    monkeypatch.setattr(sys, "stdout", wrapper)
    with use_language("ru"):
        assert main(["--help"]) == 0
    wrapper.flush()
    assert wrapper.errors == "backslashreplace"
    assert "мост" in raw.getvalue().decode("utf-8")
