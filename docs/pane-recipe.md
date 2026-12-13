# Pane recipe — writing a pane for the BasaltWorker shell

Every pane is a subclass of `basalt_worker.tui.panes.Pane`, registered once, driven by
the shell. This is the reference for writing one; read it before your first pane.

## 1. The skeleton

```python
from __future__ import annotations
from typing import ClassVar
from textual.app import ComposeResult
from basalt_worker.tui.panes import Pane
from basalt_worker.tui.store import UiState


class JobsPane(Pane):
    """One sentence on what the pane shows."""

    NAME: ClassVar[str] = "jobs"  # a PANE_NAMES entry; the registry key
    TITLE: ClassVar[str] = "Jobs"  # shown here and in the sidebar row

    def compose(self) -> ComposeResult:
        yield Static(self.TITLE, classes="section-title", id="pane-title")
        ...

    def render_state(self, state: UiState) -> None: ...  # bring the content up to date with state
```

The shell calls `compose()` once per switch, right after mounting the pane into
`#main`; it calls `render_state(state)` immediately after the mount and again after
every store change (bus event or handler mutation). Both may run while the pane is
not yet painted — `render_state` must tolerate being called any number of times,
including with unchanged state.

## 2. Reading state

`render_state` receives the `UiState` — treat it as read-only. Panes never mutate the
store, never reach `app.store` themselves, never touch the supervisor, and never read
private attributes of other widgets. Everything shown comes from the handed-over
state; keep nothing but the pane's own local control state (filters, selections).

## 3. Acting

One gesture posts one message: give a `HotZone`/`StatusCard`/`ClickableRow` a
`message=` factory (`lambda: PaneOpen("jobs")`-style) and the activation posts it for
you; the shell dispatches it to the handler named by the message's `handler` class
attribute. Never call App actions or the supervisor directly.

The SHELL confirms the destructive gestures — worker stop, engine restart, model
switch, worker delete, maintenance on (and quit). A pane therefore never opens a
confirm dialog itself; post the plain message (`WorkerStop()`, `EngineAction("restart")`)
and let the shell ask.

One dialog at a time. While a confirm is on screen, a further request that would ask
is dropped, not queued — a key tapped twice gives one dialog. A pane has nothing to do
for this; it is why a pane must not disable a control "while a dialog is open".

The shell answers these questions for you (public App properties and methods):
`app.open_config` (the `BasaltConfig` the editor works on), `app.config_issues`,
`app.weights` (the last `scan_weights` result), `app.settings`. The Logs pane alone
takes a constructor argument (`log_path`); every other pane takes none.

**A job's text has one door.** `await app.job_text(job_id)` returns what a job was
given — `{"kind": "prompt", "prompt"}` or `{"kind": "chat", "messages"}` — and
`None` unless prompts are shown (`state.privacy_show_prompts`, flipped by posting
`PrivacyToggle`). The runtime keeps a job's text only while prompts are shown and
forgets it the moment they are not, so there is nothing to show for a hidden
session. A pane never reads a prompt anywhere else, never puts one in a log line,
and never keeps a copy of its own.

## 4. Layout and styling

Use only the token sheet (`basalt_worker/tui/theme.tcss`) — its variables and the
`.row`/`.column`/`.grow`/`.scroll`/`.pad`/`.gap`/`.muted`/`.section-title`/`.numeric`/
`.fill` helpers — plus the five shared widgets (`HotZone`, `StatusCard`, `ClickableRow`,
`Pill`, `Sparkline`). Pane-local CSS goes in the pane's own `DEFAULT_CSS` and styles
only `#id`/`.class` selectors: no widget-type selectors, no inline colours, no colors
at all (tokens only). Keep list rows one line tall; escape data text
(`textual.markup.escape`) so `[b]` in a model name renders literally.

**Design for 56×22.** At the 80×24 minimum the sidebar takes 24 columns, so a pane has
56 columns and 22 rows, its own title row included. At 200×60 it has 176×58. Everything
must work at the first size and look intentional at the second.

**Docked widgets do not stack.** In Textual 8 every dock is anchored to a corner of
its parent's whole region — `dock: top` and `dock: left` both start at the top-left
corner — and only the undocked children get the space the docks leave. A `dock: left`
column beside a `dock: top` bar of the same parent therefore covers the bar. To put
two regions side by side, use a layout container (`Horizontal`/`Vertical`, or the
`.row`/`.column` helpers); dock at most one edge in a parent. The shell itself keeps
its sidebar and its main area inside one undocked `#body` for this reason.

**A pane owns its scroll container.** Anything that can grow long sits in a
`VerticalScroll` (or a container with `classes="scroll"`). The Screen's own scrollbar
never counts: below 80×24 the shell covers everything with its too-small overlay.
Scrollbars are styled by the shell — the track is the content's background and the
thumb the muted blue — and a pane leaves them alone.

**A `RichLog` wraps only down to its `min_width`** (78 by default) and only as a line
is written: pass `min_width=0` and rewrite the view when the width changes, as the
Log pane does.

**Panes define no key bindings.** Every key is the shell's and is listed by the Help
pane; a pane's controls are reached with the focus and enter/space, or with the mouse.

The shell has six primary destinations: Dashboard, Jobs, Models, Engine, Settings and
Logs. Keys `1`–`6` jump to them; `?` opens Help. Horde and worker details appear under
Dashboard; Config & weights appears under Engine. Only the active parent shows its
secondary links, and nested routes keep that parent marked active. Models opens the
model card. All registered pane names remain valid for `PaneOpen` and `--pane`,
including screenshot selection.

**A first run opens on Settings.** Without a horde key the shell opens the Settings
pane instead of the Dashboard. The Settings pane leads with its first-run section
whenever `state.worker_state == "unconfigured"`: the API key, the worker name, the
engine mode.
## 5. Testing recipe

In `tests/tui/test_<pane>.py`, drive a real app like the shell does:

```python
def build_app() -> App:
    store = demo_store()            # or a purpose-built Store(Settings(...))
    app = BridgeApp(supervisor=FakeSupervisor(), store=store)
    return app

async def test_...() -> None:
    app = build_app()
    async with app.run_test(size=(80, 24)) as pilot:
        app.post_message(PaneOpen("jobs"))
        await pilot.pause()
        await pilot.click("#some-row")          # click and assert the posted message
        ...
        store.apply(SomeEvent())                # or app.add_log(...) / add_alert(...)
        await pilot.pause()
        assert ...                              # assert render_state updated the content
        assert_layout(app)                      # 80×24 ...
    async with app.run_test(size=(200, 60)) as pilot:
        ...
        assert_layout(app)                      # ... and 200×60
```

- Mount the pane through `PaneOpen` (that is what the shell does) or query the pane
  after `app.post_message(PaneOpen(name))`.
- Click and assert the posted message; drive `render_state` through the store and
  assert the content.
- `assert_layout(app)` (`tests/tui/layout.py`) at **80×24** and **200×60**. It
  enforces three rules: every interactive widget (focusable, not disabled) is on
  screen or inside a scrolling ancestor other than the Screen; the cell in the middle
  of its visible part shows that widget or one of its descendants; and docked children
  of one parent on different edges do not overlap. A failure message names the
  widget and its region — fix the layout, never the helper.
- A test that answers a dialog posts its messages, then waits as `settle()` in
  `tests/tui/test_app.py` does (the shell asks in a worker and carries the answer out
  in the message pump).
- A pane that depends on its width is also tested across a resize
  (`await pilot.resize_terminal(width, height)`), since Textual lays text out once.
- Use `uv run python -m basalt_worker --screenshot <dir>` when capturing SVGs for visual
  review; `tests/tui/test_cli.py` already covers screenshot output for every pane.
- Use the `FakeSupervisor` pattern from `tests/tui/test_app.py` (records calls, raises
  on demand); never a real runtime, never a network, only `tmp_path` paths.

## 6. Rules of thumb

- Escape every data text; escape nothing you compose yourself with the sheet's markup.
- Keep rows one line: long values truncate (`text-overflow: ellipsis`), never wrap.
- Show the three states: empty ("no jobs yet"), loading ("waiting for the horde"),
  error (the alert or the reason in `state.worker_error`) — a blank pane reads as broken.
- Prefer one `StatusCard` per fact over prose; a `Sparkline` for the kudos series,
  `Pill`s for states, `ClickableRow`s for lists, `HotZone`s for buttons.
- Numbers get `classes="numeric"`; secondary text gets `classes="muted"`.

## 7. Verified facts about Textual 8.2.8 the panes rely on

- A `CSS` class attribute is honoured on `Screen` and `App` only; a widget's or a
  pane's own styles go in its `DEFAULT_CSS`, which Textual scopes to that class.
- In a widget's or the app's `on_resize`, read `event.size`, not `self.size`: Textual
  dispatches the public handler before the private one that updates the size, so
  `self.size` is still the previous size there.
- `pilot.pause()` returns when the app's queues are idle; it does not wait for a worker
  to finish. A dialog flow's worker lives until the dialog is answered, so
  `app.workers.wait_for_complete()` would never return while one is open.
- `app.query_one(...)` searches the app's base screen — also while a modal is the current
  screen, when it does not see the modal. A dialog's widgets are reached through the
  dialog (`app.screen.query_one(...)`), a pane's through `app.current_pane_widget`.
- `textual.color.Color` (stylesheet values) and `rich.color.Color` (what
  `get_style_at` returns) are different classes of the same name.
