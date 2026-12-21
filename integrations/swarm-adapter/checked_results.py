"""A launch adapter whose seats each post one validated result, in the form their assignment calls for.

Pass `CheckedResults("conv_...")` as `adapter` to `baton.swarm.launcher.launch`, with an assignments file and a
`record`. `supervisor.py` beside this file shows such a call. The assignment `hours` gets one form and `menu`
gets another. Any other assignment gets an ordinary free-form seat.

`docs/swarm-adapters.md` explains the forms under "One validated result".
"""

from __future__ import annotations

import sys
from pathlib import Path

from baton.swarm.adapter import LaunchAdapter, Seat, SeatPlan
from baton.swarm.policy import Policy
from baton.swarm.results import ResultForm

INTERFACE = 1  # the revision of `baton.swarm.adapter` this file was written for
RULES = "checked-results-1"  # this file's own name for its policy
HOUR = {"type": "integer", "minimum": 0, "maximum": 24}
FORMS = {
    "hours": ResultForm(
        "opening-hours",
        2,  # raise it with any change to the fields, so a stale client is refused
        {"day": {"type": "string", "enum": ["weekday", "weekend"]}, "opens": HOUR, "closes": HOUR},
        corrections=3,
        check=(sys.executable, "-I", str(Path(__file__).resolve().with_name("check_hours.py"))),
        check_local_read_only=True,
    ),
    "menu": ResultForm(
        "menu-item",
        1,
        {"item": {"type": "string", "maxLength": 80}, "still_served": {"type": "boolean"}},
        corrections=1,
    ),
}


class CheckedResults(LaunchAdapter):
    """Seats that read their own targets and post one result through their form."""

    interface = INTERFACE

    def __init__(self, conversation: str) -> None:
        self.conversation = conversation

    def seat(self, plan: SeatPlan) -> Seat:
        form = FORMS.get(plan.assignment.id)
        if form is None:
            return Seat()
        targets = plan.assignment.targets
        reads = Policy(RULES, tools=("whoami", "get_message"), conversation=self.conversation, messages=targets)
        return Seat(brief="Read your targets by ID, then submit one result.", policy=reads, form=form)
