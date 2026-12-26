"""Why a model call failed: one closed set of categories, each attached where its failure is raised.

No code reads a category from message text. The worker settles a call by its category alone: a refusal is a
call the provider declined without doing any work, so it is refunded and retried on a backoff, never charged
and never a block; a durable category blocks the conversation at once; every other category is charged.
"""

from __future__ import annotations

from baton.clients.failure import Category as Category
from baton.clients.failure import TransportError as TransportError

REFUSALS = frozenset(
    {
        Category.AUTHENTICATION,
        Category.RATE_LIMITED,
        Category.PROVIDER_UNAVAILABLE,
        Category.PROVIDER_REFUSED,
        Category.UNVERIFIED_CLIENT,
    }
)
DURABLE = frozenset({Category.INPUT_LIMIT, Category.ISOLATION, Category.UNSAFE_SOURCE})


def status_category(status: int) -> Category:
    """The category of a non-success HTTP status, shared by every provider that reports one."""
    if status in (401, 403):
        return Category.AUTHENTICATION
    if status == 429:
        return Category.RATE_LIMITED
    if status == 408 or 500 <= status <= 599:
        return Category.PROVIDER_UNAVAILABLE
    if 400 <= status <= 499:
        return Category.REQUEST_REJECTED
    return Category.TRANSPORT
