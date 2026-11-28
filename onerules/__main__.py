"""Module entrypoint for `python -m onerules`."""

import sys

from onerules.cli import main

if __name__ == "__main__":
    sys.exit(main())
