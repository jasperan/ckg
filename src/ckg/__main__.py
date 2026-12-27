"""``python -m ckg``: the command line, for the interpreter it is installed in."""

import sys

from ckg.cli import main

if __name__ == "__main__":
    sys.exit(main())
