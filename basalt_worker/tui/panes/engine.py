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
    .engine-line { height: auto; text-overflow: ellipsis; }
    .engine-controls { height: auto; }
    .engine-controls HotZone { width: auto; margin-right: 1; }
    #model-choice { width: 1fr; }
    """

    def compose(self) -> ComposeResult:
        # The engine's facts are its text, shown as it is: markup off on every line.
        yield Static(self.TITLE, classes="section-title", id="pane-title", markup=False)
        with VerticalScroll(id="engine-scroll"):
            with Horizontal():
                yield Pill("unknown", "muted", id="engine-state")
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
                for action, label in (
                    ("launch", "Launch"),
                    ("stop-engine", "Stop"),
                    ("apply-restart", "Restart engine…"),
                ):
                    target = {"stop-engine": "stop", "apply-restart": "restart"}.get(action, action)
                    yield HotZone(label, id=action, message=lambda target=target: EngineAction(target))
            with Horizontal(classes="engine-controls"):
                for action in ("load-engine", "unload-engine", "sleep-engine", "wake-engine"):
                    target = action.removesuffix("-engine")
                    yield HotZone(target.title(), id=action, message=lambda target=target: EngineAction(target))
            yield Input(placeholder="model alias", id="model-choice")
            yield HotZone("Switch model", id="switch-model", message=self._switch)

    def render_state(self, state: UiState) -> None:
        """Display only facts observed from the engine and configured settings."""
        facts = state.engine
        self.query_one("#engine-state", Pill).set(state.engine_state, engine_pill_level(state.engine_state))
        self._set("#engine-mode", "Managed" if state.engine_managed else "Attached")
        next_config = self.query_one("#engine-next-config", Static)
        next_config.display = state.engine_managed
        active = state.settings.engine.active_config if state.settings else None
        next_config.update(f"Next launch config: {active or 'None selected'}")
        health = "reachable" if facts.reachable else "down"
        if state.engine_state in ("down", "error"):
            health = "down"
            if facts.model_ids or facts.reachable:
                health += " (last facts may be stale)"
        if state.engine_state not in ("down", "error") and (facts.loading or state.engine_state == "loading"):
            suffix = f" ({facts.load_percent:g}%)" if facts.load_percent is not None else ""
            health = f"loading{suffix}"
        self._set("#engine-health", f"Health: {health}")
        self._set("#engine-version", f"Version: {facts.version or '—'}")
        self._set("#engine-models", "Models: " + (", ".join(facts.model_ids) or facts.model_id or "—"))
        self._set(
            "#engine-model-status",
            f"Selected model: {facts.model_id or '—'} | Status: {self._safe_record(facts.model_status)}",
        )
        self._set(
            "#engine-slots",
            self._slot_summary(facts.slots, facts.concurrency),
        )
        progress = f"{facts.load_percent:g}%" if facts.load_percent is not None else "—"
        self._set("#engine-progress", f"Load progress: {progress}" if facts.loading else "Load progress: —")
        self._set("#engine-log", "Recent engine log: " + (" | ".join(state.engine_log_tail) or "—"))
        command = "unavailable in attached mode"
        if state.engine_managed:
            command = self._launch_command(facts.launch_argv) or "not recorded"
        self._set("#engine-restart-command", f"Restart command: {command}")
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
            return f"Slots (serving reported by engine)\n  Serving: {serving if serving is not None else '—'}"
        rows = ["Slots (observed engine records)"]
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
