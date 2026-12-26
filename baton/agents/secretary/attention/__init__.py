"""Compatibility for baton.experiments.secretary.attention."""

from baton._compat import aliases
from baton.experiments.secretary import attention

aliases(__name__, attention, ("archive", "assessment", "backlog", "health", "outcome", "queue", "runtime", "state"))
