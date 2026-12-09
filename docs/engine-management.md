# Engine configuration and engine-management status

Reference for engine configuration and the implemented Engine pane. The pane
shows observed engine health, version, model list and selected model status,
serving-slot records (or aggregate serving count), load progress, recent engine
log lines, and a sanitized managed launch command. Managed mode exposes
launch/stop/restart; attached mode exposes HTTP controls against the configured
URL but cannot own, launch or stop the external process. The UI contract has
focused fake-supervisor tests; live GPU/model behavior remains unverified.

## Contents

1. [The two modes: managed and attached](#1-the-two-modes)
2. [Managed launch: the command line and the key](#2-managed-launch)
3. [The stop ladder](#3-the-stop-ladder)
4. [Supervision: alerts, restarts, back-off](#4-supervision)
5. [Engine facts and states](#5-engine-facts-and-states)
6. [Sleep and wake](#6-sleep-and-wake)
7. [The engine actions](#7-the-engine-actions)
8. [The config editor](#8-the-config-editor)
9. [`max-running` versus the advertised `threads`](#9-max-running-versus-threads)
10. [The vision probe policy](#10-the-vision-probe-policy)
11. [The optional real-engine test](#11-the-optional-real-engine-test)

---

## 1. The two modes

`engine.mode` in `basalt_worker/config/settings.py` → `EngineSettings` (default
`"attached"`).

| | Managed | Attached |
|---|---|---|
| Who owns the process | the bridge (`EngineManager`, `adapters/basalt_process.py`) | the user |
| Launch / Stop / Restart actions | available (`EngineSupervisor.action`) | refused with *"attached mode: the bridge does not own the engine process"* (`_ATTACHED_REFUSAL`, `engine/engine_supervisor.py`) |
| Auto-restart on death | yes, when `engine.auto_restart` is on | n/a |
| Engine output lines | piped to the bus and kept (bounded) | none |
| Load / Unload / Sleep / Wake | yes (HTTP control routes) | yes (same HTTP routes) |

Both modes keep the engine facts fresh the same way (`EngineWatch`,
`adapters/engine_facts.py`); the mode only decides whether the bridge also *owns* the
process (`managed` flag, copied into `EngineFacts.managed`).

## 2. Managed launch

The command line is built by `build_launch_plan` (`adapters/basalt_process.py`) from the
settings:

```text
<basalt binary> serve --config <engine.active_config>
              [--python <engine.python>]          # only when the setting is non-empty
              [--port <port>]                     # only when the URL's port ≠ 8080 (DEFAULT_PORT)
              --more-samplers on                  # always: the horde sends these samplers
              [--api-key-file <workdir>/basalt-api-key]
```

Environment given to the child: `PYTHONUNBUFFERED=1`, `PYTHONIOENCODING=utf-8`
(`LaunchPlan.env`). On Windows the child gets `CREATE_NEW_PROCESS_GROUP`; on POSIX
`start_new_session` (`spawn_subprocess`) — that is what makes the group-wide stop signals
of §3 possible.

What `basalt serve` itself does (verified live against the Basalt fork's binary): it is a
**launcher** — it runs the Python server over the binary, enters the engine's install
directory, and picks the interpreter itself when `--python` is absent (the venv inside the
source tree, else `python` on PATH). `--mock-engine` **cannot** be combined with `--config`.

**The API key** (rule G2):

- It comes from `basalt_api_key` in `secrets.toml` or the `BASALT_API_KEY` environment
  variable (`resolve_basalt_key`, `config/store.py`); whoever composes the runtime passes
  it to `EngineSupervisor` as `basalt_key`.
- `EngineManager.start` writes it to `<workdir>/basalt-api-key` (`KEY_FILE_NAME`) — UTF-8,
  no trailing newline, mode 0o600 where the OS honours it. The workdir is
  `config_dir() / "engine"` by default (`engine_supervisor.py`; `config/paths.py`).
- The key file lives only as long as the engine: deleted on stop, on spawn failure, and a
  stale file from a crashed predecessor is removed at the next start (`EngineManager.start`).
- The key value never appears in the launch plan, its repr, or any log line
  (`LaunchPlan` docstring); it reaches the engine only via the file.

**What the user must configure** (all in `EngineSettings`; alerts come from
`EngineSupervisor._launch`):

| Setting | Meaning | If missing |
|---|---|---|
| `binary` | path to the basalt executable; or leave empty to find `basalt.exe`/`basalt` on `PATH` (`find_binary`) | error alert *"Basalt binary not found"* (`engine-binary`) |
| `active_config` | an existing Basalt config file (§8) | error alert *"No engine config selected"* (`engine-config`) |
| `python` | interpreter for the launcher (optional) | the launcher picks its own |
| `url` | the engine URL (default `http://127.0.0.1:8080`); its port decides the `--port` flag | n/a (default) |
| `basalt_api_key` (secrets, not `EngineSettings`) | the engine's own API key | error alert *"No engine API key"* (`engine-key`); no launch |

Other `EngineSettings` fields: `mode`, `config_dirs` / `model_dirs` (for the config and
weights scanners, §8), `more_samplers` (default `true`), `auto_restart` (default `true`),
`start_timeout_s` (default 900, minimum 10 — how long a launched engine may take to answer
ready, §4). A launch that fails at spawn time raises `ProcessError`, surfaced as
the error alert *"Engine launch failed"* (`engine-launch`).

## 3. The stop ladder

`EngineManager.stop` (`adapters/basalt_process.py`), always in this order:

| Step | What happens | Budget |
|---|---|---|
| 1. graceful | Windows: `CTRL_BREAK_EVENT` to the child; POSIX: `SIGTERM` to the whole process group (`SubprocessHandle.graceful`) | `graceful_timeout`, default **20 s** (`EngineManager.__init__`) |
| 2. terminate | `terminate()` on the child process | **3 s** (`ESCALATION_WAIT`) |
| 3. kill | `kill()` on the child process | **3 s** (`ESCALATION_WAIT`) |
| 4. port poll | TCP-connect to `127.0.0.1:<port>` until it refuses, so a follow-up start never fights a lingering listener | at most **10 s**, 0.25 s per poll (`PORT_POLL_BUDGET` / `PORT_POLL_INTERVAL`) |
| 5. cleanup | delete the key file, forget the handle | — |

Honest Windows note (**verified live** with `basalt serve --mock-engine`): step 1 on
Windows sends `CTRL_BREAK_EVENT`, which ends the launcher at once (exit code `0xC000013A`).
That is quick and orphan-free — Basalt puts every child in a kill-on-close job, so the
server and engine die with the launcher — but it is **not a clean shutdown**: Basalt
installs no Ctrl-Break handler. On POSIX, step 1 is `SIGTERM` to the process group, which
Basalt handles cleanly; **that path could not be run on this machine and is unverified.**

The no-leftovers claim is what the real-engine test pins: after both the normal ladder and
a forced stop (graceful step disabled) no process of the launcher's tree, no port and no
key file remain (see §11).

## 4. Supervision

`EngineSupervisor` (`engine/engine_supervisor.py`) loops every **2 s**
(`_INTERVAL_S`): refresh facts, drain engine output, supervise.

- **Facts refresh**: an `EngineWatch` re-gathers the engine's facts every interval
  (§5) and publishes an `EngineEvent` only on change (`adapters/engine_facts.py`).
- **Output pump**: the owned engine's merged stdout/stderr lines go into a bounded buffer
  (last 500 lines, `_OUTPUT_LINES`) and onto the bus as debug lines prefixed `[engine]`
  (`_pump`). The subprocess-side queue holds at most 5000 lines and drops its oldest
  (`LOG_BUFFER_LINES`, `basalt_process.py`).
- **Unreachable alert**: when the engine state is `down` for **30 s**
  (`_UNREACHABLE_AFTER_S`) the warning alert *"Engine unreachable"* (`engine-down`) fires,
  once per down episode, in both modes. In managed mode with auto-restart, a 30-s down
  episode with a *running* process counts as dead: the process is stopped and a restart is
  scheduled (`_watch_down`).
- **Start timeout**: a launched engine that is still not `ready` after
  `engine.start_timeout_s` (default **900 s**) raises one warning alert *"Engine did not
  become ready"* (`engine-start-timeout`) per launch (`_watch_start_timeout`). It is what
  tells a hung start from a long model load: an engine that is alive but never answers is
  neither `down` (the unreachable alert needs that) nor exited (the restart policy).
- **Auto-restart policy** (`_watch_death`, `_schedule_restart`): on a crash, restart with a
  doubling back-off — **10 s**, then 20 s, 40 s … capped at **300 s**
  (`_RESTART_BASE_S`, `_RESTART_MAX_DELAY_S`). Budget: at most **3 restarts per rolling
  60 minutes** (`_RESTART_BUDGET`, `_RESTART_WINDOW_S`). When the budget is spent, one
  error alert *"Engine restarts given up"* (`engine-restart-given-up`) fires and no
  further restart is scheduled until the user runs Launch or Restart explicitly (which
  also resets the bookkeeping, `_reset_restart_bookkeeping`). A user-requested stop never
  triggers a restart (`_user_stopped`). With auto-restart off, a death produces one
  warning alert *"Engine exited"* (`engine-exited`).
- **How to turn it off**: set `engine.auto_restart = false` in the settings.

## 5. Engine facts and states

One gather (`gather_facts`, `adapters/engine_facts.py`) folds these endpoints:

| Endpoint | Read for |
|---|---|
| `GET /health` (no auth header) | reachability; a `{"status": "starting", "percent": …}` body means the engine is still booting |
| `GET /api/extra/version` | the Basalt fingerprint: `result == "KoboldCpp"` **and** a version string containing `basalt` → `is_basalt` |
| `GET /v1/models` | model rows; the `loaded` row (else the first) gives `model_id`, `meta.n_ctx` (fallback: `health.max_context`), and `architecture.input_modalities` |
| `GET /v1/status` | `loaded`, `loading`, `asleep`, `external_sleep`, `load.percent`, `structured_output.constrained_decoding`, `concurrency.serving`, `vision.enabled` |

Optional extras: `GET /props`, `GET /slots`, `GET /api/logs`, `POST /tokenize`
(`adapters/basalt_client.py`) — used by callers, not by the facts gather.

**States** (`ENGINE_STATES` in `engine_facts.py`, classified by `state_of`, first match
wins):

| State | Meaning |
|---|---|
| `unknown` | before the first refresh |
| `down` | `/health` not answerable |
| `starting` | reachable and loading, but not yet identifiable as Basalt |
| `error` | reachable but not Basalt (something else answers on that URL) |
| `asleep` | Basalt reports `asleep` (idle sleep; the next request wakes it) |
| `loading` | loading, or no model loaded |
| `ready` | Basalt, model loaded, awake |

**When the worker may pop** — the readiness table (`readiness` in
`engine/card_builder.py`; the pop body is only built when it passes):

| Condition | Pop? | Reason shown |
|---|---|---|
| engine unreachable | no | `engine unreachable` |
| `external_sleep` (explicit sleep) | no | `the engine sleeps until /wake (an external GPU owner holds it)` |
| state `starting` | no | `the engine is starting` |
| state `error` | no | `the engine at this URL is not Basalt` |
| state `loading` | no | `a model is loading` |
| no model loaded | no | `no model loaded` |
| no model name advertised | no | `no model name advertised` |
| otherwise — including idle-sleep `asleep` | **yes** | (empty; the next request wakes the engine in seconds) |

## 6. Sleep and wake

Basalt sleeps two ways (**verified live**):

1. **Idle sleep** — the engine dozes between requests; `asleep` is true, the state is
   `asleep`, and the **next request wakes the model in seconds**. The worker keeps
   popping through idle sleep (§5).
2. **Explicit sleep** — after `POST /sleep`: `/v1/status` reports `external_sleep`,
   inference and `/load` answer **503** until `POST /wake`. The worker stops popping while
   `external_sleep` is set (`card_builder.readiness`).

Control routes (`BasaltClient.sleep` / `wake`, `adapters/basalt_client.py`):
`POST /sleep` and `POST /wake`, both with an **empty JSON object** `{}` and a JSON
`Content-Type` header. A 501 means the engine does not support the route (a mock engine,
for instance) — **verified live**: `/sleep` on `--mock-engine` answers 501 while `/wake`
is idempotent on an awake engine.

Every user-facing message the actions can produce comes from the error translation table
`_map_basalt_error` (`engine/engine_supervisor.py`), which turns a classified
`BasaltError` into an `EngineError`:

| Engine answer | User-facing message |
|---|---|
| no answer / transport failure (status 0) | `the engine is unreachable` |
| `501` | `not supported by this engine` |
| `409` (busy) | `the engine is busy; try again` |
| `401` / `403` (auth) | `wrong engine API key` |
| `503` (starting or external sleep) | `the engine is not ready (starting, or asleep until /wake)` |
| overflow refusal | `the engine refused the request (overflow)` |
| anything else | `the engine answered <status> (<kind>)` |

A successful control action refreshes the engine facts immediately so the UI follows
(`EngineSupervisor._control`).

## 7. The engine actions

`ENGINE_ACTIONS` (`engine/ports.py`): `launch`, `stop`, `restart`, `switch_model`,
`load`, `unload`, `sleep`, `wake`. Served by `EngineSupervisor.action`:

| Action | Managed mode | Attached mode |
|---|---|---|
| `launch` | spawns the engine per §2; reports `running` if already up | refused (`EngineError`) |
| `stop` | runs the §3 ladder; a no-op answer when nothing runs | refused |
| `restart` | stop, then launch fresh | refused |
| `switch_model` / `load` | `POST /v1/load` with `{"model": <payload>}` (or `{}` for the default) | same HTTP call |
| `unload` | `POST /v1/unload` | same |
| `sleep` | `POST /sleep` | same |
| `wake` | `POST /wake` | same |

Coordination on the worker side (`WorkerSupervisor.engine_action`,
`engine/supervisor.py`): a managed `restart` or `stop` while the worker is online first
pauses the worker (drained, no maintenance flag), and after a restart the worker resumes
automatically once the engine reports `ready` (`_resume_when_ready`, `_take_resume_task`).

## 8. The config editor

`adapters/basalt_config.py` reads, validates, edits and saves Basalt config files.

**The v2 document shape** (one JSON object; `CONFIG_VERSION = 2`):

```jsonc
{
  "version": 2,
  "server":   { "port": 8080, "more-samplers": "on", "tokenizer": "PATH", "image-dir": "DIR", ... },
  "engine":   { "max-context": 8192, "max-running": 4, ... },   // model-option defaults
  "models":   [ { "model": "FILE.basalt", "alias": "name", "vision": "dynamic", ... } ]
}
```

Keys are Basalt command-line flag names **without leading dashes**; switches are `true`;
model options may live on an entry or in the `engine` block (the entry wins,
`BasaltConfig.effective`). `model` / `alias` exist only on entries (`ENTRY_ONLY_KEYS`);
the catalogue of known keys is `SERVER_KEYS` / `MODEL_OPTION_KEYS` in the same file.
Basalt resolves `model`, `tokenizer` and `image-dir` **relative to the config file**
(`CONFIG_RELATIVE_KEYS`).

**Error versus warning** (`validate`): the bridge enforces only safety rules as
`"error"` — an api-key-shaped key anywhere, and a `models` list that is missing, not a
list, empty, or contains non-object entries or entries without a non-empty string
`model`. Everything else is a **`"warning"`**, because Basalt itself is the final judge at
start-up and its own message is shown verbatim elsewhere: unknown key names (well-formed
future flags are tolerated silently — `_plausible_engine_flag`; CLI-only names
`config`, `engine-bin`, `api-key`, `api-key-file`, `totals-reset` are never config keys,
and a key containing `_` never is), a missing or non-2 `version`, values outside
documented ranges (`port` 1..65535, `max-running` 1..64, `vision` `off`/`dynamic`/`cpu`/int,
bools, `more-samplers` `on`/`off`, `max-context` positive), and a weights file that does
not exist (paths resolved relative to the config file; `~`-paths are not checked).

**The API-key rule**: a key whose a-z letters (lower-cased) start with `apikey` —
`api-key`, `APIKey`, `api_key`, `api-key-file` all match (`looks_like_api_key`, which
mirrors Basalt's own loader rule) — is an **error** with the message *"api-key cannot be
in a config file; pass --api-key on the command line"*. The key belongs on the command
line only (§2).

**Saving** (`save`):

- **Atomic**: written to a temp file in the target's directory, flushed, then
  `os.replace`; an existing file keeps its permission bits (`_atomic_write`).
- **Backups**: the previous content is copied to `<stem>.json.bak-YYYYMMDD-HHMMSS` next to
  the target (collisions get `-1`, `-2`…); at most **5** backups are kept
  (`BACKUP_KEEP = 5`), the oldest rotated away (`_backup`).
- **External-edit guard**: the sha256 of the file at load time (`BasaltConfig.loaded_hash`)
  is compared before every in-place save; a mismatch raises `ConfigConflictError` and
  **nothing is written** — reload, or save to another file. The hash is refreshed after a
  successful save.

**Save As** (`save(config, other_path)`): no conflict check (the user chose the target);
the document is re-based on a copy so a failed write changes nothing, `config.path`
becomes the new file, and later plain saves go there. **Re-based paths**: because Basalt
resolves `model`, `tokenizer` and `image-dir` relative to the config file, those values
(string or list) are rewritten so they keep pointing at the same files from the new
directory (`_rebased`, `_rebase_field`); absolute and `~`-paths are left alone.

**Model paths** (`relative_model_path`): a file under the config's directory tree is
stored as a POSIX-style relative path; anything else (including a `..`-escaping relative
path) becomes an absolute string. Helpers: `add_model`, `set_model_file`, `remove_model`,
`set_entry_value`, `set_server_value` (refuses to replace a non-object `server` section).
Scanners for the UI: `discover_configs` (the `*.json` files in `engine.config_dirs`,
sorted by name, recursive optional) and `scan_weights` (`*.basalt` files in
`engine.model_dirs` with size and mtime, recursive by default).

## 9. `max-running` versus the advertised `threads`

Two different numbers:

- **`max-running`** is a Basalt config option (a model entry, or the `engine` block as a
  default) telling the engine how many requests to serve in parallel. The bridge only
  validates its shape when editing configs (`RUNNING_MAX = 64`, warning outside 1..64);
  Basalt decides what it really means.
- **`threads`** on the horde pop is the bridge's own advertisement and comes **only from
  the engine's runtime report**: `concurrency.serving` in `GET /v1/status`
  (`_apply_status`, `adapters/engine_facts.py`), clamped to 1..50 for the horde
  (`core/model_card.py`). When the engine reports no slot count, the card advertises 1
  with the note *"engine reports no slot count; using 1"*.

The card never reads the config file for this: the gather function accepts a
`config_max_running` argument, but the frozen `EngineFacts` contract has no field for it
(`engine_facts.gather_facts` docstring).

## 10. The vision probe policy

`adapters/engine_facts.py`, `EngineWatch`:

- The probe runs only when the loaded model's architecture claims `"image"` in
  `input_modalities`, a model is loaded, and probing is on (`gather_facts`).
- The probe is **one tiny chat completion** on the user's engine: a user message with the
  text *"Reply with one word."* and a 1×1 transparent PNG as a `data:image/png;base64`
  URL, `max_tokens: 8`, `temperature: 0` (`_probe_vision`, `VISION_PROBE_PNG`).
- Verdicts: `True` (image accepted), `False` (refused), `None` (skipped or inconclusive).
  Inconclusive means the failure says nothing about images — `auth`, `busy`, `starting`,
  `transport`, or any status ≥ 500 (`_INCONCLUSIVE_KINDS`); those are retried with a
  back-off of **5 s, 15 s, 30 s, then 60 s repeating** (`PROBE_BACKOFF_S`).
- A conclusive verdict is held **per model** until the model changes, the engine goes
  down, or `reset_probe` is called. Probes are serialised by a lock so overlapping
  gathers never double-probe.
- Effect on the card: vision is advertised only when the probe did **not** refuse it (see
  `docs/model-card.md`). When the engine claims image input but the probe refused, the
  warning alert *"Vision probe refused"* (`vision-probe`) fires once per episode
  (`WorkerSupervisor._check_vision_alert`).

## 11. The optional real-engine test

`tests/integration/test_real_basalt_mock_engine.py` runs a **real Basalt binary** with
`basalt serve --mock-engine` — no GPU, no model. It is **skipped unless `BASALT_BIN`**
names the executable; `BASALT_PYTHON` optionally names the interpreter for the launcher
(without it the launcher's own default applies). Nothing here contacts the horde.

```text
set BASALT_BIN=<path to basalt executable>          # required; omit BASALT_PYTHON to use the launcher default
uv run pytest tests/integration/test_real_basalt_mock_engine.py
```

The mock engine cannot be combined with `--config`, so the test hand-builds its launch
plan instead of going through the supervisor's config launch (module docstring). Startup
timeout: 120 s per engine (`STARTUP_TIMEOUT_S`). It uses an obviously fake key
(`fake-real-engine-key-0000`).

What it proves (**all verified live**):

- The facts gather reads the **real** `/health`, `/api/extra/version`, `/v1/models` and
  `/v1/status` shapes: state `ready`, `is_basalt`, a model id, an `n_ctx`,
  `concurrency ≥ 1`, `external_sleep` false; the text-only mock model is not probed.
- Both stream paths through the real server: `POST /v1/chat/completions` and
  `POST /api/extra/generate/stream`.
- The control routes' real answers: `/wake` idempotent on an awake engine, `/sleep` →
  **501** on a mock engine, a wrong key → **401**.
- An attached `EngineSupervisor` follows the real engine to `ready`, translates the 501
  into *"not supported by this engine"*, and answers `wake` with `{"status": "awake"}`.
- The **stop ladder leaves nothing behind**: after the normal ladder, and after a forced
  stop (graceful step unavailable), no process of the launcher's tree, no listening port
  and no key file remain — because Basalt puts every child in a kill-on-close job.

What it cannot prove here: the POSIX `SIGTERM` graceful path (§3, unverified) and any
behaviour of a real model run.
