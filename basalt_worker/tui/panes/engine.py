"""Observed engine status and operator controls."""

from __future__ import annotations

import shlex
import subprocess
import sys
from collections.abc import Mapping
from typing import ClassVar

from textual.app import ComposeResult
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import Input, Static

from basalt_worker.console import terminal_safe
from basalt_worker.core.model_card import EngineFacts
from basalt_worker.i18n import state_label, tr
from basalt_worker.tui.levels import engine_pill_level
from basalt_worker.tui.messages import EngineAction
from basalt_worker.tui.panes import Pane
from basalt_worker.tui.store import UiState
from basalt_worker.tui.widgets import HotZone, Pill

__all__ = ["EnginePane"]


class EnginePane(Pane):
    """Render observed engine facts and issue operator requests."""

    NAME: ClassVar[str] = "engine"
    TITLE: ClassVar[str] = "Engine"
    DEFAULT_CSS = """
    #engine-scroll { height: 1fr; }
    #engine-state { width: auto; margin-right: 1; }
    #engine-mode { width: 1fr; }
    .engine-line { height: auto; text-overflow: ellipsis; }
    .engine-controls { height: auto; }
    .engine-controls HotZone { width: auto; margin-right: 1; }
    #model-choice { width: 1fr; }
    """

    def compose(self) -> ComposeResult:
        yield Static(tr("nav." + self.NAME), classes="section-title", id="pane-title", markup=False)
        with VerticalScroll(id="engine-scroll"):
            with Horizontal(classes="row"):
                yield Pill(state_label("unknown"), "muted", id="engine-state")
                yield Static("", id="engine-mode", classes="muted", markup=False)
            for key in (
                "next-config",
                "health",
                "version",
                "models",
                "model-status",
                "slots",
                "progress",
                "restart-command",
                "log",
            ):
                yield Static("", id=f"engine-{key}", classes="engine-line", markup=False)
            with Horizontal(classes="engine-controls"):
                for action, key in (
                    ("launch", "engine.action.launch"),
                    ("stop-engine", "engine.action.stop"),
                    ("apply-restart", "engine.action.restart"),
                ):
                    target = {"stop-engine": "stop", "apply-restart": "restart"}.get(action, action)
                    yield HotZone(tr(key), id=action, message=lambda target=target: EngineAction(target))
            with Horizontal(classes="engine-controls"):
                for action in ("load-engine", "unload-engine", "sleep-engine", "wake-engine"):
                    target = action.removesuffix("-engine")
                    yield HotZone(
                        tr(f"engine.action.{target}"), id=action, message=lambda target=target: EngineAction(target)
                    )
            yield Input(placeholder=tr("engine.placeholder.model_alias"), id="model-choice")
            yield HotZone(tr("engine.action.switch_model"), id="switch-model", message=self._switch)

    def render_state(self, state: UiState) -> None:
        """Display only facts observed from the engine and configured settings."""
        facts = state.engine
        self.query_one("#engine-state", Pill).set(
            state_label(state.engine_state), engine_pill_level(state.engine_state)
        )
        self._set("#engine-mode", tr("engine.mode.managed") if state.engine_managed else tr("engine.mode.attached"))
        next_config = self.query_one("#engine-next-config", Static)
        next_config.display = state.engine_managed
        active = state.settings.engine.active_config if state.settings else None
        next_config.update(terminal_safe(tr("engine.next_config", config=active or tr("engine.none_selected"))))
        health = tr("engine.health.reachable") if facts.reachable else tr("engine.health.down")
        if state.engine_state in ("down", "error"):
            health = tr("engine.health.down")
            if facts.model_ids or facts.reachable:
                health += tr("engine.health.stale_suffix")
        if state.engine_state not in ("down", "error") and (facts.loading or state.engine_state == "loading"):
            if facts.load_percent is not None:
                health = tr("engine.health.loading_pct", percent=f"{facts.load_percent:g}")
            else:
                health = tr("engine.health.loading")
        self._set("#engine-health", tr("engine.health", health=health))
        self._set("#engine-version", tr("engine.version", version=facts.version or "—"))
        self._set("#engine-models", tr("engine.models", models=", ".join(facts.model_ids) or facts.model_id or "—"))
        self._set(
            "#engine-model-status",
            tr("engine.model_status", model=facts.model_id or "—", status=self._safe_record(facts.model_status)),
        )
        self._set(
            "#engine-slots",
            self._slot_summary(facts.slots, facts.concurrency),
        )
        progress = f"{facts.load_percent:g}%" if facts.load_percent is not None else "—"
        self._set("#engine-progress", tr("engine.load_progress", progress=progress if facts.loading else "—"))
        self._set("#engine-log", tr("engine.recent_log", log=" | ".join(state.engine_log_tail) or "—"))
        command = tr("engine.command.unavailable")
        if state.engine_managed:
            command = self._launch_command(facts.launch_argv) or tr("engine.command.not_recorded")
        self._set("#engine-restart-command", tr("engine.restart_command", command=command))
        for action in (
            "launch",
            "stop-engine",
            "apply-restart",
            "load-engine",
            "unload-engine",
            "sleep-engine",
            "wake-engine",
            "switch-model",
        ):
            control = self.query_one(f"#{action}", HotZone)
            control.display = self._action_available(action, state.engine_state, state.engine_managed, facts)
            if action == "launch":
                control.disabled = not state.engine_managed or facts.reachable
            elif action in ("stop-engine", "apply-restart"):
                control.disabled = not state.engine_managed or not facts.reachable
            else:
                control.disabled = not facts.reachable
        self.query_one("#model-choice", Input).display = facts.reachable and not facts.loading

    @staticmethod
    def _action_available(action: str, engine_state: str, managed: bool, facts: EngineFacts) -> bool:
        """Show only lifecycle actions that can change the currently observed engine state."""
        loading = facts.loading
        reachable = facts.reachable
        asleep = facts.asleep
        loaded = facts.loaded
        if loading or engine_state in ("loading", "starting"):
            return False
        match action:
            case "launch":
                return managed and not reachable
            case "stop-engine" | "apply-restart":
                return managed and reachable
            case "load-engine":
                return reachable and not loaded and not asleep
            case "unload-engine" | "sleep-engine":
                return reachable and loaded and not asleep
            case "wake-engine":
                return reachable and asleep
            case "switch-model":
                return reachable
            case _:
                return False

    def _switch(self) -> EngineAction:
        """Request the entered model alias."""
        return EngineAction("switch_model", {"model": self.query_one("#model-choice", Input).value})

    def _set(self, selector: str, value: str) -> None:
        # Engine facts (version, model ids, the log tail) are the engine's text; the
        # terminal must not obey control characters hidden in them. The widget renders
        # literally (markup off), so nothing in the text is parsed away.
        self.query_one(selector, Static).update(terminal_safe(value))

    @staticmethod
    def _safe_record(record: Mapping[str, object] | None) -> str:
        """Format selected model status without displaying credential-like fields."""
        if not record:
            return "—"
        return (
            ", ".join(
                f"{key}={EnginePane._safe_value(value)}"
                for key, value in record.items()
                if not any(
                    secret in key.casefold()
                    for secret in ("key", "token", "secret", "authorization", "prompt", "credential")
                )
            )
            or "—"
        )

    @staticmethod
    def _safe_value(value: object) -> str:
        """Serialize nested slot or status data while redacting sensitive descendants."""
        if isinstance(value, Mapping):
            return "{" + EnginePane._safe_record(value) + "}"
        if isinstance(value, list | tuple):
            return "[" + ", ".join(EnginePane._safe_value(item) for item in value) + "]"
        return str(value)

    @classmethod
    def _slot_summary(cls, slots: tuple[Mapping[str, object], ...], serving: int | None) -> str:
        """Render observed slot records, with the aggregate only as the empty-record fallback."""
        if not slots:
            return tr("engine.slots.reported", serving="—" if serving is None else serving)
        rows = [tr("engine.slots.observed")]
        rows.extend(f"  {index}: {cls._safe_record(slot)}" for index, slot in enumerate(slots, start=1))
        return "\n".join(rows)

    @staticmethod
    def _launch_command(argv: tuple[str, ...] | None) -> str | None:
        """Quote the managed argv for this OS, redacting direct credential arguments."""
        if not argv:
            return None
        safe: list[str] = []
        hide_next = False
        for argument in argv:
            if hide_next:
                safe.append("<redacted>")
                hide_next = False
                continue
            if argument.casefold() in ("--api-key", "--apikey", "--token", "--secret"):
                safe.append(argument)
                hide_next = True
            elif any(marker in argument.casefold() for marker in ("apikey=", "api-key=", "token=")):
                safe.append("<redacted-argument>")
            else:
                safe.append(argument)
        if sys.platform == "win32":
            return subprocess.list2cmdline(safe)
        return shlex.join(safe)
