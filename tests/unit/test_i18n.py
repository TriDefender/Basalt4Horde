"""User language selection and the integrity of the four built-in translations."""

import pytest

from basalt_worker import i18n
from basalt_worker.i18n import detection, runtime


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, "en"),
        ({"LANG": "zh_Hant_TW.UTF-8"}, "zh"),
        ({"LC_CTYPE": "ru_RU", "LANG": "fr_CA.utf8@euro"}, "fr"),
        ({"LC_ALL": "", "LC_MESSAGES": "ru-RU", "LANG": "en_US"}, "ru"),
        ({"LC_ALL": "de_DE", "LC_MESSAGES": "fr"}, "en"),
        ({"LANG": "en_US.UTF-8", "LANGUAGE": "de:fr:en"}, "fr"),
        ({"LANGUAGE": "es:zh-CN"}, "zh"),
        ({"LANG": "ru", "LANGUAGE": "invalid"}, "ru"),
        ({"LANG": "fr!?"}, "en"),
        *[({"LC_ALL": locale, "LANGUAGE": "zh"}, "en") for locale in ("POSIX", "C", "C.utf8", "C.UTF-8")],
    ],
)
def test_message_locale_precedence(env: dict[str, str], expected: str) -> None:
    assert detection._posix_language(env) == expected


@pytest.mark.parametrize(
    ("lang_id", "expected"), [(0x0804, "zh"), (0x0404, "zh"), (0x0C0C, "fr"), (0x419, "ru"), (0x407, "en"), (0, "en")]
)
def test_display_language_over_regional_settings(monkeypatch: pytest.MonkeyPatch, lang_id: int, expected: str) -> None:
    monkeypatch.setattr(detection.sys, "platform", "win32")
    monkeypatch.setattr(detection, "_windows_ui_id", lambda: lang_id)
    monkeypatch.setenv("LANG", "fr_FR")
    assert detection.detect_language() == expected


def test_missing_display_language_does_not_guess_region(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable() -> int:
        raise OSError("unavailable")

    monkeypatch.setattr(detection.sys, "platform", "win32")
    monkeypatch.setattr(detection, "_windows_ui_id", unavailable)
    assert detection.detect_language() == "en"


def test_translations_are_complete_and_keep_format_arguments() -> None:
    assert len(runtime.MESSAGES) == sum(len(module.MESSAGES) for module in runtime.CATALOGS)
    for key, row in runtime.MESSAGES.items():
        assert len(row) == 4, key
        for template in row:
            assert template.strip(), key
            assert runtime._fields(template) == runtime._fields(row[0]), key


def test_missing_or_damaged_translation_falls_back_only_for_that_message(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(runtime.MESSAGES, "test.invalid", ("Path: {path}", "", "{wrong}", "{path"))
    for code in ("zh", "fr", "ru"):
        with i18n.use_language(code):
            assert i18n.tr("test.invalid", path="{data}") == "Path: {data}"
            assert i18n.tr("nav.settings") != "Settings"
    assert i18n.tr("nav.settings") == "Settings"
