# BasaltWorker

BasaltWorker is a local **text-only** bridge between a Basalt inference server and
AI Horde. It requests text jobs, runs them through Basalt's chat or KoboldCpp-raw
generation API, and submits results. The terminal UI is an operator view, not a
remote Horde administration console.

## Current scope

The worker runtime, job translation, model-card derivation, local Basalt config
editing and text job lifecycle are implemented. The Engine pane reports observed
health, model/status, serving slots, load progress and sanitized managed launch
arguments. Managed mode offers launch/stop/restart; attached mode offers
reachable HTTP controls such as model switch/load/unload/sleep/wake, but does not
own or launch/stop the external process. Settings includes credential-validated
first-run setup and editable runtime settings. Worker administration is
local-worker-only: other worker records remain read-only.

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
executable and output/work directories.

The Windows release with editable output limits is `dist\model-card-release\basalt-worker.exe`.
From the repository root in PowerShell, launch it with:

```powershell
& .\dist\model-card-release\basalt-worker.exe
```

Its matching `dist\model-card-release\build-receipt.json` records SHA-256
`cfaf1eaa0d72c016d022d2ab14a4799c53b1f11d2c3515ec9c40ec2c06f1259d`.
For the previous UI audit release,
`dist\ui-audit\source-manifest.json` records SHA-256 hashes for the packaged
application sources and locked build inputs; rebuild if any manifest entry
differs from the current checkout. Before/after native SVG screenshots and the
release evidence, including fresh 80×24 and 200×60 compact Dashboard captures,
are under `tests/artifacts/ui-audit/release/`. The older
`dist\prototype-final` executable is retained unchanged.

### Windows source run

Obtain the current project checkout, install [uv](https://docs.astral.sh/uv/),
then from PowerShell in the project directory run:

```powershell
uv sync
uv run python -m basalt_worker
```

The worker starts once the local engine and Horde are ready. Use the Engine pane
to inspect/manage the engine according to its mode, and Settings to configure
connection and runtime values. With no resolved Horde key, the app opens
Settings; enter the key and select **Validate & save**. Validation checks the
account at the selected Horde URL before saving the credential and installing
it in the current runtime. Then use **Save settings** to persist edited
connection/engine settings. The audited release executable above is the
packaged build identified by its receipt and source manifest.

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
[`docs/engine-management.md`](docs/engine-management.md) for mode-specific
controls and limitations.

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
