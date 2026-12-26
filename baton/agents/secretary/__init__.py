"""Compatibility for the former agent package. New code uses baton.experiments.secretary."""

from baton._compat import aliases
from baton.experiments import secretary
from baton.experiments.secretary import POLICY_VERSION, Policy, Secretary, load_policy, show

__all__ = ["POLICY_VERSION", "Policy", "Secretary", "load_policy", "show"]

aliases(
    __name__,
    secretary,
    (
        "service",
        "connections",
        "connections.command",
        "connections.decisions",
        "connections.model",
        "connections.transport",
        "harness",
        "harness.prompt",
        "harness.run",
        "harness.tools",
    ),
)
