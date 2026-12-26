"""Compare two workers offline. The adapter runs each seat without a host login or shared board."""

from .adapter import Adapter
from .plan import prepare, preview
from .report import report
from .run import launch, load

__all__ = ["Adapter", "launch", "load", "prepare", "preview", "report"]
