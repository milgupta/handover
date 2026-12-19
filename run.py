"""Convenience entry point: `python3.11 run.py demo` is the same as `python3.11 -m handover demo`."""

import sys

from handover.cli import main

if __name__ == "__main__":
    sys.exit(main())
