"""Instruct-format adaptation for Horde prompt jobs.

Horde prompt jobs arrive in whatever instruct format the requester's frontend wrote (Alpaca,
a ChatML dialect, Llama-3, ...). This reads a prompt with the adapter tables' opening markers,
splits it into turns (keeping an unterminated last assistant turn as the prefill) and writes it
again in the served model's own format - with the model's thinking switched off unless the
request asks for it. The behaviour is ported from the legacy `prompt_adapter.py`; the marker
tables are re-derived in our own schema (plan D9).

    prompt, budget, info = prepare(prompt, payload, max_length, default_budget)

info["action"] is "adapted" (an instruct format, written again in the target's), "kept" (already
the target's format, markers complete), "prefilled" (a plain prompt with thinking switched off
by a trailing empty think block) or "plain" (no instruct format: a roleplay or story prompt,
sent as it came, trailing whitespace cut). info["source"] is the detected table's name or None.
info["thinking"] says what the request got: "off", "budget" or "unrestricted"; info["budget_from"]
says where the budget came from. The last assistant turn's text is kept as the prefill.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

ROLES = ("system", "user", "assistant")
THINK_OFF = "<think>\n\n</think>\n\n"  # what ChatML's no-think opening puts after the assistant header
# the thinking budget as a share of the generation amount per named reasoning_effort; other values: no cap
EFFORT_SHARE = {"none": 0.0, "minimal": 0.10, "low": 0.25, "medium": 0.50, "high": 0.75}
DEFAULT_ADAPTERS_DIR = Path(__file__).parent / "adapters"


@dataclass(frozen=True)
class AdapterTable:
    """One instruct format's markers.

    Frozen because tables are shared between detection, parsing and rendering and must never be
    mutated in place; variants (the no-think target) are built with `dataclasses.replace`.
    """

    name: str
    roles: dict[str, dict[str, str]]  # role -> {"start": opening marker, "end": closing marker}
    assistant_generation: str = ""  # the generation-time assistant opening, when the format has one
    nothink_assistant_start: str | None = None  # the assistant opening with thinking switched off
    nothink_user_end: str = ""  # the user turn's end marker when thinking is switched off (GLM's /nothink)

    def _marker(self, role: str, kind: str) -> str:
        return self.roles.get(role, {}).get(kind, "")

    @property
    def system_start(self) -> str:
        return self._marker("system", "start")

    @property
    def system_end(self) -> str:
        return self._marker("system", "end")

    @property
    def user_start(self) -> str:
        return self._marker("user", "start")

    @property
    def user_end(self) -> str:
        return self._marker("user", "end")

    @property
    def assistant_start(self) -> str:
        return self._marker("assistant", "start")

    @property
    def assistant_end(self) -> str:
        return self._marker("assistant", "end")


@dataclass(frozen=True)
class AdapterSet:
    """What one serving decision needs: the target table, its no-think variant and the rest."""

    target: AdapterTable
    nothink: AdapterTable  # the target with its assistant opening and, where the format has one,
    # its user end marker switched to thinking-off
    candidates: tuple[AdapterTable, ...]  # every other table, for detection


def load_table(path: Path) -> AdapterTable:
    """Load one adapter table and validate our schema; ValueError names the file and the problem."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ValueError(f"{path}: not valid JSON ({e})") from e
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: expected a JSON object, got {type(raw).__name__}")
    name = raw.get("name", path.stem)
    if not isinstance(name, str) or not name:
        raise ValueError(f"{path}: 'name' must be a non-empty string")
    roles_raw = raw.get("roles", {})
    if not isinstance(roles_raw, dict):
        raise ValueError(f"{path}: 'roles' must be an object")
    roles: dict[str, dict[str, str]] = {}
    for role in ROLES:
        entry = roles_raw.get(role) or {}
        if not isinstance(entry, dict):
            raise ValueError(f"{path}: roles.{role} must be an object")
        start, end = entry.get("start", ""), entry.get("end", "")
        if not isinstance(start, str) or not isinstance(end, str):
            raise ValueError(f"{path}: roles.{role}.start and .end must be strings")
        roles[role] = {"start": start, "end": end}
    generation = raw.get("assistant_generation", "")
    if not isinstance(generation, str):
        raise ValueError(f"{path}: 'assistant_generation' must be a string")
    nothink = raw.get("nothink_assistant_start")
    if nothink is not None and not isinstance(nothink, str):
        raise ValueError(f"{path}: 'nothink_assistant_start' must be a string or null")
    nothink_user_end = raw.get("nothink_user_end", "")
    if not isinstance(nothink_user_end, str):
        raise ValueError(f"{path}: 'nothink_user_end' must be a string")
    if not roles["user"]["start"] and not roles["assistant"]["start"]:
        raise ValueError(f"{path}: table has neither a user nor an assistant opening marker")
    return AdapterTable(
        name=name,
        roles=roles,
        assistant_generation=generation,
        nothink_assistant_start=nothink,
        nothink_user_end=nothink_user_end,
    )


def _nothink_variant(table: AdapterTable) -> AdapterTable:
    """`table` with thinking switched off: its assistant opening replaced by the table's own
    `nothink_assistant_start` (the empty think block appended when it has none), and its user
    end marker replaced by `nothink_user_end` when the format has one (GLM's /nothink)."""
    start = table.nothink_assistant_start
    if start is None:
        start = table.assistant_start + THINK_OFF
    roles = dict(table.roles)
    roles["assistant"] = {"start": start, "end": table.assistant_end}
    if table.nothink_user_end:
        roles["user"] = {"start": table.user_start, "end": table.nothink_user_end}
    return replace(table, roles=roles)


def load(adapters_dir: Path | None = None, *, target: str = "ChatML", extra_dirs: Sequence[Path] = ()) -> AdapterSet:
    """Read every *.json in `adapters_dir` (default: the bundled tables) and then `extra_dirs`
    (a same-named table from a later directory wins); tables whose name ends with "-NoThink" are
    skipped. The table named `target` becomes the served model's, the others stay for detection.
    ValueError when the target table is missing."""
    base = DEFAULT_ADAPTERS_DIR if adapters_dir is None else adapters_dir
    tables: dict[str, AdapterTable] = {}
    for directory in (base, *extra_dirs):
        for path in sorted(directory.glob("*.json")):
            table = load_table(path)
            if table.name.endswith("-NoThink"):
                continue
            tables[table.name] = table
    if target not in tables:
        raise ValueError(f"no adapter table named {target!r} in {base}")
    target_table = tables.pop(target)
    return AdapterSet(target=target_table, nothink=_nothink_variant(target_table), candidates=tuple(tables.values()))


def _starts(table: AdapterTable) -> list[tuple[str, str]]:
    """[(marker, role)]: the table's opening markers (each role's start plus the generation-time
    assistant opening), longest first so '<|im_start|>assistant' wins over a prefix. An opening
    marker that ends in whitespace is also read without it, at the end of the prompt."""
    out = [(table.roles[role]["start"], role) for role in ROLES if table.roles[role]["start"]]
    if table.assistant_generation:
        out.append((table.assistant_generation, "assistant"))
    out += [(text.rstrip(), role) for text, role in list(out) if text != text.rstrip()]
    return sorted(out, key=lambda pair: -len(pair[0]))


def _markers(table: AdapterTable) -> list[str]:
    """The table's distinct opening markers for detection: each role's start plus the
    generation-time assistant opening."""
    out = [table.roles[role]["start"] for role in ROLES if table.roles[role]["start"]]
    if table.assistant_generation:
        out.append(table.assistant_generation)
    return out


def detect(prompt: str, adapters: Sequence[AdapterTable]) -> AdapterTable | None:
    """The table whose opening markers the prompt carries: the most distinct markers found, then
    the longest total match, then the first in the given order; None when none match."""
    best: AdapterTable | None = None
    best_key = (0, 0)
    for table in adapters:
        found = {m for m in _markers(table) if m in prompt}
        key = (len(found), sum(len(m) for m in found))
        if key > best_key:
            best, best_key = table, key
    return best


def same_markers(a: AdapterTable, b: AdapterTable) -> bool:
    """True when both tables open and close every role with the same markers."""
    return all(
        a.roles[role]["start"] == b.roles[role]["start"] and a.roles[role]["end"] == b.roles[role]["end"]
        for role in ROLES
    )


def parse(prompt: str, adapter: AdapterTable) -> tuple[list[tuple[str, str]], bool]:
    """([(role, text)], recognized): the turns between the adapter's opening markers, an
    unterminated last assistant turn included (its text is the prefill). Closing markers are cut
    off when present; missing and doubled ones are tolerated. A text before the first marker is a
    turn without its opening header."""
    starts = _starts(adapter)
    marks = sorted(
        {(m.start(), text, role) for text, role in starts for m in re.finditer(re.escape(text), prompt)},
        key=lambda x: (x[0], len(x[1]), x[2]),
    )
    marks = [m for i, m in enumerate(marks) if i + 1 >= len(marks) or marks[i + 1][0] != m[0]]  # longest at a spot
    if not marks:
        return [], False
    ends = {role: adapter.roles[role]["end"].strip() for role in ROLES}
    turns: list[tuple[str, str]] = []
    if marks[0][0] > 0 and prompt[: marks[0][0]].strip():
        # a requester that appends only the tail: what precedes an assistant header is the user's
        # text, what precedes a user header is the system's
        head = prompt[: marks[0][0]].rstrip()
        bare = head  # the same with every marker of the format taken out
        for closer in [c for c in ends.values() if len(c) > 3] + [text for text, _ in starts]:
            bare = bare.replace(closer, "")
        if not bare.strip() or re.fullmatch(r"\s*(?:<\|[^|>]+\|>|</?s>)+", head):
            head = ""  # only tokens of the format (a leading <|begin_of_text|>)
        else:
            for closer in [c for c in ends.values() if c] + [text for text, _ in starts]:
                if closer and head.endswith(closer):
                    head = head[: -len(closer)].rstrip()
                    break
        if head:
            turns.append(("user" if marks[0][2] == "assistant" else "system", head))
    for i, (start, text, role) in enumerate(marks):
        if i + 1 < len(marks) and marks[i + 1][2] == "assistant" and marks[i + 1][0] == start + len(text):
            continue  # the generation-time opening right before the turn's own marker
        body = prompt[start + len(text) : marks[i + 1][0] if i + 1 < len(marks) else len(prompt)].rstrip()
        closers = [c for c in (ends[role],) if c]
        while any(body.endswith(c) for c in closers):  # a frontend that appended its own end to the model's
            body = body[: -len(next(c for c in closers if body.endswith(c)))].rstrip()
        turns.append((role, body))
    return turns, True


def render(turns: Sequence[tuple[str, str]], target: AdapterTable) -> str:
    """The turns written in `target`'s format. The last assistant turn stays unterminated - the
    model writes its end - and an assistant turn is opened when the last turn is not one."""
    out: list[str] = []
    for i, (role, text) in enumerate(turns):
        out.append(target.roles[role]["start"] + text)
        if not (i == len(turns) - 1 and role == "assistant"):
            out.append(target.roles[role]["end"])
    if not turns or turns[-1][0] != "assistant":
        out.append(target.assistant_start)
    return "".join(out)


def adapt(prompt: str, target: AdapterTable, adapters: Sequence[AdapterTable]) -> tuple[str, dict]:
    """The prompt in the target's format. info["action"]: "kept" (already the target's format,
    markers complete), "adapted" (another instruct format, or a broken target one, written again
    in the target's), "plain" (no instruct format: sent as it came, trailing whitespace cut).
    Another format is adapted only when the prompt ends in its assistant turn with a short
    prefill: a marker quoted inside a long plain text (a roleplay that happens to start with
    "### Instruction:") is not a format."""
    source = detect(prompt, adapters)
    if source is None:
        return prompt.rstrip(), {"action": "plain", "source": None}
    turns, ok = parse(prompt, source)
    same = same_markers(source, target)
    prefill = turns[-1][1] if turns else ""
    if not ok or not turns or (not same and (turns[-1][0] != "assistant" or "\n\n" in prefill or len(prefill) > 2000)):
        return prompt.rstrip(), {"action": "plain", "source": source.name}
    out = render(turns, target)
    info = {"action": "kept" if (same and out.rstrip() == prompt.rstrip()) else "adapted", "source": source.name}
    return out, info


def budget_of(payload: Mapping[str, Any], max_length: int, default_budget: int | None) -> tuple[int | None, str]:
    """(thinking budget in tokens, source). 0: thinking off. None: no cap. An effort the request
    names wins, then its `thinking_budget_tokens`, then the worker's default."""
    effort = payload.get("reasoning_effort")
    if isinstance(effort, str) and effort.strip().lower() in EFFORT_SHARE:
        effort = effort.strip().lower()
        share = EFFORT_SHARE[effort]
        return (0 if not share else max(1, round(share * max_length))), f"reasoning_effort={effort}"
    tokens = payload.get("thinking_budget_tokens")
    if isinstance(tokens, (int, float)) and not isinstance(tokens, bool) and tokens >= 0:
        return int(tokens), "thinking_budget_tokens"
    return default_budget, "worker default"


def prepare(
    prompt: str,
    payload: Mapping[str, Any],
    max_length: int,
    default_budget: int | None,
    adapters: AdapterSet | None = None,
    *,
    adapters_dir: Path | None = None,
    target: str = "ChatML",
) -> tuple[str, int | None, dict]:
    """What the backend should be sent for one prompt job: the prompt (in the model's instruct
    format, its thinking switched off by an empty think block when the budget is 0), the thinking
    budget and how both were decided. A plain prompt has no assistant turn to switch the thinking
    off in, so the empty think block follows the text as it came: the model carries on after it.
    (As one user turn the same prompts get refused far more often, and as they came with the
    thinking on, more than half answer inside the think block.) An AdapterSet is loaded only when
    none is given."""
    if adapters is None:
        adapters = load(adapters_dir=adapters_dir, target=target)
    budget, why = budget_of(payload, max_length, default_budget)
    out, info = adapt(prompt, adapters.target, adapters.candidates)
    if budget == 0:  # thinking off: close the think block before the model opens one
        if info["action"] == "plain":
            out += THINK_OFF
            info["action"] = "prefilled"
        else:
            turns, _ = parse(out, adapters.target)
            if turns and turns[-1][0] == "assistant" and not turns[-1][1].lstrip().startswith("<think>"):
                out = render(turns, adapters.nothink)  # the open turn starts with the empty think block
                info["action"] = "adapted"
    info.update(thinking="off" if budget == 0 else "budget" if budget else "unrestricted", budget_from=why)
    return out, budget, info
