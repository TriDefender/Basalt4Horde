# BasaltWorker

BasaltWorker sits on your machine and bridges a local Basalt server to AI Horde.
It asks Horde for **text** jobs, runs them on Basalt, and sends the results back.
The terminal UI is for operating this worker. It is not a Horde admin console.

It does not generate images, and it does not call image or interrogate endpoints.

The wire identity is fixed: `BasaltWorker:0.7.0:jesdga95/basalt`. Do not change it
to look like another bridge.

Live Horde acceptance, GPU execution, and the current Horde validated-backend
allowlist have not been checked from this repository. Treat a first live run as
a trial, and follow the [30-minute runbook](docs/acceptance.md).

## What you need

- Python 3.11 or newer, and [uv](https://docs.astral.sh/uv/)
- A Basalt server that speaks its OpenAI chat API and its KoboldCpp-raw API
- An AI Horde API key if you want live jobs. Never commit a real key.

## Run from source

From the project directory:

```sh
uv sync
uv run python -m basalt_worker
```

Useful checks:

```sh
uv run python -m basalt_worker --help
uv run python -m basalt_worker --version
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
```

The terminal interface and command-line help follow your Windows display language
or Linux session language at startup. Simplified Chinese, English, French and
Russian are included offline. Unsupported or unavailable languages fall back to
English. Restart after changing the system language. For a single-process
preview, set `BASALT_WORKER_UI_LANGUAGE` to `zh`, `en`, `fr` or `ru`; unset it
to restore automatic detection. This does not change prompts, log records,
configuration values or messages sent to Horde.

The worker starts on its own once Basalt can serve and Horde answers. Stopping
it in the UI is what keeps it stopped.

If no Horde key is configured, the app opens Settings. Save any worker settings
you have already edited, enter the key, then choose **Connect to Horde**. That
checks the account at the Horde URL you selected before the key is saved. Use
**Save settings** for connection and engine values.

Use the Engine pane to see health, the loaded model, serving slots, load
progress, and the launch arguments this app actually used (secrets stripped).

- **Managed mode** can launch, stop, and restart the Basalt process.
- **Attached mode** only talks to a Basalt process you already started. It can
  switch, load, unload, sleep, and wake a model. It cannot start or stop that
  process.

Worker admin here is only for workers that belong to this key. Other workers
on the account stay read-only.

Paths, ports, the Horde URL, the worker name, and the Basalt binary are
settings. They are not baked into the source tree. See
[engine configuration](docs/engine-management.md).

## Where settings and keys live

Settings and secrets are outside the repo, in the platform user-config
directory: `settings.toml` and `secrets.toml`. Point
`BASALT_WORKER_CONFIG_DIR` at another directory when you want an isolated copy.

Supported secret names:

| Secret | File key | Environment override |
|---|---|---|
| Horde | `horde_api_key` | `HORDE_API_KEY` |
| Basalt | `basalt_api_key` | `BASALT_API_KEY` |

An environment variable wins when it is set and not empty. A key you inherited
in the shell beats a throwaway key in an isolated `secrets.toml`. `--config-dir`
isolates files, not the environment. Clear those variables before a rehearsal.

Basalt's key can be omitted when the local server does not require one. Do not
commit either file, and do not paste their contents into issues or chats.

## Look at the UI without going online

This uses demo data, writes screenshots, and exits. It does not start the
worker, check a key, or contact Horde.

```powershell
$env:BASALT_WORKER_CONFIG_DIR = Join-Path $env:TEMP "basalt-worker-rehearsal"
Remove-Item Env:HORDE_API_KEY -ErrorAction SilentlyContinue
Remove-Item Env:BASALT_API_KEY -ErrorAction SilentlyContinue
uv run python -m basalt_worker --config-dir $env:BASALT_WORKER_CONFIG_DIR --screenshot (Join-Path $env:TEMP "basalt-worker-shots")
```

Use a fresh directory. This does not prove packaging, GPU inference, or that
Horde will accept the worker.

## Build a local executable (Windows)

From the repository root, in PowerShell. The interpreter must be native Windows
Python, with PyInstaller available to that interpreter:

```powershell
uv sync --group dev
$python = (uv run python -c "import sys; print(sys.executable)")
.\scripts\build.ps1 -Python $python
```

That writes `dist\basalt-worker.exe`, then checks version, help, and an isolated
screenshot run. `-Python`, `-Dist`, and `-Work` choose the interpreter and the
output directories. If you pass `-Dist`, the executable and
`build-receipt.json` are both in that directory.

Check the hash, then start it:

```powershell
Get-FileHash .\dist\basalt-worker.exe -Algorithm SHA256
& .\dist\basalt-worker.exe
```

Compare the hash with `dist\build-receipt.json`.

## Release archives

In GitHub Actions, run **Release** by hand to test and build both archives
without publishing. A tag that matches the project version (for example
`v0.7.0`) runs the same checks and publishes the archives plus `SHA256SUMS`
only after both platforms pass.

- Windows x64 ZIP: `basalt-worker.exe`
- Linux x64 tarball: `basalt-worker`, built on Ubuntu 22.04 (glibc). Extract it
  and run `./basalt-worker`.

Set the Basalt executable and the model and config paths on the machine where
the bridge runs.

## More detail

- [Architecture](docs/architecture.md)
- [Horde text protocol and limitations](docs/horde-protocol.md)
- [Engine configuration and management](docs/engine-management.md)
- [Model card](docs/model-card.md)
- [30-minute live acceptance runbook](docs/acceptance.md)
- [Pane implementation recipe](docs/pane-recipe.md)
- [Frozen Horde Swagger snapshot](docs/horde-swagger.json)

Refresh that snapshot only when you mean to update the contract. `--check`
needs the network. Tests and the other local checks do not.

```sh
uv run python scripts/fetch_swagger.py --help
uv run python scripts/fetch_swagger.py --check
```

Licensing and attribution: [NOTICE](NOTICE).
