"""Confirm — the yes/no dialog (``ModalScreen[bool]``).

Dismisses ``True`` when the user confirms and ``False`` when they cancel, by
mouse (either button) or by keyboard (``escape`` cancels, ``enter`` — or the
confirm button — confirms when allowed). With ``require_text`` the confirm
button stays disabled until the typed text matches exactly, so a destructive
action cannot be triggered by a stray ``enter`` (G12).
"""

from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.markup import escape
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Static

from basalt_worker.i18n import tr
from basalt_worker.tui.widgets.hot_zone import localized_bindings

__all__ = ["Confirm"]

_DIALOG_CSS = """
#dialog {
    border: round $border;
    background: $surface;
    padding: 1 2;
    width: auto;
    min-width: 20;
    max-width: 60;
    margin: 1;
}
#body {
    margin-bottom: 1;
}
#required {
    margin-bottom: 1;
}
#hint {
    margin-bottom: 1;
}
"""


class Confirm(ModalScreen[bool]):
    """A question with two answers: dismisses ``True`` (confirmed) or ``False`` (cancelled).

    Args:
        title: The dialog's title (plain text; rendered escaped).
        body: The question's body (plain text; rendered escaped).
        confirm_label: The confirm button's label (plain text; rendered
            escaped); ``None`` shows the localized default ("Confirm").
        danger: Give the confirm button the ``error`` variant.
        require_text: When set, the confirm button stays disabled until the
            typed text equals this string exactly; the hint line names it.
    """

    AUTO_FOCUS = None  # focused explicitly in on_mount, where require_text is known
    BINDINGS = [("escape", "cancel", "Cancel")]
    #: English binding descriptions → translation keys, resolved when the dialog is built.
    BINDING_TEXT_KEYS = {"Cancel": "shell.key.cancel"}
    CSS = _DIALOG_CSS

    def __init__(
        self,
        title: str,
        body: str,
        *,
        confirm_label: str | None = None,
        danger: bool = False,
        require_text: str | None = None,
    ) -> None:
        super().__init__()
        self._bindings = localized_bindings(self._bindings, self.BINDING_TEXT_KEYS)
        self.title_text = title
        self.body_text = body
        self.confirm_label_text = confirm_label if confirm_label is not None else tr("shell.modal.confirm")
        self.danger = danger
        self.require_text = require_text

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(escape(self.title_text), id="title", classes="section-title")
            yield Static(escape(self.body_text), id="body")
            if self.require_text is not None:
                yield Input(id="required")
                yield Static(tr("shell.modal.require_text", text=self.require_text), id="hint", classes="muted")
            else:
                yield Static(tr("shell.modal.enter_hint"), id="hint", classes="muted")
            with Horizontal(classes="row"):
                yield Button(escape(tr("shell.key.cancel")), id="cancel")
                yield Button(
                    escape(self.confirm_label_text),
                    id="confirm",
                    variant="error" if self.danger else "default",
                    disabled=self.require_text is not None,
                )

    def on_mount(self) -> None:
        """Focus the typed confirmation when one is required, else the confirm button."""
        self.query_one("#required" if self.require_text is not None else "#confirm").focus()

    def _matches_requirement(self, value: str) -> bool:
        """True when ``value`` satisfies the ``require_text`` gate (no gate: always True)."""
        return self.require_text is None or value == self.require_text

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Answer with the pressed button: confirm is True, cancel is False."""
        self.dismiss(event.button.id == "confirm")

    def on_input_changed(self, event: Input.Changed) -> None:
        """Open the confirm button exactly while the typed text matches the requirement."""
        if event.input.id == "required":
            self.query_one("#confirm", Button).disabled = not self._matches_requirement(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Confirm on ``enter`` inside the typed confirmation, only when allowed."""
        if event.input.id == "required" and self._matches_requirement(event.value):
            self.dismiss(True)

    def action_cancel(self) -> None:
        """Cancel (the ``escape`` binding): dismiss ``False``."""
        self.dismiss(False)
