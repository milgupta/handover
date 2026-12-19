"""Allow `python -m handover <command>`."""

import sys

from .cli import main

sys.exit(main())
