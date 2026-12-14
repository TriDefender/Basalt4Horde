"""``python -m basalt_worker``: the console entry point."""

from __future__ import annotations

import sys

from basalt_worker.cli import main
from basalt_worker.console import harden_console_streams

if __name__ == "__main__":
    # Before anything draws a frame: the interface's writer thread must survive any
    # character a displayed prompt may carry (see basalt_worker.console).
    harden_console_streams()
    sys.exit(main())
