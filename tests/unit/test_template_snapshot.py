"""Behaviour tests for ``engine/template_snapshot``: per-client cache, probe policy, failures.

Everything runs in-process: the client is a hand-rolled fake with async ``props`` and
``apply_template`` (no network), and ``markers_from_renders`` is spied on so the three
probe renders and their arguments can be asserted without depending on the rewriter.
"""

from __future__ import annotations

from typing import Any

import pytest

from basalt_worker.adapters.basalt_client import BasaltError

try:  # the rewriter lands with its own slice; until then only the probe wiring is tested
    from basalt_worker.core.prompt_adapter import rewrite as rewrite_module
except ImportError:  # pragma: no cover - exercised only while rewrite.py is absent
    rewrite_module = None

from basalt_worker.engine import template_snapshot

MARKERS = object()


class FakeClient:
    """``BasaltClient`` double: a settable props body plus recorded apply_template calls."""

    def __init__(self, props: Any) -> None:
        self.props_body = props
        self.props_calls = 0
        self.apply_calls: list[dict[str, Any]] = []
        self.render_raises = False

    async def props(self) -> Any:
        self.props_calls += 1
        if isinstance(self.props_body, Exception):
            raise self.props_body
        return self.props_body

    async def apply_template(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        chat_template_kwargs: dict[str, Any] | None = None,
        reasoning_effort: Any = None,
    ) -> str:
        call = {
            "messages": messages,
            "model": model,
            "kwargs": chat_template_kwargs,
            "reasoning_effort": reasoning_effort,
        }
        self.apply_calls.append(call)
        if self.render_raises:
            raise RuntimeError("the template refused the probe")
        return f"render-{len(self.apply_calls) - 1}"


def make_props(alias: str = "model-a", template: str = "TEMPLATE") -> dict[str, Any]:
    return {
        "model_alias": alias,
        "chat_template": template,
        "chat_template_caps": {"supports_tools": True},
    }


@pytest.fixture
def marker_spy(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str]]:
    """Replace the marker derivation with a spy returning a sentinel."""
    calls: list[tuple[str, str, str]] = []

    def fake(user_only: str, user_then_asst: str, user_asst_user: str) -> Any:
        calls.append((user_only, user_then_asst, user_asst_user))
        return MARKERS

    monkeypatch.setattr(template_snapshot, "markers_from_renders", fake)
    return calls


def test_markers_from_renders_comes_from_rewrite_when_present() -> None:
    """Once ``rewrite.py`` exists the module uses its markers_from_renders, not a copy."""
    if rewrite_module is None:
        pytest.skip("basalt_worker.core.prompt_adapter.rewrite is not present yet")
    assert template_snapshot.markers_from_renders is rewrite_module.markers_from_renders


async def test_same_alias_and_template_skips_the_probe_again(marker_spy: list[tuple[str, str, str]]) -> None:
    """One probe per (alias, template): a second refresh returns the cached snapshot."""
    client = FakeClient(make_props())
    first = await template_snapshot.refresh(client)
    assert first is not None
    assert first.model_alias == "model-a"
    assert first.chat_template == "TEMPLATE"
    assert first.caps == {"supports_tools": True}
    assert first.markers is MARKERS
    assert template_snapshot.current(client) is first
    assert len(client.apply_calls) == 3
    assert [len(call["messages"]) for call in client.apply_calls] == [1, 2, 3]
    assert all(call["kwargs"] == {"enable_thinking": False} for call in client.apply_calls)
    assert all(call["model"] is None for call in client.apply_calls)
    assert marker_spy == [("render-0", "render-1", "render-2")]

    second = await template_snapshot.refresh(client)
    assert second is first
    assert template_snapshot.current(client) is first
    assert len(client.apply_calls) == 3  # no second probe
    assert len(marker_spy) == 1
    assert client.props_calls == 2  # /props is still read every refresh


async def test_a_new_alias_probes_again(marker_spy: list[tuple[str, str, str]]) -> None:
    """Another served model means another template: probe again even with the same text."""
    client = FakeClient(make_props())
    first = await template_snapshot.refresh(client)
    assert first is not None

    client.props_body["model_alias"] = "model-b"
    second = await template_snapshot.refresh(client)
    assert second is not None
    assert second is not first
    assert second.model_alias == "model-b"
    assert len(client.apply_calls) == 6
    assert marker_spy[1] == ("render-3", "render-4", "render-5")


async def test_props_failure_leaves_the_previous_snapshot(marker_spy: list[tuple[str, str, str]]) -> None:
    """A failed /props neither raises nor mutates the cache; without a cache it returns None."""
    client = FakeClient(make_props())
    first = await template_snapshot.refresh(client)
    assert first is not None

    client.props_body = BasaltError(503, "starting")
    assert await template_snapshot.refresh(client) is first
    assert template_snapshot.current(client) is first
    assert len(client.apply_calls) == 3

    fresh = FakeClient(RuntimeError("boom"))
    assert await template_snapshot.refresh(fresh) is None
    assert template_snapshot.current(fresh) is None


@pytest.mark.parametrize(("field", "value"), [("chat_template", ""), ("model_alias", "")])
async def test_missing_or_empty_identity_invalidates(
    marker_spy: list[tuple[str, str, str]], field: str, value: str
) -> None:
    """An empty alias or template drops the snapshot and returns None; no probe is made."""
    client = FakeClient(make_props())
    assert await template_snapshot.refresh(client) is not None
    probes = len(client.apply_calls)

    client.props_body[field] = value
    assert await template_snapshot.refresh(client) is None
    assert template_snapshot.current(client) is None
    assert len(client.apply_calls) == probes  # nothing was rendered

    client.props_body[field] = "restored"
    assert await template_snapshot.refresh(client) is not None  # a fresh probe after the drop
    assert len(client.apply_calls) == probes + 3


async def test_probe_exception_still_caches_markers_none(marker_spy: list[tuple[str, str, str]]) -> None:
    """A raising apply_template yields a cached snapshot with markers=None, probed once."""
    client = FakeClient(make_props())
    client.render_raises = True

    first = await template_snapshot.refresh(client)
    assert first is not None
    assert first.markers is None
    assert template_snapshot.current(client) is first
    attempts = len(client.apply_calls)
    assert attempts == 1  # the first render raised

    second = await template_snapshot.refresh(client)
    assert second is first  # same alias + template: the failed probe is not repeated
    assert len(client.apply_calls) == attempts


async def test_none_markers_are_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    """markers_from_renders may answer None; that verdict is cached like any other."""
    monkeypatch.setattr(template_snapshot, "markers_from_renders", lambda *_renders: None)
    client = FakeClient(make_props())

    first = await template_snapshot.refresh(client)
    assert first is not None
    assert first.markers is None
    assert len(client.apply_calls) == 3

    assert await template_snapshot.refresh(client) is first
    assert len(client.apply_calls) == 3


async def test_snapshots_are_per_client(marker_spy: list[tuple[str, str, str]]) -> None:
    """Two clients do not share a snapshot: the cache is keyed by the client instance."""
    one = FakeClient(make_props(alias="model-one"))
    two = FakeClient(make_props(alias="model-two"))
    one_snapshot = await template_snapshot.refresh(one)
    two_snapshot = await template_snapshot.refresh(two)
    assert one_snapshot is not None and two_snapshot is not None
    assert one_snapshot.model_alias == "model-one"
    assert two_snapshot.model_alias == "model-two"
    assert template_snapshot.current(one) is one_snapshot
    assert template_snapshot.current(two) is two_snapshot

    template_snapshot.invalidate(one)
    assert template_snapshot.current(one) is None
    assert template_snapshot.current(two) is two_snapshot


@pytest.mark.parametrize("caps", [None, "not-a-mapping", {"supports_tools": True}], ids=["missing", "str", "dict"])
async def test_caps_are_normalized_to_a_mapping(marker_spy: list[tuple[str, str, str]], caps: Any) -> None:
    """``chat_template_caps`` is optional: a missing or non-mapping value becomes ``{}``."""
    props = make_props()
    if caps is None:
        props.pop("chat_template_caps")
    else:
        props["chat_template_caps"] = caps
    client = FakeClient(props)

    snapshot = await template_snapshot.refresh(client)
    assert snapshot is not None
    assert snapshot.caps == (caps if isinstance(caps, dict) else {})
