"""Counts and timings of the steps of isolated seats' starts, over any number of saved runs. It only reads.

    python -m baton.swarm.startup LABEL RECORD [RECORD ...]

A run that asked for `receipts.EVIDENCE` keeps readings of `baton.monotonic` at the steps of each seat's start
(`receipts.MARKS`), and whatever durations the client's own adapter gave (`receipts.SPANS`). `summary` folds the
`startup` of every seat of the records given, as `evidence.view` reads it, into counts, medians and tails.

It separates what is otherwise easy to add up wrongly. `worker_seconds` is the time clients' processes ran,
added over seats, so two seats that ran side by side count twice. A seat whose client never started adds
nothing to it. It is null when no client's run was measured, and when any client that may have run was not
measured, so a time that is missing never reads as zero. `elapsed_seconds` is each run from its first reading to
its last on one clock, added over runs. `billing` is always null: nothing here measures a cost. A span that
was not measured is counted under `unknown` and is never a zero. A step read more than once for a seat, as when
a client starts its bridge twice, is counted under `repeated`. A span between two steps of a bridge is then
unknown, since no reading says which start it belongs to (`evidence._startup`).

The label is the caller's own word for where the numbers came from, such as `fixture results`, and is printed
with them. The summary holds counts, seconds and fixed words. It names no seat, alias, path or post.
"""

from __future__ import annotations

import json
import math
import os
import statistics
import sys
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from baton.swarm import evidence, receipts

SUMMARY = "startup-summary/v1"
TAIL = 0.9  # the share of measured seats at or under `p90`, by nearest rank


def summary(records: Iterable[str | Path], label: str = "unlabelled") -> dict[str, Any]:
    """The `startup-summary/v1` of the saved runs at `records`, under the caller's `label`.

    `counts` has, for each step, how many seats read it at all, how many readings there are and how many seats
    read it more than once. `seconds` has each span of `evidence.STARTUP`, and `client` each of
    `receipts.SPANS`, as `measured`, `unknown`, `median`, `p90` and `max`. A record that cannot be read and a
    seat with no such readings, as every seat of an earlier schema, are counted and add nothing else.
    """
    seats: list[dict[str, Any]] = []
    outcomes: Counter[str] = Counter()
    read = unreadable = unmeasured = 0
    elapsed: list[float | None] = []
    worked: list[float | None] = []  # the measured run of each client that may have run, None where not measured
    for record in records:
        try:
            seen = evidence.view(record)
            marks = [seat.get("evidence", {}).get("marks", ()) for seat in receipts.inspect(record)["seats"]]
        except receipts.Unavailable:
            unreadable += 1
            continue
        read += 1
        elapsed.append(_elapsed([mark for seat in marks for mark in seat]))
        for seat in seen["seats"]:
            outcomes[seat["execution"]["outcome"] or "none"] += 1
            unmeasured += "startup" not in seat
            seats += [seat["startup"]] if "startup" in seat else []
            if not _never_ran(seat["execution"]):  # a client that never started worked no time, whatever was read
                worked.append(seat["startup"]["seconds"]["invocation"] if "startup" in seat else None)
    known = [one for one in elapsed if one is not None]
    ran = [one for one in worked if one is not None]
    return {
        "summary": SUMMARY,
        "label": label,
        "records": {"read": read, "unreadable": unreadable},
        "seats": {"measured": len(seats), "unmeasured": unmeasured, "outcomes": dict(sorted(outcomes.items()))},
        "clocks": dict(sorted(Counter(seat["clock"] for seat in seats).items())),
        "counts": {phase: _counted([seat["counts"][phase] for seat in seats]) for phase in receipts.MARKS},
        "seconds": {name: _spread([seat["seconds"][name] for seat in seats]) for name in evidence.STARTUP},
        "client": {phase: _spread([seat["client"][phase] for seat in seats]) for phase in receipts.SPANS},
        "worker_seconds": round(sum(ran), 6) if ran and len(ran) == len(worked) else None,
        "elapsed_seconds": round(sum(known), 6) if known and len(known) == len(elapsed) else None,
        "billing": None,
    }


def _never_ran(execution: dict[str, Any]) -> bool:
    """Whether the launcher's own lines say no client ran for a seat, and nothing suggests one may have."""
    outcome, reason = execution["outcome"], execution["reason"]
    unstarted = outcome in ("not_started", "refused") or reason in ("local_setup", "client_not_started")
    return execution["state"] in ("untouched", "admitted") or (unstarted and execution["state"] != "may_have_started")


def _elapsed(marks: list[dict[str, Any]]) -> float | None:
    """One run from its first reading to its last, in seconds, or None unless every reading names one clock."""
    if not marks or len({mark["clock"] for mark in marks}) != 1:
        return None
    ticks = [mark["ticks"] for mark in marks]
    return round((max(ticks) - min(ticks)) / 1e9, 6)


def _counted(readings: list[int]) -> dict[str, int]:
    return {
        "seats": sum(one > 0 for one in readings),
        "readings": sum(readings),
        "repeated": sum(one > 1 for one in readings),
    }


def _spread(values: list[float | None]) -> dict[str, Any]:
    """How many seats measured a span, how many did not, and the median, tail and most of those that did."""
    known = sorted(one for one in values if one is not None)
    spread: dict[str, Any] = {"measured": len(known), "unknown": len(values) - len(known)}
    if not known:
        return spread | {"median": None, "p90": None, "max": None}
    tail = known[max(math.ceil(TAIL * len(known)) - 1, 0)]
    return spread | {"median": round(statistics.median(known), 6), "p90": tail, "max": known[-1]}


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) < 2:
        print("usage: python -m baton.swarm.startup LABEL RECORD [RECORD ...]", file=sys.stderr)
        return 2
    print(json.dumps(summary([os.path.abspath(path) for path in arguments[1:]], arguments[0]), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
