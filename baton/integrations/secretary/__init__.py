"""Compatibility path for installed secretary workers and product hooks."""

from baton._compat import aliases
from baton.experiments.secretary import integration

aliases(__name__, integration, ("hooks", "install", "instance", "worker"))
