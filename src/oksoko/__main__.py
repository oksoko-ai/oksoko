"""Module entry point for `python3 -m oksoko`."""

from __future__ import annotations

import sys

from oksoko.cli import main

if __name__ == "__main__":
    sys.exit(main())
