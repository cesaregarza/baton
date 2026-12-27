"""Pure arithmetic for one finite limit. The caller owns the accounting and admission decision."""

from __future__ import annotations

import math
from dataclasses import dataclass

type Amount = int | float


@dataclass(frozen=True)
class Projection:
    """One unit and one comparison. An unknown total cannot establish a fit."""

    unit: str
    total: Amount | None
    fits: bool | None


def project(
    *,
    unit: str,
    used: Amount | None,
    outstanding: Amount | None,
    requested: Amount | None,
    limit: Amount,
    inclusive: bool,
) -> Projection:
    """Apply outstanding commitments and a request to measured use, all in the same unit.

    Supply zero for proven unused capacity or work already included elsewhere. Pass None for
    unmeasured amounts. Keep independent limits separate and compare in the caller's order.
    """
    if type(unit) is not str or not unit.strip() or type(inclusive) is not bool:
        raise ValueError("name a unit and choose an inclusive or exclusive limit")
    _check(limit)
    for amount in (used, outstanding, requested):
        if amount is not None:
            _check(amount)
    if used is None or outstanding is None or requested is None:
        return Projection(unit, None, None)
    total = used + outstanding + requested
    return Projection(unit, total, total <= limit if inclusive else total < limit)


def _check(amount: Amount) -> None:
    if type(amount) is not int and (type(amount) is not float or not math.isfinite(amount)):
        raise ValueError("capacity amounts must be finite")
    if amount < 0:
        raise ValueError("capacity amounts must be nonnegative")
