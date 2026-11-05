"""`python -m gamebuilder` → the same CLI as the `gamebuilder` console script."""

import sys

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
