"""``python -m basalt_worker``: the console entry point."""

from __future__ import annotations

import sys

from basalt_worker.cli import main

if __name__ == "__main__":
    sys.exit(main())
