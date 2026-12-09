"""Interface → App messages (frozen contract).

Every user gesture inside the Textual interface is posted to the ``App`` as one of the
subclasses defined here. Each class names, in its :attr:`BridgeMessage.handler` class
attribute, the ``App`` method that handles it; the shell dispatches on that name instead
of on Textual's auto-generated ``on_<message_name>`` handlers, so the wiring is explicit
and greppable. Fields are plain instance attributes set in ``__init__`` in the order
given, after ``super().__init__()`` (Textual's ``Message`` initialises sender, time and
propagation state in ``__post_init__``; see ``textual/message.py``).

The vocabulary is frozen: ten panes for :class:`PaneOpen`, the refresh sections for
:class:`Refresh`, and the engine actions for :class:`EngineAction` (the
:data:`basalt_worker.engine.ports.ENGINE_ACTIONS` names plus ``"rescan_weights"``).
Constructing a message with a value outside its vocabulary raises :class:`ValueError`
at the call site, never inside the ``App``.
"""

from __future__ import annotations

from typing import Any, ClassVar

from textual.message import Message

from basalt_worker.config.settings import Settings
from basalt_worker.engine.ports import ENGINE_ACTIONS

__all__ = [
    "AlertDismiss",
    "BridgeMessage",
    "CardOverride",
    "EngineAction",
    "EngineConfigSave",
    "EngineConfigSelect",
    "FirstRunDone",
    "JobSelect",
    "PANE_NAMES",
    "PrivacyToggle",
    "REFRESH_SECTIONS",
    "Refresh",
    "SettingsSave",
    "WorkerDelete",
    "WorkerInfoSave",
    "WorkerMaintenance",
    "WorkerStart",
    "WorkerStop",
    "PaneOpen",
]

#: Every pane name the shell registers, in display order; :class:`PaneOpen.pane` is one of these.
PANE_NAMES: tuple[str, ...] = (
    "dashboard",
    "horde",
    "jobs",
    "worker",
    "engine",
    "engine_config",
    "model_card",
    "settings",
    "logs",
    "help",
)

#: Valid :class:`Refresh.section` values: every pane plus the whole interface.
REFRESH_SECTIONS: tuple[str, ...] = PANE_NAMES + ("all",)

_ALLOWED_ACTIONS: tuple[str, ...] = ENGINE_ACTIONS + ("rescan_weights",)


class BridgeMessage(Message):
    """Base of every interface → App message. ``handler`` is the name of the App method that handles it."""

    handler: ClassVar[str] = ""  # must be overridden by every subclass


class PaneOpen(BridgeMessage):
    """Switch the shell to the pane named by ``pane``."""

    handler = "show_pane"

    def __init__(self, pane: str) -> None:
        if pane not in PANE_NAMES:
            raise ValueError(f"unknown pane {pane!r}; expected one of {PANE_NAMES}")
        super().__init__()
        self.pane = pane


class WorkerStart(BridgeMessage):
    """Start the worker: bring the pop loop up."""

    handler = "worker_start"


class WorkerStop(BridgeMessage):
    """Stop the worker; optionally put it into maintenance with a message."""

    handler = "worker_stop"

    def __init__(self, maintenance: bool | None = None, message: str | None = None) -> None:
        super().__init__()
        self.maintenance = maintenance
        self.message = message


class WorkerMaintenance(BridgeMessage):
    """Toggle maintenance directly; ``on`` is the requested state, ``message`` its reason."""

    handler = "worker_maintenance"

    def __init__(self, on: bool, message: str = "") -> None:
        super().__init__()
        self.on = on
        self.message = message


class WorkerInfoSave(BridgeMessage):
    """Save worker record fields; every ``None`` field means "leave unchanged"."""

    handler = "worker_info_save"

    def __init__(self, info: str | None = None, name: str | None = None, team: str | None = None) -> None:
        super().__init__()
        self.info = info
        self.name = name
        self.team = team


class WorkerDelete(BridgeMessage):
    """Delete the worker after confirmation; ``confirm_name`` must be the exact worker name."""

    handler = "worker_delete"

    def __init__(self, confirm_name: str) -> None:
        super().__init__()
        self.confirm_name = confirm_name


class Refresh(BridgeMessage):
    """Ask the shell to refresh one pane (or everything with ``"all"``)."""

    # Not "refresh": the handlers are methods of the App, and that name is Widget.refresh,
    # which Textual itself calls to repaint.
    handler = "refresh_sections"

    def __init__(self, section: str = "all") -> None:
        if section not in REFRESH_SECTIONS:
            raise ValueError(f"unknown refresh section {section!r}; expected one of {REFRESH_SECTIONS}")
        super().__init__()
        self.section = section


class CardOverride(BridgeMessage):
    """Change one model-card override field; ``value`` is the new value (``None`` reverts to automatic)."""

    handler = "card_override"

    def __init__(self, field: str, value: object = None) -> None:
        super().__init__()
        self.field = field
        self.value = value


class SettingsSave(BridgeMessage):
    """Persist the given settings and apply them to the runtime."""

    handler = "settings_save"

    def __init__(self, settings: Settings) -> None:
        super().__init__()
        self.settings = settings


class FirstRunDone(BridgeMessage):
    """The first-run dialog finished; carry the settings it produced."""

    handler = "first_run_done"

    def __init__(self, settings: Settings) -> None:
        super().__init__()
        self.settings = settings


class EngineAction(BridgeMessage):
    """Run one engine action (:data:`ENGINE_ACTIONS` plus ``"rescan_weights"``) with an optional payload."""

    handler = "engine_action"

    def __init__(self, action: str, payload: object = None) -> None:
        if action not in _ALLOWED_ACTIONS:
            raise ValueError(f"unknown engine action {action!r}; expected one of {_ALLOWED_ACTIONS}")
        super().__init__()
        self.action = action
        self.payload = payload


class EngineConfigSelect(BridgeMessage):
    """Open the engine config at ``path`` in the editor pane."""

    handler = "engine_config_select"

    def __init__(self, path: str) -> None:
        super().__init__()
        self.path = path


class EngineConfigSave(BridgeMessage):
    """Save the edited engine config document; ``save_as`` writes it under ``path`` as a new file."""

    handler = "engine_config_save"

    def __init__(self, path: str, document: dict[str, Any], save_as: bool = False) -> None:
        super().__init__()
        self.path = path
        self.document = document
        self.save_as = save_as


class JobSelect(BridgeMessage):
    """Select a job in the Jobs pane (``None`` clears the selection)."""

    handler = "job_select"

    def __init__(self, job_id: str | None) -> None:
        super().__init__()
        self.job_id = job_id


class PrivacyToggle(BridgeMessage):
    """Show or hide prompt/reply text in the interface; ``None`` flips the current state."""

    handler = "privacy_toggle"

    def __init__(self, show: bool | None = None) -> None:
        super().__init__()
        self.show = show


class AlertDismiss(BridgeMessage):
    """Dismiss the alert identified by ``key``."""

    handler = "alert_dismiss"

    def __init__(self, key: str) -> None:
        super().__init__()
        self.key = key
