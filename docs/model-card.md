# The model card: what the bridge advertises to the horde

Reference for the owner who has to understand what every pop declares and which fields
can be configured.
Every rule states where it lives. All clamps and constants below are the literals in
`basalt_worker/core/model_card.py` unless another file is named.

## Contents

1. [What the card is](#1-what-the-card-is)
2. [The field table](#2-the-field-table)
3. [Readiness: when a pop is withheld](#3-readiness)
4. [Overrides](#4-overrides)
5. [Chat features: who backs what](#5-chat-features)
6. [`threads` = the engine's serving slots](#6-threads)
7. [Model names and suggestions](#7-model-names)
8. [Stop strings and prompt adaptation](#8-stop-strings-and-prompt-adaptation)
9. [When the card is rebuilt](#9-when-the-card-is-rebuilt)
10. [The preview](#10-the-preview)

---

## 1. What the card is

The card (`ModelCard`, `basalt_worker/core/model_card.py`) is **derived data**: nothing in
it is stored; every field is computed from engine facts, horde facts, user overrides and
the vision-probe verdict, and each field carries its **provenance** — one of
`engine | probe | horde | user | default` (`CardField.source`), shown as field / value /
source / note in the interface.

The single assembly point is `derive` in `basalt_worker/engine/card_builder.py`: it turns
the inputs into three things that always agree — the card, the **pop body built only from
the card** (`build_pop_body`, `core/pop.py`; the pop body never reads engine facts
directly) and the job runners' `Capabilities` (`engine/capabilities.py`).

**The one rule**: *never declare a capability the engine was not observed to have*
(`build_card` docstring, plan D6). The horde routes strictly by these declarations, so a
wrong declaration turns into faults and lost kudos. Overrides may lower declarations but
never add a chat capability the engine facts contradict — the engine gates are applied to
user-chosen feature sets too (`build_card`, `_chat_feature_set`).

## 2. The field table

| Field | How the value is derived | Clamp / range | Possible sources |
|---|---|---|---|
| `models` | `card.model_name` override, else the engine's `model_id` (from `/v1/models`) | horde item bounds: 3..255 chars per name (snapshot) | `user`, `engine`; note says `listed in the horde's model reference` or `unknown to the horde: uptime kudos x0.5, priced as a 2.7B model` |
| `reachable` | engine answers `/health` | — | `engine` |
| `loaded` | `/v1/status` `loaded` | — | `engine` |
| `max_context_length` | engine `n_ctx` exactly; no margin or clamp. If `n_ctx` is unknown, the card value is unknown, with note *"engine does not report context length"* | no application-side minimum/maximum; the checked-in Horde pop schema declares an integer without a range | `engine` |
| `max_length` | configured `card.max_length`; else `max(1, min(16384, floor(effective_context ÷ 2)))`, where effective context is engine `n_ctx`, or 8192 only for choosing the automatic output limit when context is unknown (`AUTO_LENGTH_CAP = 16384`) | configured/advertised value is 1..16384; never inflated to 16 (`HORDE_MAX_LENGTH`) | `user`, `default` |
| `threads` | override; else the engine's reported serving slots (`concurrency.serving`, `/v1/status`); else 1 with note | clamped to `[1, 50]` (`HORDE_MAX_THREADS`) | `user`, `engine` |
| `prompt_jobs` | the user setting, passed through | — | `user` |
| `chat_jobs` | the user setting **and** `engine.is_basalt`; note *"engine is not Basalt"* when the user wants chat on a non-Basalt engine | — | `user`, `engine` |
| `priority_usernames` | the user setting | — | `user` |
| `model_id` | the advertised model name; chat jobs only | must be one of `models` (snapshot `ChatDeclarationInvalid` rule) | `user`, `engine` |
| `chat_features` | the resolved feature tuple (§5), sorted | only known feature names (`KNOWN_CHAT_FEATURES`) | `user`, `engine`, `probe`, `default` |
| `<feature>` | one boolean field per advertised feature, with the feature's own provenance | — | `user`, `engine`, `probe`, `default` |
| `chat_limits` | `{"max_length": <card>}` plus `max_context_length` only when engine `n_ctx` is known, and `tools_max_temperature` when configured | `tools_max_temperature ≥ 0` (setting validation); negative values are refused by the horde (snapshot) | `default` (with configured values inside) |
| `image_transports` | the override list, else `("url", "base64", "messages_url")` (`DEFAULT_IMAGE_TRANSPORTS`); present only when vision is advertised | unknown names ignored by the horde (snapshot) | `user`, `default` |

Sources of the inputs: engine facts are refreshed every 2 s by the engine watch
(`adapters/engine_facts.py`); horde facts (the known-models set) every 5 minutes by the
horde monitor (`engine/monitors.py`, `HordeFacts`); overrides come from
`CardOverrideSettings` via `card_builder.overrides_from_settings`.

## 3. Readiness

A pop is sent only when the advertisement is ready. Two layers:

`ModelCard.is_ready` (`core/model_card.py`): `reachable` **and** `loaded` **and** a
non-empty `models` list.

`readiness` (`engine/card_builder.py`) — every reason a pop is withheld, in check order:

| Reason string | Condition |
|---|---|
| `engine unreachable` | no answer from `/health` |
| `the engine sleeps until /wake (an external GPU owner holds it)` | `external_sleep` set (explicit `POST /sleep`; idle sleep does **not** block) |
| `the engine is starting` | watch state `starting` |
| `the engine at this URL is not Basalt` | watch state `error` |
| `a model is loading` | watch state `loading` |
| `no model loaded` | `loaded` false |
| `no model name advertised` | the card has no model name |

While not ready, the supervisor holds a **preview** pop body (§10) and never pops one
(`WorkerSupervisor._pop`: "never pop a preview body"). The worker being in any state other
than `online` also withholds pops (`_pop` returns nothing; `not_ready_reason` reports
`worker is <state>`).

## 4. Overrides

`CardOverrideSettings` (`basalt_worker/config/settings.py`), carried into the card by
`card_builder.overrides_from_settings`. Every `None` (or unset list) means **auto**.
`max_context_length` is a legacy persisted setting, accepted for configuration
compatibility but ignored: context is always derived from engine `n_ctx`. A value for
`max_length` is honored as configured within its validated range; other overrides follow
the rules below and remain subject to the engine gates of §5.

| Setting | Type / range | Effect |
|---|---|---|
| `model_name` | str or None | the advertised model name; None = the engine's id |
| `max_length` | int 1..16384 or None | None derives `max(1, min(16384, floor(effective_context/2)))`; effective context is engine `n_ctx`, or 8192 for this calculation only when unknown. Values are not inflated to 16. The same limit is advertised in pop/chat limits and used as the prompt/chat runner cap. |
| `max_context_length` | legacy int 80..1048576 or None | accepted and persisted for compatibility, but ignored. The card and pop use engine `n_ctx` exactly. If unknown, the card shows unknown and both pop `max_context_length` and `chat_limits.max_context_length` are omitted. |
| `threads` | int 1..50 | overrides the engine's slot count |
| `prompt_jobs` | bool (default true) | accept plain text jobs |
| `chat_jobs` | bool (default true) | *want* chat jobs; still requires Basalt and, when on, the chat keys in the pop body |
| `chat_features` | list of str or None | the feature set to advertise; None = auto (all gates decide). Unknown names are dropped; engine gates still apply |
| `image_transports` | list of str or None | the vision transports; None = `url`, `base64`, `messages_url` |
| `tools_max_temperature` | float ≥ 0 or None | goes into `chat_limits` when set |
| `priority_usernames` | list of str | usernames served first |
| `vision` | `auto` \| `on` \| `off` | `off` removes vision even if the probe passed; `auto`/`on` defer to the probe and the engine's modalities |
| `prompt_overflow_refused` | `auto` \| `on` \| `off` | `off` never advertises it; `on` forces it *unless* the engine clamps (§5); `auto` derives from `fit_max_tokens` |

## 5. Chat features

The advertised set is resolved by `_chat_feature_set` (`core/model_card.py`). Three gates
decide, per feature:

**Always backed by the bridge** — advertised whenever requested (auto or user), no engine
evidence needed, because the bridge itself delivers the guarantee:
`seed`, `presence_penalty`, `frequency_penalty`, `reasoning_effort`,
`tool_choice_enforced`, `structured_output_enforced` (`BRIDGE_BACKED_FEATURES`). The last
two are real enforcement, not just pass-through: the chat runner checks every reply and
faults `tool_violation` / `reply_refused` when the guarantee is broken
(`engine/job_chat.py` with `core/enforce.py`).

**Gated by grammar** — dropped when the engine reports `constrained_decoding: false`
(`GRAMMAR_GATED_FEATURES`): `tools`, `json_object`, `json_schema`,
`tools_with_response_format`. These need the engine's GBNF constrained decoding.

**Gated by the vision probe** — `vision` is advertised only when the engine's modalities
include `image`, the probe did **not** refuse (`vision_probe is False` blocks it; its
verdict is the `probe` provenance), and the `vision` override is not `off`.

**`prompt_overflow_refused`** — the bridge's claim that the engine *refuses* an oversized
prompt instead of silently truncating. It is dropped when `engine.fit_max_tokens` is true
— the engine was launched to clamp to fit (`fit-max-tokens`), so refusing is not what it
does; forcing it `on` anyway keeps the card honest with the note *"engine clamps instead
of refusing (fit-max-tokens)"*. `fit_max_tokens` is `None` = unknown, treated as off
(`EngineFacts.fit_max_tokens`).

**The role of `fit_max_tokens`** is exactly this gate: it is the engine-side switch
(model option `fit-max-tokens` in the Basalt config, carried into facts by the supervisor)
that converts a promised *refusal* into an actual *clamp*, so the bridge withdraws the
`prompt_overflow_refused` declaration while it is on.

## 6. `threads`

`threads` is **the engine's reported serving slots**: `concurrency.serving` from
`GET /v1/status` (`adapters/engine_facts.py`, `_apply_status`), clamped to 1..50
(`core/model_card.py`). It sizes two different things downstream: the pop body's
concurrency declaration (how the horde measures the worker's power) and the number of
concurrent job runner tasks the pop loop allows (`WorkerSupervisor.start_worker`,
`engine/supervisor.py` — `Pool(threads=...)`). A missing slot count advertises 1, with the
note *"engine reports no slot count; using 1"*. The config's `max-running` is **not** the
source (see `docs/engine-management.md` §9).

## 7. Model names

The engine reports its model id; the horde only knows the names in its model reference
(fetched by the monitor). An **unknown name is priced down by the horde** — the card's own
note reads: *"unknown to the horde: uptime kudos x0.5, priced as a 2.7B model"*
(`_NOTE_MODEL_UNKNOWN` in `core/model_card.py`). That multiplier is horde-side knowledge
recorded in this note, not a fact in the swagger snapshot, and is unverified against the
live horde; the mechanism (declare a reference name to avoid it) is why the suggestion
machinery exists.

`advertised name ∈ known_models` → note *"listed in the horde's model reference"*.
Otherwise `suggest_model_names` (`core/model_card.py`) proposes up to **5** horde reference
names closest to the engine id: names are scored by the summed length of shared
lower-case alphanumeric tokens (punctuation and case never block a match, `_tokens`), plus
a bonus of 3 when one normalised name contains the other; ties prefer the shorter name.
The suggestions appear in the card's note and are available to the interface for the
override field.

## 8. Stop strings and prompt adaptation

`engine_keeps_stop` (`adapters/basalt_config.py`) is the version gate: Basalt has kept the
stop string that ended a generation (`trim_stop`) since **1.122**; the function parses the
version reported by `/api/extra/version` and returns true from `(1, 122)` upward; older or
unparsable versions get false. It is wired into the runners' capabilities at every card
rebuild (`card_builder.derive` → `Capabilities.engine_keeps_stop`).

- **Engine keeps the stop** (`engine_keeps_stop` true): the bridge sends the request's
  stop strings and returns the text untouched.
- **Legacy backfill** (false): after generation the bridge backfills the stop sequence
  KoboldAI-style — the returned text *will* contain its stop sequence
  (`backfill_stop` in `core/samplers.py`, applied in `engine/job_prompt.py` when
  `not caps.engine_keeps_stop`).

**What "instruct-format adaptation" means here** (`core/prompt_adapter/`): horde prompt
jobs arrive in whatever instruct format the requester's frontend wrote, and the bundled
JSON marker tables (one per format — ChatML, Llama-3, Alpaca, GLM-4, …, in
`core/prompt_adapter/adapters/`) detect it. Unrecognized prompts, and prompts whose marker
is only quoted inside a long plain text, are sent and returned unchanged. Chat jobs are not
part of this path: they go to `/v1/chat/completions` and the engine applies the pack's
template.

The served format is not `settings.adapters.target` and is not guessed from the model name.
When the engine can serve, the worker reads `model_alias` and `chat_template` from
`GET /props` once and caches them; it fetches again only when the loaded model changes
(switch or load), not per job and not on sleep/wake. Recognized turns are rendered by
`POST /apply-template`, which the engine implements — the worker runs no Jinja itself.

What is submitted back to the horde is a continuation, not a re-wrapped transcript: the
client's next-speaker marker is translated to the model's marker and used as a stop, then
cut; model markers that leak into the kept continuation are replaced with the client's
markers (Alpaca in, Alpaca out). If `/apply-template` fails, or the template probe cannot
find markers, the job is not rewritten into ChatML: it is generated and returned as it
arrived. `settings.adapters.target` remains a setting, but the prompt-job path no longer
renders with it. The card's `max_length` still caps the raw request
(`Capabilities.max_length`).

## 9. When the card is rebuilt

The card is rebuilt by `WorkerSupervisor._refresh_advertisement` (`engine/supervisor.py`)
whenever the **signature** changes (`signature` in `card_builder.py`): the engine facts,
the horde facts, the settings' overrides, the vision-probe verdict, the resolved
`more_samplers` state, or the worker name. Triggers in practice:

- an `EngineEvent` (any engine facts or state change),
- a horde monitor result for `worker` or `account`,
- every worker state change,
- every pop-loop tick and every finished job (cheap: equal inputs give an equal signature,
  so nothing is derived and nothing is published).

A rebuild also **replaces** (never mutates) the runners' `CAPABILITIES` instance
(`engine/capabilities.py`), so a sampler refusal a runner recorded mid-job
(`engine/job_prompt.py` flips `more_samplers` to false) survives the next rebuild.
`reload_settings` applies new overrides at once; poll and monitor intervals apply at the
next start.

## 10. The preview

While the card is not ready, the interface shows a **preview** pop body
(`preview_body`, `engine/card_builder.py`): the real body with `reachable` and `loaded`
forced true, and the placeholder **`<no model name>`** (`NO_MODEL_PLACEHOLDER`) where the
model name would be. The preview is display-only: the pop loop refuses to send it
(`WorkerSupervisor._pop` requires `self.ready` and a non-empty `pop_body`, and `derive`
builds the real body only when `readiness` passes).
