"""The three runtime parts against the frozen seam they were built in parallel to (engine/ports.py).

They were written by three tasks that saw only the protocols, so this is where they are held to
them: each implementation satisfies its protocol, and member by member the shape is the same —
a property is a property, and an async member is a coroutine function, because anything written
against the port awaits it.
"""

from __future__ import annotations

import inspect
from typing import Any

import pytest

from basalt_worker.config.settings import Settings
from basalt_worker.core.model_card import EngineFacts, HordeFacts
from basalt_worker.engine.bus import EventBus
from basalt_worker.engine.engine_supervisor import EngineSupervisor
from basalt_worker.engine.monitors import HordeMonitor
from basalt_worker.engine.ports import EnginePort, HordeFactsSource, SupervisorPort
from basalt_worker.engine.supervisor import WorkerSupervisor
from tests.contract.fake_basalt import FakeBasalt
from tests.contract.fake_horde import FakeHorde

FAKE_KEY = "fake-key-0000"


def members(protocol: type) -> dict[str, Any]:
    """The protocol's own public members, as declared in its class body."""
    return {name: member for name, member in vars(protocol).items() if not name.startswith("_")}


class StubEngine:
    """The least an engine side must offer; the worker supervisor is not under test here."""

    def __init__(self) -> None:
        self.facts = EngineFacts()

    @property
    def state(self) -> str:
        return "ready"

    @property
    def vision_probe(self) -> bool | None:
        return None

    @property
    def managed(self) -> bool:
        return False

    async def action(self, action: str, payload: Any = None) -> dict[str, Any]:
        return {"status": "ok"}


class StubHordeFacts:
    def __init__(self) -> None:
        self.facts = HordeFacts()


async def test_the_engine_supervisor_is_the_engine_port_member_by_member() -> None:
    fake = FakeBasalt()
    async with fake.client() as basalt:
        engine = EngineSupervisor(settings=Settings(), bus=EventBus(), basalt=basalt)
        assert isinstance(engine, EnginePort)
        for name, member in members(EnginePort).items():
            declared = getattr(EngineSupervisor, name)
            if isinstance(member, property):
                assert isinstance(declared, property), name
                getattr(engine, name)  # readable right after construction
            else:
                assert inspect.iscoroutinefunction(member), name  # the port says async …
                assert inspect.iscoroutinefunction(declared), name  # … and so it is


async def test_the_horde_monitor_is_the_horde_facts_source() -> None:
    fake = FakeHorde(api_key=FAKE_KEY)
    async with fake.client() as horde:
        monitor = HordeMonitor(horde=horde, settings=Settings(), bus=EventBus())
        assert isinstance(monitor, HordeFactsSource)
        for name, member in members(HordeFactsSource).items():
            assert isinstance(getattr(HordeMonitor, name), property) == isinstance(member, property), name
        assert monitor.facts == HordeFacts()  # the defaults before the first poll


async def test_the_worker_supervisor_is_the_supervisor_port_member_by_member() -> None:
    fake_horde, fake_basalt = FakeHorde(api_key=FAKE_KEY), FakeBasalt()
    async with fake_horde.client() as horde, fake_basalt.client() as basalt:
        worker = WorkerSupervisor(
            settings=Settings(),
            bus=EventBus(),
            engine=StubEngine(),
            horde_facts=StubHordeFacts(),
            horde=horde,
            basalt=basalt,
            horde_key=FAKE_KEY,
        )
        assert isinstance(worker, SupervisorPort)
        assert sorted(members(SupervisorPort)) == [
            "delete_worker",
            "engine_action",
            "job_payload",
            "reload_settings",
            "request_exit",
            "run",
            "set_maintenance",
            "set_show_prompts",
            "start_worker",
            "state",
            "stop_worker",
            "update_worker_info",
        ]
        for name, member in members(SupervisorPort).items():
            declared = getattr(WorkerSupervisor, name)
            if isinstance(member, property):
                assert isinstance(declared, property), name
                assert worker.state == "stopped"  # a key is set and nothing runs yet
            else:
                assert inspect.iscoroutinefunction(member), name
                assert inspect.iscoroutinefunction(declared), name  # `await supervisor.request_exit()` must work


@pytest.mark.parametrize(
    ("protocol", "member"),
    [(EnginePort, "action"), (SupervisorPort, "request_exit"), (SupervisorPort, "start_worker")],
)
def test_the_ports_declare_their_calls_async(protocol: type, member: str) -> None:
    """The seam itself is pinned: a later edit that silently made a call synchronous fails here."""
    assert inspect.iscoroutinefunction(members(protocol)[member])
