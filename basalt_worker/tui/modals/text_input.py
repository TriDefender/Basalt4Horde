"""TextInput — the one-line text dialog (``ModalScreen[str | None]``).

Dismisses the typed string (possibly empty) when submitted, and ``None`` when
cancelled — by mouse (either button) or by keyboard (``escape`` cancels,
``enter`` in the field submits, ``tab`` moves between the controls).
"""

from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.markup import escape
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Static

from basalt_worker.i18n import tr
from basalt_worker.tui.widgets.hot_zone import localized_bindings

__all__ = ["TextInput"]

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
#label {
    margin-bottom: 1;
}
#value {
    margin-bottom: 1;
}
"""


class TextInput(ModalScreen[str | None]):
    """One line of text: dismisses the string (possibly empty), or ``None`` when cancelled.

    Args:
        title: The dialog's title (plain text; rendered escaped).
        label: The field's label shown above the input (plain text; rendered escaped).
        value: The field's initial value, returned untouched when the user submits it as is.
        placeholder: The input's placeholder text (never returned).
        secret: Mask the typed text (for keys).
    """

    AUTO_FOCUS = "#value"
    BINDINGS = [("escape", "cancel", "Cancel")]
    #: English binding descriptions → translation keys, resolved when the dialog is built.
    BINDING_TEXT_KEYS = {"Cancel": "shell.key.cancel"}
    CSS = _DIALOG_CSS

    def __init__(
        self,
        title: str,
        label: str,
        *,
        value: str = "",
        placeholder: str = "",
        secret: bool = False,
    ) -> None:
        super().__init__()
        self._bindings = localized_bindings(self._bindings, self.BINDING_TEXT_KEYS)
        self.title_text = title
        self.label_text = label
        self.initial_value = value
        self.placeholder_text = placeholder
        self.secret = secret

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(escape(self.title_text), id="title", classes="section-title")
            yield Static(escape(self.label_text), id="label")
            yield Input(self.initial_value, placeholder=self.placeholder_text, password=self.secret, id="value")
            with Horizontal(classes="row"):
                yield Button(escape(tr("shell.key.cancel")), id="cancel")
                yield Button(escape(tr("shell.modal.ok")), id="ok")

    def _submit(self) -> None:
        """Dismiss with the current field value (possibly empty)."""
        self.dismiss(self.query_one("#value", Input).value)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """OK returns the value; Cancel returns None."""
        self.dismiss(self.query_one("#value", Input).value if event.button.id == "ok" else None)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """``enter`` in the field submits its value."""
        self._submit()

    def action_cancel(self) -> None:
        """Cancel (the ``escape`` binding): dismiss ``None``."""
        self.dismiss(None)
