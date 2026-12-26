"""Forward the former module and its command to the secretary experiment."""

import sys

from baton.experiments.secretary.integration import __main__ as implementation

if __name__ == "__main__":
    raise SystemExit(implementation.main())

sys.modules[__name__] = implementation
