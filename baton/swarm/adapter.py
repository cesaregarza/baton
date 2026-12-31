"""The supported way for a trusted local supervisor to shape and watch an assigned launch.

    class Mine(LaunchAdapter):
        def seat(self, plan):
            return Seat(brief="Reply in the thread you were given", policy=Policy("rules-3", tools=[...]))

        def observe(self, event):
            print(event)

    launcher.launch(host, bearer, ..., assignments="tasks.json", adapter=Mine())

An adapter is code the launching program wrote and runs in its own process. `seat` is called once for each
seat, before a record is made, the host is asked anything or a prompt is digested. It gives that seat's brief
and its `Policy`. `observe` is told each step of each seat as the launcher takes it. `docs/swarm-adapters.md`
is the guide.

The brief is words after the seat's assignment in its prompt. It is never saved or printed. A policy's
`revision` is saved beside the seat's assignment ID, version and targets, and nothing else of the policy is.

A seat may also have a `ResultForm` from `baton.swarm.results`. It then posts one validated result and has no
free-form send. The form's name and version are saved beside the policy's revision.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any

from baton.errors import InvalidRequest
from baton.swarm import rollout
from baton.swarm.assignments import Assignment
from baton.swarm.bridge import TOOLS
from baton.swarm.policy import OUTCOME, Policy
from baton.swarm.receipts import EVIDENCE, SCHEMA, SELECTION, SELECTIONS
from baton.swarm.results import TOOL, ResultForm, bind

# Raised when `seat`, `observe`, an event or a `Policy` field changes meaning. An adapter names the one it knows.
INTERFACE = 1
MAX_BRIEF = rollout.MAX_BRIEF
BRIEF = "\nYour brief:\n{brief}\n"
# What a seat with a form is told. These are the exact words every form has had, and a prompt's digest seals
# them. Only a form that names its kinds adds `ResultForm.terms` after them: its kinds and its corrections.
RESULT = f"\nPost only through {TOOL}, which takes your assignment's one result.\n"
# Every step `observe` is told, in the order a seat can reach them. docs/swarm-adapters.md gives their fields.
EVENTS = ("planned", "queued", "admitted", "cancelled", "bound", "starting", "outcome")


@dataclass(frozen=True)
class SeatPlan:
    """What the launcher knows of one seat when it asks the adapter about it."""

    run: str
    seat: int
    agents: int
    workspace: str
    assignment: Assignment
    # Present for the trusted admission check on a pipeline, after routing and before a start.
    provider: str | None = None
    model: str | None = None


@dataclass(frozen=True)
class Recovery:
    """Opt an assigned launch into recovery. Set `resume` to its run ID only to continue that same record.

    `account` is the supervisor's stable, non-secret account reference. `authorize` checks current authority
    for one seat while it holds queue capacity. Optional `before_start` checks again after the provider
    builds the turn, before process creation. Only True grants either step. See docs/swarm-resume.md.
    """

    account: str
    authorize: Callable[[SeatPlan], bool]
    resume: str | None = None
    before_start: Callable[[SeatPlan], bool] | None = None
    _waiting: Callable[[], bool] | None = None
    _spawn: Callable[[], AbstractContextManager[bool]] | None = None


class SeatRefused(Exception):
    """On a recoverable run, an explicit refusal of just this seat in `authorize` or `observe`."""


@dataclass(frozen=True)
class Seat:
    """What an adapter gives one seat. All are optional, and a form needs a policy beside it.

    `selection` is the supervisor's own word on how the seat comes to its question. `choice` means the seat
    could pick among several, and `assigned` means it was given the one. It describes the opportunity to
    choose and nothing the seat then did. Left out, a record says nothing and every report reads `unknown`.
    """

    brief: str | None = None
    policy: Policy | None = None
    form: ResultForm | None = None
    selection: str | None = None

    def prompt(self) -> str:
        """What follows the seat's assignment in its prompt."""
        told = RESULT if self.form else ""
        if self.form and self.form.kinds is not None:  # opted in, so no other seat's prompt or digest changes
            told += self.form.terms() + "\n"
        return told + (BRIEF.format(brief=self.brief.strip()) if self.brief else "")

    def identity(self) -> dict[str, Any]:
        """What a receipt says of this seat: its policy's revision, its form's name and version, its selection."""
        revision = {"policy_revision": self.policy.revision} if self.policy else {}
        declared = {SELECTION: self.selection} if self.selection is not None else {}
        return revision | (self.form.identity() if self.form else {}) | declared


class LaunchAdapter:
    """Subclass this and pass an instance to `launcher.launch(adapter=...)`. The defaults change nothing."""

    interface = INTERFACE

    def seat(self, plan: SeatPlan) -> Seat:
        """The brief and policy of one seat. Called in seat order, before anything is made or asked."""
        return Seat()

    def observe(self, event: dict[str, Any]) -> None:
        """Take one lifecycle event. Calls come one at a time. Raise to say the event was not kept.

        A seat's `starting` is told on the thread that then calls the launch's client for that seat's `turn`,
        before that call. So a provider object of your own can learn which seat a `turn` is for from what
        `observe` left in a `threading.local`.
        """


def seats(
    adapter: Any,
    run: str,
    workspace: str,
    work: tuple[Assignment, ...],
    recorded: bool = False,
    schema: int = SCHEMA,
) -> tuple[Seat, ...]:
    """Ask a compatible adapter about every seat, and refuse an answer the launcher cannot apply.

    A result form needs a `recorded` run, since the seat's send log is what counts its results. `schema` is
    the one that record is written in. A form that names its `kinds` or its check's `reasons` is refused under
    a schema that would not seal or keep them (`ResultForm.record_schema`). So is a policy that names
    `report_outcome` on a run whose record would keep no conclusion (`receipts.EVIDENCE`).
    """
    known = getattr(adapter, "interface", None) == INTERFACE
    if not (known and all(callable(getattr(adapter, name, None)) for name in ("seat", "observe"))):
        raise InvalidRequest(
            f"this launch adapter is not written for interface {INTERFACE} of baton.swarm.adapter; "
            "give it `interface`, `seat` and `observe` as LaunchAdapter has them"
        )
    made = []
    for number, assignment in enumerate(work, 1):
        own = adapter.seat(SeatPlan(run, number, len(work), workspace, assignment))
        brief, policy = getattr(own, "brief", None), getattr(own, "policy", None)
        if not isinstance(own, Seat) or not (policy is None or isinstance(policy, Policy)):
            raise InvalidRequest(f"the launch adapter must return a Seat for seat {number}, with a Policy or none")
        if brief is not None and not (isinstance(brief, str) and brief.strip() and len(brief) <= MAX_BRIEF):
            raise InvalidRequest(f"the brief of seat {number} must be 1 to {MAX_BRIEF} characters that are not blank")
        if policy is not None and policy.tools is not None and not policy.tools <= {*TOOLS, OUTCOME}:
            raise InvalidRequest(f"the policy of seat {number} names a tool that no swarm seat is offered")
        if policy is not None and policy.offers(OUTCOME) and not (recorded and schema >= EVIDENCE):
            raise InvalidRequest(
                f"the policy of seat {number} offers {OUTCOME}, which needs a recorded launch with "
                f"record_schema {EVIDENCE}"
            )
        if own.selection is not None and not (isinstance(own.selection, str) and own.selection in SELECTIONS):
            raise InvalidRequest(f"the selection of seat {number} must be one of {', '.join(SELECTIONS)}, or None")
        if own.form is not None:
            bind(own.form, policy, workspace, assignment.identity())
            if not recorded or not own.form.runnable():
                raise InvalidRequest(
                    f"the result form of seat {number} needs a recorded launch and a check that can run"
                )
            if schema < own.form.record_schema():
                raise InvalidRequest(
                    f"the result form of seat {number} names kinds or reasons, which need "
                    f"record_schema {own.form.record_schema()} or later"
                )
        made.append(own)
    return tuple(made)


class Reporter:
    """Tells the adapter each step, one at a time. By default a lost event stops delivery across seats.

    `tell` returns whether the adapter kept the event. The launcher takes a False before a start as a reason
    not to start. A False after a start changes nothing that already happened, and the launch reports it.
    """

    def __init__(self, adapter: Any, run: str, recovery: Recovery | None = None) -> None:
        self.adapter, self.run, self.delivered = adapter, run, True
        self.recovery = recovery
        self.halted = threading.Event()
        self.refused: set[int] = set()
        self._lock = threading.Lock()

    def authorize(self, plan: SeatPlan, *, starting: bool = False) -> bool:
        """Serialize the supervisor's decision with its events. A missing grant closes admission."""
        with self._lock:
            if self.halted.is_set() or plan.seat in self.refused:
                return False
            try:
                if self.recovery is not None:
                    check = self.recovery.before_start if starting else self.recovery.authorize
                    if check is not None and check(plan) is True:
                        return True
            except SeatRefused:
                self.refused.add(plan.seat)
                return False
            except Exception:
                pass
            self.halted.set()
            return False

    def tell(self, event: str, seat: int, **fields: Any) -> bool:
        if self.adapter is None:
            return True
        with self._lock:
            if self.delivered and seat not in self.refused:
                try:
                    self.adapter.observe({"event": event, "run": self.run, "seat": seat, **fields})
                except Exception as error:
                    if self.recovery is not None and isinstance(error, SeatRefused):
                        self.refused.add(seat)
                        return False
                    self.delivered = False
                    self.halted.set()
            return self.delivered and seat not in self.refused

    def report(self) -> dict[str, Any]:
        if self.recovery is not None:
            return {
                "lifecycle": {
                    "delivered": self.delivered and not self.refused,
                    "refused": sorted(self.refused),
                    "halted": self.halted.is_set(),
                }
            }
        return {} if self.adapter is None else {"lifecycle": {"delivered": self.delivered}}
