# First live run: 30-minute acceptance

Run this checklist when bringing a BasaltWorker instance onto live AI Horde for
the first time. It uses a real Horde key and may accept real text jobs — never
paste the key into the repository, a screenshot, chat, or logs.

## Isolated rehearsal (offline)

To rehearse the UI without touching the default user config or starting the
worker, create a fresh absolute config directory and clear inherited credentials
in the same shell first. `BASALT_WORKER_CONFIG_DIR` isolates settings and secret
files; `--config-dir` sets that same override. Neither mechanism masks
environment variables: a non-empty `HORDE_API_KEY` or `BASALT_API_KEY` takes
precedence over the matching key in `secrets.toml`.

```powershell
$env:BASALT_WORKER_CONFIG_DIR = Join-Path $env:TEMP "basalt-worker-rehearsal"
Remove-Item Env:HORDE_API_KEY -ErrorAction SilentlyContinue
Remove-Item Env:BASALT_API_KEY -ErrorAction SilentlyContinue
uv run python -m basalt_worker --config-dir $env:BASALT_WORKER_CONFIG_DIR --screenshot (Join-Path $env:TEMP "basalt-worker-shots")
```

Screenshot mode renders demo state and exits without making API calls.

## Before starting (minutes 0–10)

1. Use a supported Python and install the locked environment with `uv sync`.
2. Put `horde_api_key` in the user config directory's `secrets.toml`, or set
   `HORDE_API_KEY` in the process environment. Do not use a committed fixture.
   The optional Basalt key is `basalt_api_key` / `BASALT_API_KEY`.
3. Start and verify Basalt independently. Confirm its local URL, loaded model,
   context and serving concurrency using Basalt's own supported interface.
4. Configure the worker with Settings (Horde URL and worker name) and the
   Engine pane (mode, engine URL; managed binary/config as needed). The Engine
   pane displays observed model/status and serving slots; in managed mode it
   offers launch/stop/restart, while attached mode cannot launch or stop the
   external process. The Model card pane shows the resulting advertised values.
5. Check that the configured local worker is the only one you intend to operate.
   Other records for the account are read-only. The local configured worker can
   accept jobs as soon as the engine and Horde are ready.

If the Horde key is missing, the app opens Settings. Enter the key and choose
**Connect to Horde**; the app checks the account at the selected Horde URL before
persisting it, then installs it in the runtime and arms the worker to start when
ready. Press **Save settings** separately to persist edited URL, worker and
engine settings. If no key prompt appears, check whether a secrets file or non-empty
`HORDE_API_KEY` already supplied one.

## Observe (minutes 10–20)

From the repository root in PowerShell, run
`& .\dist\basalt-worker.exe` after a default build (or use
`uv run python -m basalt_worker` from the source checkout). Observe the
Dashboard, Jobs and Log panes. Verify the configured engine is ready and the
worker's advertised model/context/threads make sense before allowing it to run.
If these are wrong, stop the worker, correct Settings or the engine config, and
refresh/recheck before allowing work.

The pop loop asks for text work only, and issues no more than one pop per poll
interval while a runner is available. An empty pop is normal. Record skipped
counts and reasons from the application: `models` generally means no current
request matches the advertised name; context/length skips indicate an
advertisement mismatch; `bridge_version` indicates the service may not recognize
the fixed validated-backend identity. Do not treat an empty queue as a fault.

## Check live record and stop (minutes 20–30)

Using the Horde website's worker view (for example, `aihorde.net/workers`),
locate only the worker created for this configured name/key. Confirm online
status, model name, threads and maintenance state agree with the local view.
Do not edit or delete other workers.

If a job arrives, verify it completes and appears in the local Jobs pane. Compare
the reward and account/worker values shown by the Horde, not an assumed target
rate. Unknown model names may receive lower uptime credit, and an unrecognized
validated-backend identity may reduce classic-job kudos or eligibility.

Stop the worker from the UI before exiting. Confirm jobs drain, the worker enters
maintenance, and the website reflects the resulting state. Avoid force-killing
while jobs are active.

## Acceptance record

Record date, app version, Basalt version/model, GPU/driver, whether a real job
was served, observed Horde worker state, skipped reasons, and any faults. Do not
record prompts, API keys, or private user data. Treat this first run as failed
if the remote worker identity is unexpected, the declared capability differs
from the engine, jobs are abandoned, or shutdown cannot be confirmed. Escalate
with redacted logs and keep the worker stopped until understood.
