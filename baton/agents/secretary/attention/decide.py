"""Forward the former module and its command to the secretary experiment."""

from baton._compat import forward
from baton.experiments.secretary.attention import decide as implementation

forward(__name__, implementation)
