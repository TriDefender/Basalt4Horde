"""Frozen application identity. The bridge agent is a source literal on purpose (plan §3.1, decision D3a)."""

from __future__ import annotations

__version__ = "0.7.0"
BRIDGE_AGENT = "BasaltWorker:0.7.0:jesdga95/basalt"  # owner decision D3a; fixed at build time, never user-configurable
USER_AGENT = f"BasaltWorker/{__version__}"
APP_NAME = "basalt-worker"
HORDE_DEFAULT_URL = "https://aihorde.net"
