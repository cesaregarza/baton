"""Forward the former module and its command to the secretary experiment."""

from baton._compat import forward
from baton.experiments.secretary.inbox import read as implementation

forward(__name__, implementation)
