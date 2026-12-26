"""Model client failures shared by swarm launches and the experimental graph producer."""

from enum import StrEnum

from baton.errors import GraphError


class Category(StrEnum):
    CANCELLED = "cancelled"
    INPUT_LIMIT = "input_limit"
    ISOLATION = "isolation"
    UNSAFE_SOURCE = "unsafe_source"
    TIMEOUT = "timeout"
    OUTPUT_LIMIT = "output_limit"
    MALFORMED = "malformed"
    TRANSPORT = "transport"
    REQUEST_REJECTED = "request_rejected"
    PROVIDER_ERROR = "provider_error"
    AUTHENTICATION = "authentication"
    RATE_LIMITED = "rate_limited"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    PROVIDER_REFUSED = "provider_refused"
    UNVERIFIED_CLIENT = "unverified_client"


# Existing graph callers catch GraphError for both transport failures and invalid proposals.
class TransportError(GraphError):
    """A call that produced no acceptable candidate; `category` is fixed by the raiser, never provider text."""

    def __init__(self, category: Category | str, detail: str) -> None:
        self.category = Category(category)
        super().__init__(f"{self.category}: {detail}")
