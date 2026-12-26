"""Compatibility for scripts importing baton.graph. New code uses baton.experiments.graph."""

from baton._compat import aliases
from baton.experiments import graph

aliases(
    __name__,
    graph,
    (
        "cli",
        "compact",
        "context",
        "contract",
        "entries",
        "export",
        "failure",
        "isolation",
        "ledger",
        "native",
        "operations",
        "provider",
        "publication",
        "reader",
        "snapshot",
        "source",
        "storage",
        "transport",
        "validation",
        "worker",
    ),
)
