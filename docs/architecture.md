# BasaltWorker — architecture and current boundaries

BasaltWorker connects a local [Basalt](https://github.com/Ex3c4Def/basalt_ada) inference engine
to the [AI Horde](https://aihorde.net) as a **text worker**: it asks the horde for text jobs,
runs them on the engine, and submits the results, while a terminal interface shows what is
going on and lets one person run the whole thing with the mouse.

**Current boundaries:** Engine status/control and Settings panes provide the
operator controls described here and in the engine-management reference;
first-run key validation is part of Settings. The configured local worker is
the only managed record; other worker records are read-only. Production Horde
deployment and GPU behavior are unverified.

This document explains how the program is put together and why. Each section names the code
that implements it; the rules themselves are in [horde-protocol.md](horde-protocol.md),
[engine-management.md](engine-management.md) and [model-card.md](model-card.md).

## Contents

1. The two sides
2. The map
3. The runtime
4. The interface
5. Settings, secrets and files
6. Invariants
7. Where the plan's decisions live
8. How it is tested
9. What is not verified

## 1. The two sides

```
                 ┌──────────────────────────── one asyncio loop ────────────────────────────┐
 settings ──►    │  WorkerSupervisor ──► EventBus ──► Store ──► UiState ──► panes (Textual)  │
 secrets ──►     │    ├─ EngineSupervisor (EngineWatch, owned process, engine actions)       │
                 │    ├─ HordeMonitor   (record, account, performance, modes, news, models)  │
                 │    ├─ Pool: one pop loop + up to `threads` runners                        │
                 │    └─ run_prompt_job / run_chat_job ──► HordeClient · BasaltClient         │
                 └────────────────────────────────────────────────────────────────────────────┘
```

A **runtime** that does the work and knows nothing about terminals, and an **interface**
that shows the runtime's state and asks it to do things. The runtime publishes typed events
on an in-process `EventBus`; the interface reduces them into one `UiState` and acts only
through a small port. Nothing in `basalt_worker/engine/` imports Textual, so the whole worker
is tested without a terminal, and the interface is tested without a worker.

## 2. The map

| Where | What lives there |
|---|---|
| `basalt_worker/constants.py` | The frozen identity: `__version__`, `BRIDGE_AGENT`, `USER_AGENT`. |
| `basalt_worker/config/` | `Settings` (pydantic, six sections), the TOML store for settings and secrets, platform paths, the single-instance lock. |
| `basalt_worker/core/` | Pure logic with no I/O: the model card and the pop body, the sampler gate, prompt- and chat-job request mapping, stream assembly and the bridge's enforcement guarantees, instruct-format adaptation (re-derived tables), thinking helpers, session statistics, fault reasons. |
| `basalt_worker/adapters/` | The world outside: the horde client, the Basalt client, the Basalt config file, the managed engine process, the engine facts. |
| `basalt_worker/engine/` | The asyncio runtime: events, the bus, the ports (the seam), the card builder, the pool, the two job runners, submit retry, the three supervisors. |
| `basalt_worker/runtime.py` | The composition root: builds the parts and runs them together. |
| `basalt_worker/logsink.py` | The rotating, redacting file log. |
| `basalt_worker/tui/` | The interface: messages, the store, the token sheet, the shared widgets, the shell, the panes, the dialogs, the exit guard. |
| `basalt_worker/cli.py`, `__main__.py` | The command line. |
| `tests/contract/` | The in-process fakes (horde, Basalt) and the contract tests that hold the parts to their seams. |
| `docs/` | This document, the three reference documents, the horde swagger snapshot, the pane recipe. |

Dependencies point one way: `tui` → `engine`/`adapters`/`core`/`config`; `engine` →
`adapters`/`core`/`config`; `core` → `config` only for the settings types.

## 3. The runtime

### 3.1 The seam (`engine/ports.py`)

The engine side, the horde monitors and the worker were written in parallel against three
protocols, and they still talk only through them:

| Protocol | Implemented by | Used by | Offers |
|---|---|---|---|
| `EnginePort` | `engine/engine_supervisor.py` | the worker | `state`, `facts`, `vision_probe`, `managed`, `action()` |
| `HordeFactsSource` | `engine/monitors.py` | the worker | `facts` (known models, the owner's trust, the worker's flags) |
| `SupervisorPort` | `engine/supervisor.py` | the interface | the worker's states, start/stop, maintenance, info, delete, reload settings, engine actions, exit |

`tests/contract/test_runtime_ports.py` holds each implementation to its port member by
member — a property is a property and an async call is a coroutine function.

### 3.2 The worker (`engine/supervisor.py`)

`WorkerSupervisor` is what the horde sees. Its states, and what moves it between them:

| State | Meaning | Left by |
|---|---|---|
| `unconfigured` | no horde API key: nothing is popped, the horde is never called | a key, then Start |
| `stopped` | idle — at launch only until the engine can serve and the horde answers | Start, or by itself (`start_when_ready`) |
| `starting` | maintenance cleared, the pop loop is being brought up | the loop is up → `online`; a refusal → `stopped` |
| `online` | the pop loop runs | Stop → `draining`; the horde's maintenance → `maintenance`; moderators → `blocked`; a refused key or pop → `error` |
| `draining` | popping stopped, running jobs are allowed to finish | jobs done → `stopped` or `maintenance` |
| `maintenance` | the horde holds this worker in maintenance | Start (clears the flag first) |
| `blocked` | the horde's moderators put the worker into maintenance | Start, once they lift it |
| `error` | a rejected key or a refused pop | Start |

Every change goes through one method that publishes a `WorkerEvent`. While online, one
`Pool` pops (`engine/pool.py`): at most one pop per poll interval and only while a runner is
free, up to the advertised `threads` runners at once — so the horde sees one pop per second
from this worker however many jobs it runs. A pop happens only when the advertisement is
ready; otherwise the loop waits and the interface is told why.

A popped job becomes a `JobContext` with a monotonic deadline and is handed to a runner:

- `engine/job_prompt.py` — a horde prompt job on Basalt's raw generate stream: instruct
  format adaptation with a thinking budget, the bridge's cut-offs, the KoboldAI output rules,
  the single empty-generation fallback.
- `engine/job_chat.py` — a horde chat job on Basalt's chat-completions stream: deltas are
  forwarded to the horde while generating (that is what keeps a streaming job's lease alive),
  then the reply is assembled, checked against the two guarantees the bridge advertises, and
  submitted.

Both runners answer every job they are given, including by an unexpected exception: a job the
horde never hears about counts as dropped, and twenty dropped jobs in an hour put a worker
into maintenance. Submissions that fail transiently are retried (`engine/submit.py`).

### 3.3 The advertisement (`engine/card_builder.py`, `core/model_card.py`, `core/pop.py`)

The card — what the worker tells the horde it can do — is derived data. One function turns
the engine facts, the horde facts, the settings' overrides and the vision-probe verdict into
three things that always agree: the model card, the pop body built from it, and the runners'
capabilities. The worker supervisor re-derives when an input changes (compared through a
signature) and publishes a `CardEvent`; nothing else builds a card or a pop body. See
[model-card.md](model-card.md).

### 3.4 The engine side (`engine/engine_supervisor.py`, `adapters/engine_facts.py`)

`EngineWatch` gathers the engine's facts every two seconds (`/health`, the version
fingerprint, `/v1/models`, `/v1/status`) and classifies a state; it publishes only on change.
`EngineSupervisor` adds the owned process in managed mode (launch, restart with back-off, a
start timeout, the stop ladder), the unreachable alert, the output pump and the eight engine
actions. See [engine-management.md](engine-management.md).

### 3.5 The horde monitors (`engine/monitors.py`)

One read-only poll cycle on an interval: this worker's record, the owner account, the horde's
performance counters, modes, news, moderator messages, and the model reference once per model
interval. Each step is independent; a failure marks the cycle stale and stretches the next
pause to a minute at most. The worker reads two facts from it — which model names the horde
knows, and whether the owner is trusted — and the interface reads everything else through
`HordeEvent`s.

### 3.6 Composition and lifetime (`runtime.py`)

`build_runtime` creates the two clients, the engine key (generated for a managed launch when
the user set none), takes the single-instance lock, and wires the parts. `run_runtime` runs
the engine watch, the monitors (with a key) and the worker until the worker is asked to exit;
whatever happens then, the owned engine is stopped, the loops are ended and the clients are
closed.

**The worker starts by itself.** The program builds its runtime with `start_when_ready`:
as the legacy bridge did, a launched worker works. It starts at once when the engine can
serve and the horde answers; otherwise the start stays armed and the worker says why it is
waiting — it goes ahead on the engine event that finds the engine ready, and, when the horde
did not answer, on the horde poll that finds it answering again. An explicit Stop disarms it.
Nothing is armed without a key, or in a second instance on the same configuration directory.

A session, end to end:

1. **Start.** The worker clears a stale maintenance flag, brings the pool up and goes online —
   by itself at launch, or on Start.
2. **Work.** Pop → run → submit, one `JobEvent` per step; terminal jobs fold into the session
   statistics (`core/stats.py`, published as `StatsEvent`).
3. **Stop.** Popping ends, running jobs drain for the configured time, what outlives it is
   cancelled (and faults itself), then the horde is told the worker is in maintenance — within
   a five-second budget, because a worker that goes silent looks online for five minutes.
4. **Exit.** The same with the exit drain timeout, then the lock is released and the loops end.

Two guards watch the session: the fault guard (more than half of the last twenty jobs
faulted, once per episode, an optional automatic pause) and the idle alert (online for ten
minutes without a single job, with the top skipped reasons).

## 4. The interface

### 4.1 Messages (`tui/messages.py`)

Every gesture in the interface is one `BridgeMessage` posted to the `App`; each class names,
in `handler`, the `App` method that handles it. Panes, menu rows and cards post them; the
shell binds each message class's Textual handler name to its `handler` at import, so the
dispatch is in one place and a registry test proves that no message exists without a handler.
The vocabularies are closed: ten pane names, the refresh sections, the engine actions.

### 4.2 State (`tui/store.py`)

A `Store` reduces the runtime's events into one `UiState`: the worker's and the engine's
state, the card, the statistics, the horde's record of this worker and the horde-wide data,
the skipped counters, a bounded job history, the alerts, the log ring and the engine's output
tail. Panes read it and never mutate it. The store imports nothing from Textual (proven in a
fresh interpreter).

### 4.3 The shell (`tui/app.py`)

A header (the worker's name, a pill per state — the worker's and the engine's — and the
session's kudos), a sidebar of ten clickable rows, one pane, a footer with clickable
bindings. Every action is reachable by mouse alone and by keyboard alone; below 80×24 an
overlay says so and covers everything.

The shell owns what must happen the same way everywhere: confirmations (stop, restart,
switch model, delete, maintenance on, quit), error dialogs with the horde's status and
return code, settings validation and persistence, the engine config's load/save with its
conflict guard, and the quit sequence that drains before it exits. **One dialog at a time:**
a request that would ask, arriving while a confirm is on screen, is dropped rather than
stacking a second dialog. It drives the runtime only through `SupervisorPort`, so a fake
stands in for it in every interface test.

Three things in the shell are the way they are because Textual 8 works as it does, and each
is pinned by a test: the sidebar and the main area sit inside one undocked container, because
docked widgets are anchored to their parent's corners and do not stack (a docked sidebar
would cover the header); the too-small overlay is decided from the resize event's size,
because the app's own `on_resize` runs before Textual updates it; and scrollbars are styled
by a rule that matches the scroll containers, because their colours are not inherited. The
shell has no command palette: the keys the Help pane lists are the whole truth.

### 4.4 The dialect (`tui/theme.tcss`, `tui/widgets/`)

One token sheet and five shared widgets are the whole visual vocabulary; panes never name a
colour. Cards and buttons are boxes, list rows are rows; whatever highlights is clickable.

The Jobs pane may show what a job was given, and only through one door: the runtime keeps a
job's text in memory — bounded, never published, never logged — only while prompt visibility
is on, and forgets it the moment it is turned off. Off, which is the default, there is nothing
to show.
[pane-recipe.md](pane-recipe.md) is the guide a pane is written from, and
`tests/tui/layout.py` asserts three rules in every pane test, at 80×24 and at 200×60: every
interactive widget is on screen or inside a scrolling ancestor of its own; the cell in the
middle of its visible part shows that widget or one of its children; and docked children of
one parent on different edges do not overlap.

## 5. Settings, secrets and files

- **Settings** (`config/settings.py`, `config/store.py`): one pydantic model in six sections
  (`horde`, `worker`, `engine`, `card`, `adapters`, `ui`), stored as `settings.toml` in the
  platform's user configuration directory. Unknown keys are rejected by name; values are
  validated when loaded and again whenever the interface changes them.
- **Secrets**: the two API keys live in a separate `secrets.toml` (mode 0600 where the OS
  honours it) or in the environment (`HORDE_API_KEY`, `BASALT_API_KEY`, which win). They are
  masked everywhere and never written to a log.
- **Paths** (`config/paths.py`): the configuration and log directories come from the platform
  conventions; `BASALT_WORKER_CONFIG_DIR` and `BASALT_WORKER_LOG_DIR` override them (tests
  and the `--config-dir` flag rely on that).
- **Logs** (`logsink.py`): a rotating file (5 MB, three backups) in the log directory, every
  line through the redaction filter; the interface keeps its own in-memory ring.
- **Single instance** (`config/instance_lock.py`): a lock file in the configuration directory.
  A second instance there starts read-only: it may not run the worker, and in managed mode it
  never launches an engine.

## 6. Invariants

| Invariant | Enforced by |
|---|---|
| The bridge identity is one source literal with no setting, flag or environment override | `constants.py`; `tests/unit/test_identity.py` |
| Text only: no image endpoint is ever called | `adapters/horde_client.py` has none; a guardrail scan at every gate |
| One pop per poll interval per worker, whatever the thread count | `engine/pool.py`; `tests/integration/test_pool.py` |
| No pop without a key, without the instance lock, or against an engine that cannot serve | `WorkerSupervisor.start_worker` and `_pop` |
| A popped job is always answered | the never-drop nets in both runners; `engine/submit.py` |
| Never declare a capability the engine was not observed to have | `core/model_card.py`; `engine/card_builder.py` |
| Deadlines use the monotonic clock | `WorkerSupervisor._run_job`; both runners' cut-offs |
| Every stop path drains, then marks maintenance | `WorkerSupervisor.stop_worker`, `_shutdown` |
| The runtime imports no Textual; the store imports no Textual | the import graph; a test that imports the store in a fresh interpreter |
| Prompts are never logged; no secret is written to disk unredacted | the runners' events carry ids and lengths only; `logsink.redact` |
| A job's text exists in memory only while prompts are shown, and never in an event | `WorkerSupervisor.set_show_prompts` (forgets at once when turned off); `BridgeApp.job_text` is the one way the interface reads it |
| Without a horde key the interface opens on Settings, where the first run begins | `cli.serve` (`first_run`); `tests/integration/test_serve.py` |
| A launched worker works: it starts by itself, and only a stop by hand keeps it stopped | `WorkerSupervisor.start_when_ready`; `tests/integration/test_serve.py` |
| One dialog flow at a time | `BridgeApp._dialog_flow`; `tests/tui/test_app.py` |
| The shell's header and footer are never covered; every interactive widget is visible | `tests/tui/layout.py`, `tests/tui/test_app.py` |
| No test changes process-wide state for the tests after it | the autouse fixture in `tests/conftest.py` |

## 7. Where the plan's decisions live

| Decision | Where |
|---|---|
| D1 stack (Python ≥ 3.11, Textual, httpx, pydantic v2, uv, PyInstaller) | `pyproject.toml`, `packaging/` |
| D3 the identity is one frozen literal | `constants.py` |
| D4 managed and attached engine modes | `engine/engine_supervisor.py`, `adapters/basalt_process.py` |
| D5 one asyncio loop; the runtime imports no Textual | `engine/`, `runtime.py` |
| D6 the card is derived data with provenance; `threads` is the engine's serving slots | `core/model_card.py`, `engine/card_builder.py` |
| D7 every stop path drains, then marks maintenance | `engine/supervisor.py`; `tui/exit_guard.py` (a window close) |
| D8/D9 clean-room; adapter tables re-derived in our own schema | `core/prompt_adapter/`, `NOTICE` |
| D10/D11 secrets outside the repo; prompts not logged | `config/store.py`, `logsink.py` |
| D12 in-process fakes; an optional real-engine test | `tests/contract/`, `tests/integration/test_real_basalt_mock_engine.py` |
| D13 Windows first, POSIX through a `ProcessHandle` abstraction | `adapters/basalt_process.py` |
| D14 frozen contracts before parallel work | `engine/ports.py`, `engine/events.py`, `engine/jobs_types.py`, `tui/messages.py`, `tui/store.py` |
| D15 one visual dialect | `tui/theme.tcss`, `tui/widgets/`, `docs/pane-recipe.md` |
| D16 one instance per configuration directory | `config/instance_lock.py`, `runtime.py` |
| D17 one pop loop, N runners | `engine/pool.py` |
| D18 the engine auto-restart | `engine/engine_supervisor.py` |

## 8. How it is tested

- **Unit tests** for the pure logic and each adapter.
- **Contract tests** (`tests/contract/`): the fakes themselves against the horde's and the
  engine's documented shapes, and the implementations against their ports.
- **Integration tests** (`tests/integration/`): each runtime part against the fakes; the
  composed runtime (`test_runtime.py`); whole sessions from pop to exit
  (`test_end_to_end.py`); the `serve` entry point itself, headless, from a configuration
  directory to the exit code (`test_serve.py`).
- **Interface tests** (`tests/tui/`): every pane and dialog driven with Textual's `Pilot` —
  clicks, keys, layout at both sizes, one SVG artifact per pane.
- **The real engine, optionally**: with `BASALT_BIN` set,
  `test_real_basalt_mock_engine.py` starts the actual `basalt serve --mock-engine` and checks
  the facts, both streams, the control routes and the stop ladder's no-leftovers promise.

No test contacts the horde. The whole suite runs in about a minute and a quarter.

## 9. What is not verified

Stated plainly, because a claim without a run behind it is worth nothing:

- **The live horde.** Everything about `aihorde.net` — the validated-backend treatment, the
  kudos multipliers, the maintenance thresholds — is taken from the horde's source and its
  swagger snapshot, not observed against the service.
- **A real model on a GPU.** The engine was exercised with its mock engine only; a real
  model's load progress, sleep behaviour and throughput were not run.
- **POSIX signals.** The graceful stop path (`SIGTERM` to the process group) and the signal
  exit handlers were written for POSIX but could only be read, not run, on the Windows machine
  this was built on.
- **Windows console close.** The emergency maintenance call is tested with a mock transport;
  an actual window-close event was not provoked.
