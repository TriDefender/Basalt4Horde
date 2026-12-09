"""Engine capabilities the job runners need but the frozen ``JobContext`` does not carry (plan §3.5).

One process-wide instance, ``CAPABILITIES``. Everything runs on a single asyncio loop, so plain attribute
assignment is safe; the supervisor rewrites it whenever the model card is rebuilt and the prompt runner
flips ``more_samplers`` to False the first time the engine refuses the optional samplers. Tests replace
the instance (``monkeypatch.setattr(capabilities, "CAPABILITIES", Capabilities(...))``) — runners must
read it through the module (``capabilities.CAPABILITIES``), never bind it at import time.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Capabilities:
    max_length: int = 16384  # the card's max_length: the cap for every job
    more_samplers: bool | None = None  # None = unknown until the engine accepts or refuses them
    engine_keeps_stop: bool = False  # engine honours trim_stop:false (version-detected); else the bridge backfills
    vision: bool = False  # vision declared on the card
    chat_jobs: bool = True
    prompt_jobs: bool = True


CAPABILITIES = Capabilities()
