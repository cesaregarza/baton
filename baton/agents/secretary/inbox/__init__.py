"""Compatibility for baton.experiments.secretary.inbox."""

from baton._compat import aliases
from baton.experiments.secretary import inbox

aliases(__name__, inbox, ("references", "sources", "window"))
