"""Compatibility entry point for ``python -m baton.secretary_decide``."""

from baton.experiments.secretary.attention.decide import main

if __name__ == "__main__":
    raise SystemExit(main())
