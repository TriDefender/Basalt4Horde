"""The bridge identity is a frozen source literal (plan §3.1, decision D3a)."""

import re
from pathlib import Path

from basalt_worker import constants

EXPECTED = "BasaltWorker:0.7.0:jesdga95/basalt"


def test_bridge_agent_literal() -> None:
    assert constants.BRIDGE_AGENT == EXPECTED


def test_user_agent() -> None:
    assert constants.USER_AGENT == "BasaltWorker/0.7.0"


def test_agent_version_is_bare_semver() -> None:
    """The horde parses the version with strict semver: a leading 'v' turns the worker into 'unknown'."""
    name, version, contact = constants.BRIDGE_AGENT.split(":", 2)
    assert name == "BasaltWorker"
    assert re.fullmatch(r"(0|[1-9]\d*)(\.\d+){0,2}", version), version
    assert version == constants.__version__
    assert contact == "jesdga95/basalt"


def test_agent_string_is_defined_only_in_constants() -> None:
    source_dir = Path(constants.__file__).parent
    offenders = [
        str(p)
        for p in source_dir.rglob("*.py")
        if p.name != "constants.py" and "BasaltWorker:0.7.0" in p.read_text(encoding="utf-8")
    ]
    assert offenders == []
