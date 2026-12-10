"""Operator command defaults and validation of navigation and engine actions."""

from __future__ import annotations

import pytest

from basalt_worker.engine.ports import ENGINE_ACTIONS
from basalt_worker.tui.messages import (
    PANE_NAMES,
    REFRESH_SECTIONS,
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
