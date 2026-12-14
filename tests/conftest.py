"""Fixtures every test shares.

``capabilities.CAPABILITIES`` is process-wide state: the worker supervisor replaces it each
time the model card is derived again, and the job runners read it when they build a request.
A test that runs a supervisor therefore changes what every later test's runner believes about
the engine. One such leak made a prompt-runner test fail or pass with the order of the suite:
the end-to-end sessions left ``engine_keeps_stop=True`` behind, and the runner of a later test
sent ``trim_stop`` where that test expected the stop to be backfilled.

Every test now ends with the value it started with.
"""

from __future__ import annotations

import pytest

from basalt_worker.engine import capabilities
from basalt_worker.i18n import runtime


@pytest.fixture(autouse=True)
def _english_baseline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Existing assertions describe the English UI, regardless of the test host."""
    monkeypatch.setattr(runtime, "_default", "en")


@pytest.fixture(autouse=True)
def _isolated_capabilities(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test can change ``capabilities.CAPABILITIES`` for the tests that run after it."""
    monkeypatch.setattr(capabilities, "CAPABILITIES", capabilities.CAPABILITIES)
