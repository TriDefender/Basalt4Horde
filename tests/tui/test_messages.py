"""Contract tests for ``tui/messages``: handler names, fields, defaults, vocabularies and message identity."""

from __future__ import annotations

import inspect
from typing import Any

import pytest
from textual.message import Message

from basalt_worker.config.settings import Settings
from basalt_worker.engine.ports import ENGINE_ACTIONS
from basalt_worker.tui import messages
from basalt_worker.tui.messages import (
    PANE_NAMES,
    REFRESH_SECTIONS,
    BridgeMessage,
    CardOverride,
    EngineAction,
    EngineConfigSave,
    PaneOpen,
    PrivacyToggle,
    Refresh,
    WorkerInfoSave,
    WorkerMaintenance,
    WorkerStop,
)

#: class name → the exact App method the shell dispatches to.
EXPECTED_HANDLERS: dict[str, str] = {
    "PaneOpen": "show_pane",
    "WorkerStart": "worker_start",
    "WorkerStop": "worker_stop",
    "WorkerMaintenance": "worker_maintenance",
    "WorkerInfoSave": "worker_info_save",
    "WorkerDelete": "worker_delete",
    "Refresh": "refresh_sections",
    "CardOverride": "card_override",
    "SettingsSave": "settings_save",
    "FirstRunDone": "first_run_done",
    "EngineAction": "engine_action",
    "EngineConfigSelect": "engine_config_select",
    "EngineConfigSave": "engine_config_save",
    "JobSelect": "job_select",
    "PrivacyToggle": "privacy_toggle",
    "AlertDismiss": "alert_dismiss",
}

_REQUIRED: Any = inspect.Parameter.empty  # marker for "this parameter has no default"

#: class name → (field name, default) pairs in declaration order; ``_REQUIRED`` means no default.
EXPECTED_FIELDS: dict[str, tuple[tuple[str, Any], ...]] = {
    "PaneOpen": (("pane", _REQUIRED),),
    "WorkerStart": (),
    "WorkerStop": (("maintenance", None), ("message", None)),
    "WorkerMaintenance": (("on", _REQUIRED), ("message", "")),
    "WorkerInfoSave": (("info", None), ("name", None), ("team", None)),
    "WorkerDelete": (("confirm_name", _REQUIRED),),
    "Refresh": (("section", "all"),),
    "CardOverride": (("field", _REQUIRED), ("value", None)),
    "SettingsSave": (("settings", _REQUIRED),),
    "FirstRunDone": (("settings", _REQUIRED),),
    "EngineAction": (("action", _REQUIRED), ("payload", None)),
    "EngineConfigSelect": (("path", _REQUIRED),),
    "EngineConfigSave": (("path", _REQUIRED), ("document", _REQUIRED), ("save_as", False)),
    "JobSelect": (("job_id", _REQUIRED),),
    "PrivacyToggle": (("show", None),),
    "AlertDismiss": (("key", _REQUIRED),),
}

#: keyword arguments that construct one instance of each message class.
CONSTRUCT_ARGS: dict[str, dict[str, Any]] = {
    "PaneOpen": {"pane": "jobs"},
    "WorkerStart": {},
    "WorkerStop": {"maintenance": True, "message": "brb"},
    "WorkerMaintenance": {"on": False, "message": "back"},
    "WorkerInfoSave": {"info": "a bridge", "name": "MyWorker", "team": "myteam"},
    "WorkerDelete": {"confirm_name": "MyWorker"},
    "Refresh": {"section": "logs"},
    "CardOverride": {"field": "model_name", "value": "Qwen"},
    "SettingsSave": {"settings": Settings()},
    "FirstRunDone": {"settings": Settings()},
    "EngineAction": {"action": "restart", "payload": {"model": "m"}},
    "EngineConfigSelect": {"path": "basalt.yaml"},
    "EngineConfigSave": {"path": "basalt.yaml", "document": {"a": 1}, "save_as": True},
    "JobSelect": {"job_id": "job-9"},
    "PrivacyToggle": {"show": True},
    "AlertDismiss": {"key": "horde-error"},
}


def all_subclasses(cls: type) -> list[type]:
    """Every subclass of ``cls`` at any depth, so a class added without a table entry fails."""
    found: list[type] = []
    for sub in cls.__subclasses__():
        found.append(sub)
        found.extend(all_subclasses(sub))
    return found


# --- class membership and handlers -------------------------------------------


def test_bridge_message_is_a_textual_message_with_empty_handler() -> None:
    assert issubclass(BridgeMessage, Message)
    assert BridgeMessage.handler == ""  # the base is never dispatched to; subclasses must override


def test_every_subclass_is_a_bridge_message_with_the_exact_handler() -> None:
    subclasses = all_subclasses(BridgeMessage)
    assert {cls.__name__ for cls in subclasses} == set(EXPECTED_HANDLERS)  # a new class must join the table
    for cls in subclasses:
        assert issubclass(cls, BridgeMessage)
        assert issubclass(cls, Message)
        assert cls.handler == EXPECTED_HANDLERS[cls.__name__]


# --- fields, defaults, keyword construction ----------------------------------


@pytest.mark.parametrize("class_name", sorted(EXPECTED_HANDLERS))
def test_fields_and_defaults_match_the_contract(class_name: str) -> None:
    cls = getattr(messages, class_name)
    parameters = tuple(inspect.signature(cls.__init__).parameters.values())[1:]  # drop ``self``
    expected = EXPECTED_FIELDS[class_name]
    assert tuple(p.name for p in parameters) == tuple(name for name, _ in expected)
    for parameter, (_, default) in zip(parameters, expected, strict=True):
        assert parameter.default == (inspect.Parameter.empty if default is _REQUIRED else default)


@pytest.mark.parametrize("class_name", sorted(EXPECTED_HANDLERS))
def test_keyword_construction_sets_every_field(class_name: str) -> None:
    cls = getattr(messages, class_name)
    instance = cls(**CONSTRUCT_ARGS[class_name])
    assert isinstance(instance, BridgeMessage)
    for name, value in CONSTRUCT_ARGS[class_name].items():
        assert getattr(instance, name) == value


@pytest.mark.parametrize("class_name", sorted(EXPECTED_HANDLERS))
def test_omitted_fields_take_their_defaults(class_name: str) -> None:
    """Build with only the required fields; every defaulted attribute must carry the contract default."""
    cls = getattr(messages, class_name)
    required = {
        name: CONSTRUCT_ARGS[class_name][name] for name, default in EXPECTED_FIELDS[class_name] if default is _REQUIRED
    }
    instance = cls(**required)
    for name, default in EXPECTED_FIELDS[class_name]:
        if default is not _REQUIRED:
            assert getattr(instance, name) == default


def test_optional_fields_can_be_left_out_in_keyword_construction() -> None:
    assert (WorkerStop().maintenance, WorkerStop().message) == (None, None)
    assert WorkerMaintenance(on=True).message == ""
    assert (WorkerInfoSave().info, WorkerInfoSave().name, WorkerInfoSave().team) == (None, None, None)
    assert Refresh().section == "all"
    assert CardOverride(field="nsfw").value is None
    assert EngineAction(action="stop").payload is None
    assert EngineConfigSave(path="a.yaml", document={}).save_as is False
    assert PrivacyToggle().show is None


# --- vocabularies -------------------------------------------------------------


def test_pane_names_are_exactly_the_ten_panes_in_order() -> None:
    assert PANE_NAMES == (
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
    assert REFRESH_SECTIONS == PANE_NAMES + ("all",)


def test_pane_open_accepts_every_pane_and_refuses_other_names() -> None:
    for pane in PANE_NAMES:
        assert PaneOpen(pane).pane == pane
    with pytest.raises(ValueError, match="unknown pane"):
        PaneOpen("nope")


def test_refresh_accepts_every_section_and_refuses_other_names() -> None:
    for section in REFRESH_SECTIONS:
        assert Refresh(section).section == section
    with pytest.raises(ValueError, match="unknown refresh section"):
        Refresh("nope")


def test_engine_action_accepts_every_engine_action_plus_rescan_weights() -> None:
    for action in ENGINE_ACTIONS + ("rescan_weights",):
        assert EngineAction(action).action == action
        assert EngineAction(action=action, payload={"x": 1}).payload == {"x": 1}


def test_engine_action_refuses_unknown_actions() -> None:
    for action in ("explode_model", "", "rescan_weights ", "RESTART", "pop"):
        with pytest.raises(ValueError, match="unknown engine action"):
            EngineAction(action)


# --- identity -----------------------------------------------------------------


def test_two_equal_messages_are_distinct_instances() -> None:
    """Textual's Message defines no ``__eq__`` and stamps each instance with its own ``time``, so
    equal-data messages never compare equal — pinning what the App relies on when deduplicating."""
    first, second = PaneOpen("jobs"), PaneOpen("jobs")
    assert first is not second
    assert first != second
    assert first.pane == second.pane == "jobs"
    assert isinstance(first.time, float) and isinstance(second.time, float)


# --- exports --------------------------------------------------------------------


def test_no_handler_name_shadows_a_textual_app_or_widget_member() -> None:
    """The handlers become methods of the App: a name such as ``refresh`` would be Widget.refresh,
    which Textual itself calls to repaint, and every repaint would land in a message handler."""
    from textual.app import App
    from textual.widget import Widget

    taken = set(dir(App)) | set(dir(Widget))
    shadows = [cls.__name__ for cls in all_subclasses(BridgeMessage) if cls.handler in taken]
    assert shadows == []


def test_all_matches_the_public_names_of_the_module() -> None:
    imported = {"annotations", "Any", "ClassVar", "Message", "Settings", "ENGINE_ACTIONS"}
    public = {name for name in vars(messages) if not name.startswith("_")} - imported
    assert set(messages.__all__) == public
    assert all(getattr(messages, name) is not None for name in messages.__all__)
