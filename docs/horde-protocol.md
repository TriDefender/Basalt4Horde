# The AI-Horde text protocol: reference and verification limits

Reference for the owner who has to diagnose the worker's side of the AI-Horde text API.
Every rule states where it lives in the code. Anything that is a property of the horde
rather than of this worker is marked **"as of the swagger snapshot in docs/"** — that is
what the snapshot in `docs/horde-swagger.json` (AI Horde API 2.6) states; behaviour of the
live `aihorde.net` service is not verified here.

This is a protocol reference, not a claim that every endpoint is exposed in the
UI. Settings validates a missing Horde credential against the selected URL
before saving it; worker administration remains limited to the configured
local worker, and other worker records are read-only.

All endpoint paths below are prefixed by the configured horde URL
(`horde.url`, default `https://aihorde.net`, `basalt_worker/config/settings.py` →
`HordeSettings`). The client prefixes `/api/v2` (`_API` in `basalt_worker/adapters/horde_client.py`).

## Contents

1. [Endpoints: what this worker calls and never calls](#1-endpoints)
2. [Identity and headers](#2-identity-and-headers)
3. [The pop](#3-the-pop)
4. [Pop failures](#4-pop-failures)
5. [Jobs: prompt and chat, deadlines, cuts](#5-jobs)
6. [Progress streaming](#6-progress-streaming)
7. [Submission](#7-submission)
8. [Why a popped job is never left unanswered](#8-never-unanswered)
9. [Worker administration](#9-worker-administration)
10. [Monitors: what is polled and how often](#10-monitors)

---

## 1. Endpoints

The worker is a **text worker only**. The image endpoints are out of scope by design
(rule G1, `AGENTS.md`): it never calls `POST /v2/generate/pop` or `POST /v2/generate/submit`
(the image pair), never `/v2/interrogate/*`, and never sends an image-worker field.

What it does call — every call is made by one method of `HordeClient`
(`basalt_worker/adapters/horde_client.py`):

| Method and path | Purpose | Client method | Called from |
|---|---|---|---|
| `POST /api/v2/generate/text/pop` | ask for a text job | `pop` | `WorkerSupervisor._pop` (`engine/supervisor.py`) |
| `POST /api/v2/generate/text/submit` | hand in a finished, faulted or cancelled job | `submit` | `engine/submit.py` → `job_prompt.py` / `job_chat.py` |
| `POST /api/v2/generate/text/progress` | stream chat deltas while generating | `progress` | `job_chat.py` |
| `GET /api/v2/workers/mine` | find this worker's own record | `workers_mine` | `engine/monitors.py` |
| `GET /api/v2/workers/{id}` and `/name/{name}` | look a worker up by id or name | `worker_get` | `engine/supervisor.py` |
| `PUT /api/v2/workers/{id}` | maintenance flag, note, name, team | `worker_modify` | `engine/supervisor.py` |
| `DELETE /api/v2/workers/{id}` | delete the worker and its statistics | `worker_delete` | `engine/supervisor.py` |
| `GET /api/v2/workers/messages` | moderator messages | `worker_messages` | `engine/monitors.py` |
| `GET /api/v2/find_user` | the owner account (its `trusted` flag drives a chat deadline) | `find_user` | `engine/monitors.py` |
| `GET /api/v2/status/performance` | horde-wide counters | `performance` | `engine/monitors.py` |
| `GET /api/v2/status/modes` | maintenance/invite/raid switches | `modes` | `engine/monitors.py` |
| `GET /api/v2/status/news` | horde news | `news` | `engine/monitors.py` |
| `GET /api/v2/status/models?type=text` | the horde's model reference (known names) | `models` | `engine/monitors.py` |
| `GET /api/v2/status/heartbeat` | reachability probe (2xx → `True`) | `heartbeat` | no runtime caller yet; exercised by tests |

`worker_messages` narrows with `validity` (default `"active"`), `page`, and optionally
`worker_id` (`horde_client.worker_messages`).

One `HordeClient` instance serves one worker; it sends the identity headers below on every
request and wraps timeouts and transport failures into a `HordeError` with status `0`
(`horde_client._unreachable`). The default request timeout is 40 s
(`HordeClient.__init__`, `timeout=40.0`).

## 2. Identity and headers

Every request carries four headers, built once in `HordeClient.__init__`:

```text
apikey:        <the owner's horde API key>          # from secrets.toml or HORDE_API_KEY; never in settings or docs
Client-Agent:  BasaltWorker:0.7.0:jesdga95/basalt   # the literal BRIDGE_AGENT
User-Agent:    BasaltWorker/0.7.0                   # USER_AGENT
Content-Type:  application/json
```

- The `Client-Agent` literal lives in `basalt_worker/constants.py`:
  `BRIDGE_AGENT = "BasaltWorker:0.7.0:jesdga95/basalt"`. It is the value as written —
  three colon-separated parts, `name:version:website`, per the snapshot's field
  description ("The worker name, version and website"). It has **no leading "v"** on the
  version because the horde's own examples carry the version bare: the snapshot's
  `bridge_agent` default is `unknown:0:unknown` and its example is
  `AI Horde Worker reGen:4.1.0:https://...`. The literal is hard-coded: `constants.py` is
  a frozen file and the settings model deliberately has no field for identity
  (`basalt_worker/config/settings.py` module docstring: "Identity is deliberately absent:
  no field may change the bridge agent"). No code path alters it (rule G3).
- What the horde does with an unknown `bridge_agent`: the snapshot says the *request* side
  defaults `validated_backends` to `true` — "only inference backends that are validated by
  the AI Horde devs will serve this request" (`GenerationInputKobold` in the snapshot).
  What qualifies a bridge agent as validated, and any kudos price of an unknown one, is
  **not stated in the snapshot** and is unverified against the live horde.

## 3. The pop

One pop = `POST /api/v2/generate/text/pop`. The body is assembled by exactly one function,
`build_pop_body` in `basalt_worker/core/pop.py`, and only from the model card (never from
engine facts directly) — `ValueError` if the card is not ready. The body contains these
keys; `max_context_length` is omitted when engine context is unknown:

```jsonc
{
  "name": "<worker name>",                  // settings.worker.name
  "models": ["<advertised model name>"],    // card field "models"
  "max_length": 512,                        // configured card value 1..16384, or automatic default
  "max_context_length": 4096,               // engine n_ctx exactly; omitted when unknown
  "threads": 1,                             // card field, clamped 1..50
  "prompt_jobs": true,                      // card field (user setting)
  "priority_usernames": [],                 // card field (user setting)
  "softprompts": [],                        // always empty; the bridge serves none
  "amount": 1,                              // always exactly 1
  "bridge_agent": "BasaltWorker:0.7.0:jesdga95/basalt",
  // the four keys below appear only when the card advertises chat_jobs:
  "chat_jobs": true,
  "chat_features": ["seed", "..."],         // card.features(), sorted
  "chat_limits": {"max_context_length": ..., "max_length": ...},  // context key omitted when unknown
                                                               // + "tools_max_temperature" when set
  "model_id": "<the advertised model name>",
  "image_transports": ["url", "base64", "messages_url"]  // only when the card advertises vision
}
```

`max_length` is never raised to 16: configured values from 1 through 16384 are advertised
and used as the prompt/chat output cap. With no configured value, the default is half the
engine context, floored and bounded to 1..16384; if context is unknown, 8192 is used only
to derive that default (4096), not advertised as context. The checked-in pop schema declares
these limit fields as integers without a protocol minimum.

Notes:

- `amount: 1` is hard-coded (`core/pop.py`): the worker never batch-pops.
- `extra_slow_worker` is never sent — the horde does not parse it on the text pop endpoint
  (`core/pop.py` module docstring).
- **Exactly one pop per interval whatever the thread count**: the pop loop in
  `basalt_worker/engine/pool.py` is a single asyncio loop that pops only when a runner slot
  is free (`busy < capacity`) and enforces at least one `interval` between pops
  (`last_pop_at`, measured with the monotonic clock; `Pool.run`). `threads` only sizes the
  runner pool — up to `card.threads` jobs run concurrently (`WorkerSupervisor.start_worker`,
  `engine/supervisor.py`). The interval is `horde.poll_interval_s` (default 1.0 s,
  minimum 1.0, `settings.py` → `HordeSettings`).
- The snapshot refuses the pop with `ChatDeclarationInvalid` (400) when `chat_jobs` is set
  without `chat_limits` or `model_id`, `model_id` is not one of `models`,
  `chat_limits.tools_max_temperature` is negative or not a number, or `prompt_jobs` is
  false without `chat_jobs` (pop endpoint description). `build_pop_body` keeps these keys
  consistent by construction.

The worker reads a pop response as follows (`HordeClient.pop` → `PopResult`):

- a body without a truthy `id` means "no job now";
- `skipped` — skip counters (see below);
- `messages` — horde messages addressed to the worker;
- otherwise the job itself, a `GenerationPayloadKobold` as of the swagger snapshot in docs/:
  `id` (UUID), `payload` (the Kobold-style payload: `prompt` + generation params, or
  `messages` for a chat job), `model`, `ttl`, `skipped`, `softprompt`, `ids`,
  `extra_source_images` (image-side; unused here). The snapshot's pop description says a
  chat job's response carries `chat: true` and a payload with `messages` in place of a
  prompt, referring to a `GenerationPayloadChat` model that the snapshot itself does not
  define.

Skip counters (`skipped` object), as of the swagger snapshot in docs/
(`NoValidRequestFound` + its Kobold extension): `worker_id`, `performance`, `nsfw`,
`blacklist`, `untrusted`, `models`, `bridge_version`, `kudos`, and the text-specific
`max_context_length`, `max_length`, `matching_softprompt`. Each counts how many waiting
requests the horde skipped for that reason. The worker accumulates them per session
(`WorkerSupervisor._skipped`) and publishes a `skipped` job event whenever a pop returns
any (`engine/supervisor.py` `_pop`). The **idle alert** — one warning when the worker has
been online for 10 minutes without a single job (`_IDLE_ALERT_S = 600.0`) — lists the top
three accumulated skip reasons (`_check_idle` in the same file).

## 4. Pop failures

All horde failures surface as `HordeError(status, rc, message)` (`horde_client.py`).
Classification of a failed pop lives in `WorkerSupervisor._on_pop_error`
(`engine/supervisor.py`):

| Status / rc | Meaning | Worker reaction | Worker state afterwards |
|---|---|---|---|
| `503` + rc `WorkerMaintenance` | the horde holds this worker in maintenance | pop loop stops; running jobs finish | `maintenance` |
| `503` + rc `WorkerFlaggedMaintenance` | moderators put the worker into maintenance | warning alert `worker-flagged`; pop loop stops | `blocked` |
| `401` / `403`, or rc `InvalidAPIKey` | API key rejected | error alert `horde-key` ("Horde API key rejected"); pop loop stops | `error` |
| `0` (unreachable / timeout), `429`, any `≥ 500` | transient | back-off, warning log, loop stays up | stays `online` |
| anything else | pop refused | error alert `pop-refused`; pop loop stops | `error` |

The transient back-off is a doubling ladder: 1 s first, then doubled each consecutive
failure, capped at 60 s (`_BACKOFF_START_S = 1.0`, `_BACKOFF_MAX_S = 60.0` in
`engine/supervisor.py`). One successful pop resets it.

Unrelated but easy to confuse with the pop table: the moderators can also flag the worker
outside a pop. Before every start the supervisor looks the worker up by name and refuses to
start while the record carries `flagged` (alert keyed `worker-flagged`, state `blocked`);
a stale `maintenance_mode` flag is cleared automatically; a 404 means the horde has no
record yet and is not an error (`_clear_stale_maintenance` in `engine/supervisor.py`).

## 5. Jobs

**Two kinds.** A popped job is a chat job when its top-level `chat` field is truthy
(`job["chat"]`, read in `WorkerSupervisor._run_job`); everything else is a prompt job.
`stream_progress` — "the client wants deltas while generating" — is **not** a top-level
field: it lives only inside the job payload (`payload.get("stream_progress")`,
`engine/supervisor.py` and `core/chat_jobs.py`). As of the swagger snapshot in docs/, the
pop endpoint description states that a chat job carries `chat: true` and `messages` in the
payload in place of a prompt.

**Deadlines.** Computed in `WorkerSupervisor._run_job` from the monotonic clock
(`time.monotonic`; the clock is injected but must be monotonic-compatible, module
docstring):

| Job | Deadline |
|---|---|
| prompt or non-streaming chat | `now + max(5, budget - 15)` where `budget` is the pop's `ttl` when positive, else 150 s (`_DEFAULT_TTL_S = 150.0`, `_SUBMIT_MARGIN_S = 15.0`, `_MIN_DEADLINE_S = 5.0`) |
| streaming chat (`payload.stream_progress`) | `now + max(5, cap - 10)` where `cap` is 600 s when the owner account is trusted, 200 s otherwise (`_STREAMING_CHAT_TRUSTED_S` / `_STREAMING_CHAT_UNTRUSTED_S`; trusted comes from `find_user.trusted` via the horde monitor's `HordeFacts.owner_trusted`) |

The 150/600/200-second lease shape matches the snapshot's progress description ("An
appended delta extends the job's lease to end 150 seconds after the post, up to 600 seconds
from the pop for a trusted worker and 200 for an untrusted one").

**At a cut.** Both runners check the deadline before starting and cut the stream mid-flight
when it passes:

- prompt runner: the stream stops at the deadline (or the runaway cap — `max_length` plus a
  quarter, at least 16 more pieces, `job_prompt._generate`); a cut stream counts as
  finished-by-length, the stop sequence is backfilled KoboldAI-style (`backfill_stop`,
  `core/samplers.py`) and the output flags applied, then the reply is submitted.
- chat runner: the stream is cut at the deadline or at `max_tokens` plus a 25 % grace
  (never mid tool call), and a cut reply is reported as `finish_reason: "length"`
  (`job_chat._stream`). The 15/10-second margin exists so the submit itself fits before
  the horde's lease runs out.

A job whose deadline had already passed when generation would start is faulted as
`generation_error` ("deadline passed before generation started", both runners).

## 6. Progress streaming

Only chat jobs stream. `HordeClient.progress` posts to
`/api/v2/generate/text/progress`:

```jsonc
{
  "id": "<job id>",
  "seq": 1,                    // 1 for the first post, +1 per accepted post (snapshot)
  "delta": {
    "content": "text since the previous post",       // required; "" when only reasoning moved
    "reasoning_content": "optional reasoning text"    // sent only when non-empty
  }
}
```

`delta.content` is always present — an empty string is fine, dropping the key makes the
thinking phase fail (`job_chat.post_delta` comment; `content` is a required property as of
the swagger snapshot in docs/, `ChatProgressDelta`, per-field cap 262 144 characters — the
same number sits in `_DELTA_LIMIT`, `horde_client.py`).

**Pacing**: at most about two posts per second — a post goes out only when the pending
window is non-empty and 0.5 s (`PROGRESS_INTERVAL_S = 0.5`, `job_chat.py`) have passed
since the last one; a final window is flushed when the stream ends.

**Every answered status** (mapping in `job_chat.post_delta`; `progress` never raises for
HTTP statuses, only transport failures raise, and even those do not kill the generation —
the pending window rides along with the next post):

| Answer | Meaning | Runner reaction |
|---|---|---|
| `200` (`ChatProgressAccepted` as of the snapshot in docs/) | accepted; body carries `accepted_seq` and `cancelled` | adopt `accepted_seq`; if `cancelled` is true, set the cancel event and stop generating |
| `409` (`ChatProgressOutOfSequence`) | sequence gap; body carries `expected_seq` | resync to `expected_seq - 1`, warning log |
| `404` / `413` | the horde no longer takes progress for this job | stop posting, finish the generation quietly |
| any other status | unclassified | warning log, keep generating |

**Cancellation**: a `200` whose `cancelled` is true ends the stream; the runner returns a
`cancelled` outcome and **does not submit** — as of the swagger snapshot in docs/, the
accepted-delta description says the delta still counts and "the worker stops generating and
does not submit".

## 7. Submission

`POST /api/v2/generate/text/submit`. The bodies, by job kind:

Prompt job success (`job_prompt.py`, `_run_prompt_job`):

```jsonc
{ "id": "<job id>", "generation": "<text>", "seed": 123456789 }
```

The worker chooses the seed itself, a random integer in `1 .. 2^31 - 1`
(`_SEED_MAX` in `job_prompt.py`), and reports the one it used.

Chat job success (`job_chat.py`, `_run_chat`):

```jsonc
{
  "id": "<job id>",
  "model_id": "<advertised model name>",
  "message": { "role": "assistant", "content": "...", "tool_calls": [ ... ] },  // optional reasoning_content
  "finish_reason": "stop",            // stop | length | content_filter | tool_calls (snapshot enum)
  "native_finish_reason": "stop",     // same string; the backend's own name
  "prompt_tokens": 0, "completion_tokens": 0, "reasoning_tokens": 0   // only when the engine counted them
}
```

Faulted job (`fault_body` in `basalt_worker/core/faults.py`) — the same for both kinds:

```jsonc
{ "id": "<job id>", "state": "faulted", "generation": "faulted", "seed": -1,
  "fault_reason": "prompt_overflow" }   // optional; see below
```

**Fault reasons** (`FaultReason` in `core/faults.py`), and how the runner picks one:

| Reason | Caused by | Where it is chosen |
|---|---|---|
| `prompt_overflow` | request (prompt too long for the engine) | `classify_fault` in `job_prompt.py` / `job_chat.py` on an `overflow` engine refusal |
| `unbuildable_grammar` | request (GBNF grammar the engine cannot compile) | same, on a `grammar` refusal |
| `tool_violation` | request (reply breaks the request's `tool_choice`) | `job_chat.py` after `core/enforce.enforce_tool_choice` |
| `reply_refused` | worker (reply not valid JSON / not an object / failed schema / nonconformant submit) | `job_chat.py` (`enforce_schema`, JSON checks, `ChatSubmitNonconformant`) |
| `generation_error` | worker (everything else: internal errors, empty replies, cancelled jobs) | default in both runners |

Which reasons the horde honours: `fault_reason` is "Chat jobs only, optional, with state
'faulted' … An unknown value is ignored, and the value is ignored on every other submit"
(`SubmitInputKobold.fault_reason` as of the swagger snapshot in docs/) — so **the horde
ignores `fault_reason` on prompt jobs today**; the bridge still sends it, because the
distinction is the reference behaviour (`job_prompt._fault` docstring).

**Stale and duplicate answers.** `HordeClient.submit` maps two horde answers to `None`
instead of raising: a `404` (the job went stale) and a `400` whose rc is `DuplicateGen` or
whose message says "already submitted" (`horde_client.submit`). A `None` answer becomes an
`abandoned` outcome ("job went stale before submit") in both runners. As of the swagger
snapshot in docs/, the submit endpoint refuses with `ChatSubmitInvalid`,
`ChatSubmitNonconformant` or `ChatModelMismatch` (400) in the chat cases; the runner faults
`reply_refused` on `ChatSubmitNonconformant` and `generation_error` otherwise.

**The retry ladder** (`submit_with_retry` in `basalt_worker/engine/submit.py`): at most 5
calls in total (`SUBMIT_ATTEMPTS = 5`), sleeping 1, 2, 4, 8 s before retries
(`SUBMIT_BACKOFF_S = (1.0, 2.0, 4.0, 8.0)`). Only transient failures are retried: status
`0` (unreachable), `429`, or any `≥ 500`. A stale (`404`) or duplicate (`400
DuplicateGen`/"already submitted") answer is returned at once without a retry; any other
4xx is raised after the first call. A retry that could not finish before the job's deadline
is not started. `asyncio.CancelledError` is never caught.

## 8. Never unanswered

The horde maintains workers that drop popped jobs: the code comments record the horde's
auto-maintenance rule as 20 dropped jobs per hour (`engine/job_prompt.py`,
`engine/job_chat.py`, `engine/submit.py` docstrings). That rule is a property of the horde;
it is not visible in the swagger snapshot and is unverified against the live service. The
worker's guarantee, and where it lives:

- Every unexpected exception in a runner faults the job before the error surfaces:
  `run_prompt_job` / `run_chat_job` catch `Exception` and submit a `generation_error`
  fault first (`job_prompt.py`, `job_chat.py`).
- A cancelled runner (supervisor shutdown, drain timeout) faults best-effort within a
  5-second shielded budget (`_CANCEL_SUBMIT_BUDGET_S = 5.0` in both runners) and never
  lets the fault path raise.
- A failed fault submit is logged and otherwise ignored — the job may have gone stale or
  been answered elsewhere between pop and fault (`job_prompt._fault`, `job_chat._fault`).
- The pop loop itself survives errors: a failed pop or a failed runner is reported to the
  pool's error handler and never stops the loop (`engine/pool.py` `run`, `_run_one`).

## 9. Worker administration

What the worker **PUTs** to `PUT /api/v2/workers/{id}` (`worker_modify`,
`horde_client.py`): only these fields, and only the ones that differ from `None` —
`maintenance`, `maintenance_msg`, `info`, `name`, `team`. It requires at least one field
(`ValueError` otherwise). What it **never PUTs**: `paused` — that field is mods-only (the
client deliberately omits it; as of the swagger snapshot in docs/, `ModifyWorkerInput`
marks it "(Mods only)").

Where PUTs happen:

- maintenance on/off with a message: `WorkerSupervisor._put_maintenance` — sent with a
  5-second budget (`maintenance_budget_s`, default 5.0); on failure (horde refusal,
  timeout, OS error) a warning alert `maintenance-put` fires: "the worker may look online
  for up to 5 minutes" (`engine/supervisor.py`).
- stale maintenance cleared at start (a PUT with `maintenance: false`),
  `_clear_stale_maintenance`.
- info/name/team edits: `update_worker_info`; a rename also updates the configured worker
  name and reloads the card.

**Delete**: `DELETE /api/v2/workers/{id}` (`worker_delete`). The supervisor requires the
user to type the worker's exact name first (`delete_worker(confirm_name=...)` — rule G12,
"destructive surprises need confirmation"). As of the swagger snapshot in docs/, the
endpoint deletes the worker **and its statistics**, is unrecoverable, and is limited to the
worker's owner and an admin; deleting does not affect the kudos already generated.

**Moderator messages**: `GET /api/v2/workers/messages` polled with `validity=active`
(`engine/monitors.py`). Every message with a never-seen id raises one warning alert keyed
`moderator-<id>` with the horde's text (`_alert_new_message`).

## 10. Monitors

`HordeMonitor` (`basalt_worker/engine/monitors.py`) polls seven endpoints per cycle, in
this order, each independent — a failure in one never skips the others and is reported as
exactly one `error` event per cycle (the first failure):

| # | Call | Notes |
|---|---|---|
| 1 | `GET /workers/mine` (`type=text`) | pages (limit 100/page, at most 10 pages, `_MAX_WORKER_PAGES`) until the configured worker name turns up |
| 2 | `GET /find_user` | the owner account; `trusted` drives the streaming-chat deadline |
| 3 | `GET /status/performance` | horde-wide counters |
| 4 | `GET /status/modes` | `maintenance_mode` raises the `horde-maintenance` alert |
| 5 | `GET /status/news` | republished only when the list changed |
| 6 | `GET /workers/messages` (`validity=active`) | unseen ids raise `moderator-<id>` alerts |
| 7 | `GET /status/models?type=text` | the model reference; fetched only every `models_refresh_interval_s`, published on change |

Cadence (`settings.py` → `HordeSettings`, defaults): one cycle every
`monitor_interval_s` = **20 s** (minimum 5); step 7 every `models_refresh_interval_s` =
**300 s** (minimum 30). A failed cycle stretches the pause to
`max(interval, min(60 s, interval · 2^failures))` (`_BACKOFF_CAP_S = 60.0` in
`monitors.py`); a fully successful cycle resets it. A `401`/`403` in any step raises the
`horde-key` alert once per episode (`_alert_rejected_key`).

The same module exposes the worker-side facts the card needs
(`HordeMonitor.facts` → `HordeFacts` in `core/model_card.py`): the set of known model
names, `owner_trusted`, and the worker record's `maintenance` / `paused` / `flagged` flags.
