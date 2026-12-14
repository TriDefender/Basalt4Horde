"""HotZone — the clickable, focusable base of the interface's visual dialect.

Every interactive element of the BasaltWorker interface is a :class:`HotZone`
or a subclass. Activation (a mouse click, or the ``enter`` / ``space`` key
bindings) posts :class:`HotZone.Selected` and, when a message factory was
given at construction, the fresh :class:`~basalt_worker.tui.messages.BridgeMessage`
it builds. Disabled zones post nothing.

Look (owned by ``theme.tcss``): a visible border at rest, a highlighted border
with a tinted background on hover, and a heavy accent border while focused.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import TYPE_CHECKING

from textual.binding import BindingsMap
from textual.message import Message
from textual.widgets import Static

from basalt_worker.i18n import tr
from basalt_worker.tui.messages import BridgeMessage

if TYPE_CHECKING:
    from textual.visual import VisualType

__all__ = ["HotZone", "localized_bindings"]


def localized_bindings(bindings: BindingsMap, text_keys: Mapping[str, str]) -> BindingsMap:
    """A copy of ``bindings`` whose display descriptions are translated.

    Keys and actions pass through untouched; only a description present in
    ``text_keys`` (English description → translation key) is replaced by its
    :func:`basalt_worker.i18n.tr` text. Textual resolves ``BINDINGS`` at class
    definition, so widgets rebuild their per-instance map in ``__init__`` —
    importing a module never locks in a language.
    """
    localized = BindingsMap()
    for key, key_bindings in bindings.key_to_bindings.items():
        localized.key_to_bindings[key] = [
            replace(binding, description=tr(text_keys[binding.description]))
            if binding.description in text_keys
            else binding
            for binding in key_bindings
        ]
    return localized


class HotZone(Static, can_focus=True):
    """A clickable, focusable region: the interface's mouse-and-keyboard hot zone."""

    #: English binding descriptions → translation keys, resolved when the zone is built.
    BINDING_TEXT_KEYS = {"Select": "shell.key.select"}

    BINDINGS = [
        ("enter", "select", "Select"),
        ("space", "select", "Select"),
    ]

    class Selected(Message):
        """Posted when the zone is activated, by a click or by its key binding."""

        def __init__(self, hot_zone: HotZone) -> None:
            super().__init__()
            self.hot_zone = hot_zone

        @property
        def control(self) -> HotZone:
            """The zone that was activated (alias of :attr:`hot_zone`)."""
            return self.hot_zone

    def __init__(
        self,
        renderable: VisualType | None = None,
        *,
        id: str | None = None,  # noqa: A002 - Textual's widget signature
        classes: str | None = None,
        disabled: bool = False,
        message: Callable[[], BridgeMessage] | None = None,
    ) -> None:
        """Create a hot zone.

        Args:
            renderable: Static content to render, or ``None`` for an empty zone.
            id: Optional DOM id.
            classes: Optional space-separated CSS class names.
            disabled: A disabled zone cannot be activated and posts nothing.
            message: Optional factory building the
                :class:`~basalt_worker.tui.messages.BridgeMessage` posted on
                activation; called anew on every activation, so each post is a
                fresh instance.
        """
        super().__init__(
            "" if renderable is None else renderable,
            id=id,
            classes=classes,
            disabled=disabled,
        )
        self._message_factory = message
        self._bindings = localized_bindings(self._bindings, self.BINDING_TEXT_KEYS)
        self.set_class(disabled, "-disabled")  # sync for zones constructed disabled

    def watch_disabled(self, disabled: bool) -> None:
        """Mirror the disabled state onto the ``-disabled`` class for the sheet."""
        super().watch_disabled(disabled)
        self.set_class(disabled, "-disabled")

    def _activate(self) -> None:
        """Post :class:`Selected` and the optional bridge message.

        A disabled zone posts nothing.
        """
        if self.disabled:
            return
        self.post_message(self.Selected(self))
        if self._message_factory is not None:
            self.post_message(self._message_factory())

    def action_select(self) -> None:
        """Activate the zone (the ``enter`` and ``space`` bindings)."""
        self._activate()

    def on_click(self) -> None:
        """Activate the zone on a mouse click."""
        self._activate()
