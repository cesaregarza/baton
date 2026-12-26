"""Keep python -m baton.graph available to existing callers."""

from baton.experiments.graph.cli import main

raise SystemExit(main())
