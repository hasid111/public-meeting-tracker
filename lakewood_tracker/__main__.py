"""Allow running via `python3 -m lakewood_tracker`."""

import sys

from lakewood_tracker.cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
