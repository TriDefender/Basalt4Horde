# BasaltWorker

BasaltWorker is a local **text-only** bridge between a Basalt inference server and
AI Horde. It requests text jobs, runs them through Basalt's chat or KoboldCpp-raw
generation API, and submits results. The terminal UI is an operator view, not a
remote Horde administration console.

## Current scope

The worker runtime, job translation, model-card derivation, local Basalt config
editing and text job lifecycle are implemented. The Engine status/control pane
and Settings pane are placeholders; do not rely on them to launch, stop, load,
sleep or otherwise manage an engine. There is no first-run wizard or remote
worker management. The program does not manage other workers: records for those
workers are read-only. Configure the actual settings/key file as described below.

Production Horde behavior, GPU execution, and the current deployed Horde
validated-backend allowlist have not been verified. The worker's honest wire
identity is fixed in source as `BasaltWorker:0.7.0:jesdga95/basalt`.

## Requirements and setup

- Python 3.11 or newer and `uv`
- A Basalt server compatible with its OpenAI chat and KoboldCpp-raw APIs
- An AI Horde API key for live work; never put a real key in this repository

```sh
uv sync
uv run python -m basalt_worker --help
uv run python -m basalt_worker --version
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
```

On Windows, once `scripts/build.ps1` and `packaging/basalt-worker.spec` are
present, invoke the build from PowerShell:

```powershell
uv sync --group dev
$python = (uv run python -c "import sys; print(sys.executable)")
.\scripts\build.ps1 -Python $python
```

The script requires native Windows Python with PyInstaller installed, builds
`dist\basalt-worker.exe`, then checks its version/help and isolated screenshot
output. Optional `-Python`, `-Dist`, and `-Work` parameters select the Python
executable and output/work directories. This invocation is conditional on those
packaging files being present; it is not evidence that a native build or
acceptance has completed.

## Configuration and credentials

Settings and secrets live outside the repository in the platform user config
directory (`settings.toml` and `secrets.toml`). `BASALT_WORKER_CONFIG_DIR`
redirects this directory for isolated testing. The supported secret names are
`horde_api_key` and `basalt_api_key`; `HORDE_API_KEY` and `BASALT_API_KEY`
environment variables override the corresponding file values when set and
non-empty. In particular, an inherited `HORDE_API_KEY` takes precedence over a
throwaway key in an isolated `secrets.toml`. Clear inherited key variables
before rehearsing; `--config-dir` isolates files, not environment variables.
Do not commit either file or share its contents. Basalt's key may be absent for
an unauthenticated local server.

### Isolated offline rehearsal

This exercises the demo UI and packaged screenshot path without starting the
worker runtime or contacting the Horde. Use a fresh absolute directory and
explicitly remove inherited credentials first.

```powershell
$env:BASALT_WORKER_CONFIG_DIR = Join-Path $env:TEMP "basalt-worker-rehearsal"
Remove-Item Env:HORDE_API_KEY -ErrorAction SilentlyContinue
Remove-Item Env:BASALT_API_KEY -ErrorAction SilentlyContinue
uv run python -m basalt_worker --config-dir $env:BASALT_WORKER_CONFIG_DIR --screenshot (Join-Path $env:TEMP "basalt-worker-shots")
```

The CLI screenshot mode uses demo state and exits; it does not verify live
credentials, native packaging, GPU inference, or Horde acceptance. For a live
run, deliberately configure a real key only after reviewing the separate
30-minute runbook.

The Horde URL, worker name, engine mode/binary/URL/config and model directories
are settings rather than machine-specific paths. Read
[`docs/engine-management.md`](docs/engine-management.md) for what is currently
usable and what remains a placeholder.

## Documents

- [Architecture](docs/architecture.md)
- [Horde text protocol and limitations](docs/horde-protocol.md)
- [Engine configuration and management](docs/engine-management.md)
- [Model card](docs/model-card.md)
- [30-minute live acceptance runbook](docs/acceptance.md)
- [Pane implementation recipe](docs/pane-recipe.md)
- [Frozen Horde Swagger snapshot](docs/horde-swagger.json)

Refresh/check the API snapshot only when intentionally updating the contract:

```sh
uv run python scripts/fetch_swagger.py --help
uv run python scripts/fetch_swagger.py --check
```

`--check` requires network access; the tests and other checks are offline.
See [NOTICE](NOTICE) for attribution and licensing notes.
