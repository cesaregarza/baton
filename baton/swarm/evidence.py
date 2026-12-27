"""One read-only account of every planned seat of a saved run, as the `seat-evidence/v1` view.

`view` starts from the record as `receipts.inspect` reads it, so every planned seat is listed, whether or not a
client ran or a launcher lived to print its report. It then joins what the caller already holds: reports that
`recovery.reconcile` returned and pages that `collector.collect` returned. It contacts no host, runs no client,
writes nothing, releases no seat and asks nothing again. The same inputs always give the same view.

Each seat keeps apart how its client ended (`execution`), what it inspected, the writes that were turned away
or blocked, each saved send (`intents`), the posts that are proven (`posts`) and the sends that are not
(`uncertain`). A send the run left `unknown` stays `unknown` under `local`, with what a host showed later
beside it under `host`. A post that a page credits by alias and code alone is listed under `alias_only` and
settles nothing. A message that two seats claim is under `conflicts` for both and is nobody's post.

Nothing is inferred. An empty list is what the evidence holds and never a claim that a seat chose to say
nothing. A null is a value no evidence gave, and `UNAVAILABLE` names what no evidence can give today.

A record of schema `receipts.EVIDENCE` also gives each seat with a log three keys from its optional lines, each
under its own source and none joined to another: `conclusion`, the seat's own word about one post, `observed`,
a trusted adapter's counts of what the client's tools did, and `startup`, the steps of the seat's start.

`offers` is a second read-only view, `offer-observations/v1`, over the same account: one observation for each
target a seat's sealed assignment offered it, in the order offered. It keeps apart being offered a target,
inspecting it, reading it, attempting it and a stored contribution to it, and says a target went unchosen only
on complete proof. `tally` counts the observations of any number of such views once each.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from baton.errors import InvalidRequest
from baton.swarm import collector, receipts, recovery
from baton.swarm.readings import Readings

VIEW = "seat-evidence/v1"
# What neither a record, a reconcile report nor a collected page establishes. A post's `parent`, `references`
# and `resolution` are always null for now, and a result turned away before it was validated has no place among
# the sends in `attempts.ordered`. A record that orders attempts (`receipts.ATTEMPTS`) has them, so the first
# word is left out for it.
UNAVAILABLE = ("pre_validation_attempts", "parent", "references", "resolution")
# A send log that cannot vouch for the whole of what its seat sent. Each is a gap, `send_log_` and the word.
PARTIAL_LOGS = ("incomplete", "failed", "damaged", "missing")
# The only words a view repeats as a host's reason. Any other is `host_error`.
REASONS = recovery.HOST_FAILURES | {
    "not_proven",
    "explicit_request_id",
    "unusable_record",
    "malformed_answer",
    "credential_unavailable",
    "host_error",
}
INSPECTED = ("observation", "message_id", "opening", "inspector", "reply_path")
ATTEMPT = ("attempt", "at", "outcome", "problem", "send")  # one submitted result, in the order it was saved
# How one attempt of a `receipts.DIAGNOSTICS` record ended, from the record alone: the bridge refused the shape,
# the supervisor's check refused a field, the check gave no verdict, the bridge blocked the submission, the
# host refused the send, the host stored it, or nothing saved says. An attempt cut short is `unknown`.
ENDINGS = (
    "bridge_validation",
    "check_failed",
    "check_unavailable",
    "policy_block",
    "host_refused",
    "committed",
    "unknown",
)
# How a seat's one private conclusion reads in a `receipts.EVIDENCE` record: no line holds one, one bound line
# holds it, the one kept is bound to nothing the lines before it prove, or the log holds more than one. Only
# `recorded` shows a word. `absent` is unknown, and never a finding that the seat had nothing to say.
CONCLUSION = ("absent", "recorded", "unbound", "conflicting")
# The spans of a seat's start, each from one of `receipts.MARKS` to another on one clock (`_startup`).
# `provider_preparation` is the provider's own preparation, once for the run and before any seat was planned.
# `preparation` is the launcher's work for one seat between its binding and the call that ran its client: the
# seat's private files, its start marker and the provider building the turn. `until_bridge` is everything from
# that call to the first start of the seat's bridge. It holds the launcher starting the process, the client
# and any wrapper of it, and the bridge's own start up to its first reading, and nothing here tells them apart.
# `identity_check` includes the bridge's local checks of the seat's form and binding beside the host's answer.
STARTUP = {
    "provider_preparation": ("preparing", "prepared"),
    "pool_wait": ("planned", "dispatched"),
    "queue_wait": ("dispatched", "admitted"),
    "identity_binding": ("admitted", "bound"),
    "preparation": ("bound", "invoking"),
    "until_bridge": ("invoking", "bridge_started"),
    "host_connection": ("bridge_started", "host_connected"),
    "catalog_discovery": ("host_connected", "catalog_listed"),
    "identity_check": ("catalog_listed", "identity_confirmed"),
    "first_usable_tool": ("invoking", "serving"),
    "first_call": ("invoking", "first_call"),
    "first_read": ("invoking", "first_read"),
    "invocation": ("invoking", "returned"),
}
OFFERS = "offer-observations/v1"
# What `attention.host_evidence` returns and `offers` reads, and every key of one seat's entry in it: the seat,
# the assignment and revision it was taken for, `seat_state` of the seat as it read then, and what the host
# showed. `stored` is each post the record proves for the seat that the host holds under the seat's alias.
HOST = "host-evidence/v1"
# `identity` is `seat_identity` of the seat: whose alias and code the host looked under. Nothing of an entry is
# used for a seat that now reads as anyone else.
HOSTED = ("seat", "identity", "assignment", "revision", "state", "inspections", "linked", "stored")
# Why a seat's turn is no settled, whole account of what it did with its offers, in the order they are tried.
# `never_started` is the launcher's own word that no client ran, and is the only one that is not uncertain.
HOLDS = (
    "record_damaged",
    "evidence_conflict",
    "never_started",
    "in_flight",
    "interrupted",
    "partial_log",
    "unresolved_effect",
)
# Every `reason` of an observation: one of `HOLDS`, or for a settled turn the first of these that applies.
REASONED = (
    *HOLDS,
    "confirmed",
    "inspected",
    "attempt_unattributed",
    "attempts_unrecorded",
    "read_not_selected",
    "mode_unknown",
    "not_a_choice",
    "selection_conflict",
    "settled_unchosen",
    "exclusive_unchosen",
    "host_unread",
)
COUNTED = ("inspected", "assigned_read", "attempted", "confirmed", "uncertain", "unchosen")  # what `tally` counts
SENT = ("send", "request", "request_id", "digest")  # what ties a reconcile entry to one saved send
SOURCES = ("local_receipt", "host_reconcile", "collected_page")  # what can name a message, in the order listed
BROKEN = (LookupError, TypeError, ValueError, AttributeError)  # what reading a value that is not whole raises


def view(
    value: str | Path,
    *,
    reconciled: Iterable[dict[str, Any]] = (),
    collected: Iterable[dict[str, Any]] = (),
    readings: Readings | None = None,
) -> dict[str, Any]:
    """The `seat-evidence/v1` view of the saved run at `value`, with the host proof the caller already holds.

    `reconciled` are reports from `recovery.reconcile` and `collected` are pages from `collector.collect`, in
    any number and with repeats. `provenance` has one entry for each. Its `use` is `joined`, `unmatched` or
    `malformed_entry` when an entry fit nothing or was not whole while the rest were joined, `failed_page`,
    `run_mismatch`, `workspace_mismatch`, or `malformed` when nothing of it was read. Its `coverage` is
    `complete`, `incomplete` or `failed`, and a page also has its retention `gaps` and `record_changed`.
    A record that cannot be read raises `receipts.Unavailable`, as `receipts.inspect` does.
    Give `readings` to use the inspection pinned by this decision. A changed record then raises OSError.

    A host's `committed` settles a send only under the rules `recovery.reconcile` asks by: the saved request ID,
    its hash and digest, on a seat with its alias, code and start. A seat's `gaps` are `record_damaged`,
    `assignment_missing`, `execution_uncertain`, `send_log_incomplete`, `send_log_failed`, `send_log_damaged`,
    `send_log_missing`, `proof_unmatched`, `proof_malformed`, `proof_conflict` and `inspection_conflict`.

    A record of schema `receipts.ATTEMPTS` also gives each seat `attempts.entries`, `attempts.coverage` and
    `reads`, with the gaps `attempts_unfinished` and `read_conflict`. `attempts.coverage` is `complete` only
    with a `complete` send log, and no entry ever changes with what a host showed.

    A record of schema `receipts.DIAGNOSTICS` gives each entry four more keys: `field`, `check_reason` and
    `cause` as the line that ended the attempt saved them, null where it saved none, and `ending`, one of
    `ENDINGS`. An entry of any earlier record has none of the four, so it says nothing it never held.

    A record of schema `receipts.EVIDENCE` reads as a `DIAGNOSTICS` one, and each seat with a log also has
    `conclusion`, `observed` and `startup` (`_private`). No seat of an earlier record has any of the three.
    None of them changes a gap, a post, an intent or anything else in the view.
    """
    saved = receipts.inspect(value) if readings is None else readings.inspect(value)
    return _project(saved, reconciled, collected)


def _project(
    saved: dict[str, Any], reconciled: Iterable[dict[str, Any]], collected: Iterable[dict[str, Any]]
) -> dict[str, Any]:
    """Fold into a fresh account each time. No host proof carries over to a later view."""
    fold = _Fold(saved)
    asked = [fold.reconciled(report) for report in reconciled]
    read = [fold.collected(page) for page in collected]
    return {
        "view": VIEW,
        "run": fold.run,
        "provenance": {"record": "swarm_inspect", "reconciled": asked, "collected": read},
        "unavailable": list(UNAVAILABLE[fold.ordered :]),
        "released": 0,
        "seats": fold.finish(),
    }


def _seat(run: dict[str, Any], seat: dict[str, Any], assigned: bool, detailed: bool = False) -> dict[str, Any]:
    """One planned seat as the record alone shows it. A value the record does not prove is null.

    `detailed` says the record is of schema `receipts.DIAGNOSTICS`, whose attempts keep `receipts.DETAIL`.
    """
    coverage = seat["send_log"]
    gaps = ["record_damaged"] if run["state"] == "damaged" else []
    if assigned and "assignment_id" not in seat:
        gaps.append("assignment_missing")
    if seat["state"] == "may_have_started":
        gaps.append("execution_uncertain")
    if coverage in PARTIAL_LOGS:
        gaps.append(f"send_log_{coverage}")
    # Only a record that orders attempts has them. Each keeps how it ended locally, whatever a host shows later.
    tries = seat.get("attempts")
    attempts: dict[str, Any] = {"ordered": [send["send"] for send in seat["sends"]], "pre_validation": "unavailable"}
    if tries is not None:
        kept = (*ATTEMPT, *receipts.DETAIL) if detailed else ATTEMPT
        entries = [{name: one.get(name) for name in kept} for one in tries]
        if detailed:  # only such a record says where, why and by what cause, so only its entries name an ending
            statuses = {send["send"]: send["status"] for send in seat["sends"]}
            for entry in entries:
                entry["ending"] = _ending(entry, statuses.get(entry["send"], ""))
        whole = "complete" if coverage == "complete" else "incomplete"
        attempts |= {"pre_validation": "recorded", "entries": entries, "coverage": whole}
        if any(one["outcome"] == "interrupted" for one in tries):
            gaps.append("attempts_unfinished")
    trusted = (*receipts.WORK, "alias", "code", "policy_revision", receipts.SELECTION)
    return {
        "seat": seat["seat"],
        "run": run["id"],
        "workspace": run["workspace"],
        **{name: seat.get(name) for name in trusted},
        "form": {"type": seat["result_type"], "version": seat["result_version"]} if "result_type" in seat else None,
        "coverage": coverage or "no_log",
        # How the client ended, from the launcher's own lines. `start` is the digest its start marker carries.
        "execution": {
            "state": seat["state"],
            "start": seat["assignment"],
            **{name: seat.get(name) for name in ("outcome", "reason", "seconds", "settled")},
        },
        "inspections": [{name: looked.get(name) for name in INSPECTED} for looked in seat.get("inspections", ())],
        "attempts": attempts,
        # Each exact assigned read, apart from the inspections. Absent for a record that saves none.
        **({} if tries is None else {"reads": seat["reads"]}),
        **({"early_sends": seat["early_sends"]} if "early_sends" in seat else {}),
        "rejected": seat.get("rejected"),  # null for a seat with no result form
        "blocked_writes": seat.get("blocked_writes"),  # null when the record holds no such line
        "intents": [
            {
                **{name: send[name] for name in ("send", "at", "request", "digest")},
                "form": "validated" if "payload" in send else None,  # it passed its form. A commit is a post
                "local": send["status"],
                "stage": send["stage"],
                "refusal": send.get("refusal"),
                "message_id": send.get("message_id"),
                "host": None,
            }
            for send in seat["sends"]
        ],
        "posts": [],
        "uncertain": [],
        "alias_only": [],
        "conflicts": [],
        "gaps": gaps,
    }


def _private(held: dict[str, Any]) -> dict[str, Any]:
    """The three keys a seat of a `receipts.EVIDENCE` record has from its optional lines, each under its source.

    `conclusion` is the seat's own word and no one else's: `source` is `worker`, `state` one of `CONCLUSION`,
    and `code`, `message_id` and `opening` are set only for `recorded`. `refused` counts the conclusions its
    bridge turned away, of which nothing is kept. `observed` is each count a trusted adapter gave, with null
    for a number it did not prove. A source's action that two lines give is left out. `startup` is `_startup`.
    """
    kept = held["conclusions"]
    state = CONCLUSION[1] if [one["bound"] for one in kept] == [True] else CONCLUSION[2 if len(kept) == 1 else 3]
    shown = kept[0] if kept and state == CONCLUSION[1] else {}
    conclusion: dict[str, Any] = {"source": "worker", "state": state if kept else CONCLUSION[0]}
    conclusion |= {"code": shown.get("conclusion"), "message_id": shown.get("message_id")}
    conclusion |= {"opening": shown.get("opening")}
    names = ("source", "action", "requested", "failed", "returned")
    given = Counter((line["source"], line["action"]) for line in held["observed"])
    counts = [{name: line.get(name) for name in names} for line in held["observed"]]
    return {
        "conclusion": conclusion | {"refused": held["refused_conclusions"]},
        "observed": [line for line in counts if given[line["source"], line["action"]] == 1],
        "startup": _startup(held),
    }


def _startup(held: dict[str, Any]) -> dict[str, Any]:
    """The steps of one seat's start, from its `mark` and `span` lines. A null is a span that was not measured.

    `counts` is how many readings each step has, so a bridge that a client started twice counts two starts
    and two listings of the host's tools. `seconds` is each span of `STARTUP`, and only when every reading of
    the seat names one clock and the two are in order. `clock` is `one`, `mixed` or `none`. `client` is each
    of `receipts.SPANS` the client's own adapter measured on the client's clock, which compares with no span
    here. Nothing in it is a cost, a bill or a saving.

    No line says which process read a step, so a span is measured only where that cannot matter. A step of
    the launcher's must be read exactly once. A span between two steps of a bridge needs one `bridge_started`
    in the log and one reading of each step, so the steps of a bridge that failed are never joined to those of
    one started after it, and such a span is null. A span from a launcher's step to a bridge's ends at the
    earliest reading of that step, which is one moment however many bridges there were.
    """
    marks = held["marks"]
    clocks = {mark["clock"] for mark in marks}
    read = Counter(mark["phase"] for mark in marks)
    first: dict[str, int] = {}
    for mark in marks if len(clocks) == 1 else ():
        first[mark["phase"]] = min(mark["ticks"], first.get(mark["phase"], mark["ticks"]))
    bridge = receipts.BRIDGE_MARKS

    def between(start: str, end: str) -> float | None:
        once = read[start] == 1 and (read[end] == 1 or (end in bridge and start not in bridge))
        if not once or (start in bridge and read[bridge[0]] != 1):
            return None
        known = start in first and end in first and first[end] >= first[start]
        return round((first[end] - first[start]) / 1e9, 6) if known else None

    given = Counter(span["phase"] for span in held["spans"])
    client = {span["phase"]: span["seconds"] for span in held["spans"] if given[span["phase"]] == 1}
    return {
        "clock": "one" if len(clocks) == 1 else "mixed" if clocks else "none",
        "counts": {phase: sum(mark["phase"] == phase for mark in marks) for phase in receipts.MARKS},
        "seconds": {name: between(*ends) for name, ends in STARTUP.items()},
        "client": {phase: client.get(phase) for phase in receipts.SPANS},
    }


def _ending(entry: dict[str, Any], status: str) -> str:
    """One of `ENDINGS` for an attempt, from how it ended and the local status of the send it was bound to.

    Only what the run itself saved is read, so an `unknown` send stays `unknown` whatever a host showed later.
    """
    if entry["outcome"] == "rejected":
        checked = {"failed_check": "check_failed", "check_unavailable": "check_unavailable"}
        return checked.get(entry["problem"], "bridge_validation")
    if entry["outcome"] == "blocked":
        return "policy_block"
    stored = dict.fromkeys(collector.COMMITTED, "committed") | {"refused": "host_refused"}
    return stored.get(status, "unknown")  # an attempt with no end has no send, and so no status


def _gap(seat: dict[str, Any], word: str) -> None:
    if word not in seat["gaps"]:
        seat["gaps"].append(word)


def _worst(words: set[str]) -> str:
    """How an input was used, from how each of its entries was."""
    return next((word for word in ("malformed_entry", "unmatched") if word in words), "joined")


def _inspections(seats: dict[int, dict[str, Any]]) -> None:
    """Mark each seat that holds an observation which two receipts give differently, inspector included.

    And each seat that read a post which two receipts, its own or another seat's, give another place or text.
    """
    told: dict[str, set[tuple[Any, ...]]] = {}
    for seat in seats.values():
        for looked in seat["inspections"]:
            told.setdefault(looked["observation"], set()).add(tuple(looked[name] for name in INSPECTED[1:4]))
    shown: dict[str, set[tuple[Any, ...]]] = {}  # each post an exact read returned, by every place and text given
    for seat in seats.values():
        for read in seat.get("reads", ()):
            shown.setdefault(read["message_id"], set()).add((read["seq"], read["content"]))
    for seat in seats.values():
        if any(len(told[looked["observation"]]) > 1 for looked in seat["inspections"]):
            _gap(seat, "inspection_conflict")
        if any(len(shown[read["message_id"]]) > 1 for read in seat.get("reads", ())):
            _gap(seat, "read_conflict")


class _Fold:
    """The view as it is built: each planned seat, the record it was read from and every claim to a message."""

    def __init__(self, saved: dict[str, Any]) -> None:
        self.run = {name: saved["run"][name] for name in ("id", "workspace", "state", "damaged_records", "agents")}
        if "pipeline" in saved["run"]:
            self.run["pipeline"] = saved["run"]["pipeline"]
        self.ordered = "record_schema" in saved["run"]  # the record orders attempts, so they are not unavailable
        self.digest = collector.record_digest(saved)
        assigned = any("assignment_id" in seat for seat in saved["seats"])
        self.raw: dict[int, dict[str, Any]] = {seat["seat"]: seat for seat in saved["seats"]}
        detailed = saved["run"].get("record_schema") in receipts.DETAILED
        self.seats = {number: _seat(self.run, seat, assigned, detailed) for number, seat in self.raw.items()}
        for number, seat in self.raw.items():  # only a seat of an `EVIDENCE` record with a log has any
            self.seats[number] |= _private(seat["evidence"]) if "evidence" in seat else {}
        # Each seat's claims by message ID: the sends and sources that name it and every place given for it.
        self.claims: dict[int, dict[str, dict[str, Any]]] = {number: {} for number in self.raw}
        self.stray: set[str] = set()  # messages a page shows under an author that is not the seat it points at
        for number, seat in self.raw.items():
            for send in seat["sends"]:
                if send["status"] in collector.COMMITTED:
                    self._claim(number, send["message_id"], "local_receipt", send["send"])

    def _claim(self, number: int, message_id: str, source: str, send: str | None = None, place: Any = None) -> None:
        claim = self.claims[number].setdefault(message_id, {"sends": [], "sources": set(), "places": set()})
        claim["sources"].add(source)
        if send is not None and send not in claim["sends"]:
            claim["sends"].append(send)
        if place is not None:
            claim["places"].add(place)

    def _scope(self, header: dict[str, Any]) -> str | None:
        """Why a report or page is not this run's, by the run and workspace it names. None when it is."""
        if header["id"] != self.run["id"]:
            return "run_mismatch"
        if self.run["workspace"] is None or header["workspace"] != self.run["workspace"]:
            return "workspace_mismatch"
        return None

    def _entry(self, join: Callable[[int, dict[str, Any], Any], str], listed: Any, item: Any) -> str:
        """Join one entry of a report or page. One that fits nothing, or is not whole, is a gap on its seat alone."""
        number = listed.get("seat") if isinstance(listed, dict) else None
        if type(number) is not int:
            return "malformed_entry"
        if number not in self.seats:
            return "unmatched"
        try:
            word = join(number, listed, item)
        except BROKEN:
            word = "malformed_entry"
        if word != "joined":
            _gap(self.seats[number], "proof_" + word.removesuffix("_entry"))
        return word

    def reconciled(self, report: Any) -> dict[str, Any]:
        """Join one reconcile report, entry by entry, and say how it was used and whether it covers every send."""
        try:
            if report["schema"] != receipts.SCHEMA or not isinstance(report["seats"], list):
                raise ValueError("no report")
            place, failure = report["page"], report["host"]["failure"]
            whole = (place["offset"], place["next_offset"], failure) == (0, None, None)
            outside = self._scope(report["run"])
        except BROKEN:
            return {"use": "malformed", "coverage": None}
        if outside:
            return {"use": outside, "coverage": None}
        words = set()
        for listed in report["seats"]:
            sends = listed.get("sends") if isinstance(listed, dict) else None
            for send in sends if isinstance(sends, list) else [None]:
                words.add(self._entry(self._answer, listed, send))
        return {"use": _worst(words), "coverage": "complete" if whole else "incomplete"}

    def _answer(self, number: int, listed: dict[str, Any], send: Any) -> str:
        """Join what a host showed for one send to that send, only where `recovery.reconcile` could have asked.

        The answer must be the host's bare `unknown` with a reason, or exactly the proof `recovery.proven` takes.
        The entry must repeat the saved send's key, request hash, request ID and digest under the seat's own alias
        and code, and the record must have left that send `unknown`. A `committed` also needs `recovery.usable`:
        a request ID the bridge made and a seat that started. A later `unknown` never takes back a `committed`,
        and two answers that differ prove neither.
        """
        raw, host = self.raw[number], send["host"]
        asked = {"workspace": self.run["workspace"], "seat_alias": listed["alias"], "seat_code": listed["code"]}
        asked |= {name: send[name] for name in ("request_id", "digest")}
        if host.keys() == {"status", *recovery.FOUND}:
            if recovery.proven({**host, **asked}, asked) != host:
                raise ValueError("no proof")
            proof = dict(host)
        elif host.keys() == {"status", "reason"} and host["status"] == "unknown" and isinstance(host["reason"], str):
            proof = {"status": "unknown", "reason": host["reason"] if host["reason"] in REASONS else "host_error"}
        else:
            raise ValueError("no answer")
        found = [place for place, one in enumerate(raw["sends"]) if all(one[name] == send[name] for name in SENT)]
        own = (raw["alias"], raw["code"]) == (listed["alias"], listed["code"])
        if not own or not found or raw["sends"][found[0]]["status"] != "unknown":
            return "unmatched"
        if proof["status"] == "committed" and not recovery.usable(raw, raw["sends"][found[0]], asked):
            return "unmatched"
        intent = self.seats[number]["intents"][found[0]]
        if intent["host"] is None or intent["host"]["status"] == "unknown":
            intent["host"] = proof
        elif proof["status"] == "committed" and intent["host"] != proof:
            intent["host"] = {"status": "conflict"}
            _gap(self.seats[number], "proof_conflict")
        return "joined"

    def collected(self, page: Any) -> dict[str, Any]:
        """Join one collected page, post by post, and keep what it says of its own coverage.

        `collector.total` refuses anything that is not a whole page, and only that check is taken from it. A page
        that is incomplete, has retention gaps or read another state of the record is still joined, and says so.
        """
        try:
            collector.total([page])
            thread, coverage = page["conversation_id"], page["coverage"]
            if not recovery.CONVERSATION_ID.fullmatch(thread):
                raise ValueError("no thread")
            outside = self._scope(page["run"])
            changed = page["run"]["record_digest"] != self.digest
        except (InvalidRequest, *BROKEN):
            return {"use": "malformed", "coverage": None}
        if outside:
            return {"use": outside, "coverage": None}
        credited = [(listed, post) for listed in page["seats"] for post in listed["posts"]]
        words = {self._entry(self._credit, listed, (thread, post)) for listed, post in credited}
        mismatched = page["uncredited"]["mismatched_seat"]
        self.stray.update(post["message_id"] for post in mismatched)
        status = coverage["status"]
        used = {"use": "failed_page" if status == "failed" else _worst(words), "coverage": status}
        # Of a gap only its two checked numbers are kept, and of a mismatched post only that there was one.
        used["gaps"] = [{name: gap[name] for name in ("from_seq", "to_seq")} for gap in coverage["gaps"]]
        return used | {"mismatched_seat": len(mismatched), "record_changed": changed}

    def _credit(self, number: int, listed: dict[str, Any], item: Any) -> str:
        """Take one credited post as a claim to its message, with its place. It settles no send by itself."""
        (thread, post), raw = item, self.raw[number]
        own = (raw["alias"], raw["code"])
        if None in own or own != (listed["alias"], listed["code"]):
            return "unmatched"
        message_id = post["message_id"]
        if not receipts.MESSAGE_ID.fullmatch(message_id):
            raise ValueError("no message")
        local = "local_receipt" in self.claims[number].get(message_id, {}).get("sources", ())
        if post["evidence"] == "committed_id" and not local:
            return "unmatched"  # an ID the page says the seat's log held, which the record read now does not hold
        self._claim(number, message_id, "collected_page", place=(thread, post["seq"]))
        return "joined"

    def finish(self) -> list[dict[str, Any]]:
        """Sort every send and claim into each seat's posts, uncertain sends, alias-only posts and conflicts."""
        for number, seat in self.seats.items():
            for intent in seat["intents"]:
                host = intent["host"] or {}
                if host.get("status") == "committed":
                    place = (host["conversation_id"], host["seq"])
                    self._claim(number, host["message_id"], "host_reconcile", intent["send"], place)
                elif intent["local"] == "unknown":
                    reason = host.get("reason", host.get("status"))
                    seat["uncertain"].append({"send": intent["send"], "stage": intent["stage"], "host": reason})
        holders = Counter(message_id for claims in self.claims.values() for message_id in claims)
        for number, seat in self.seats.items():
            for message_id, claim in self.claims[number].items():
                self._list(seat, message_id, claim, holders[message_id] > 1 or message_id in self.stray)
            _in_order(seat)
        _inspections(self.seats)
        return list(self.seats.values())

    def _list(self, seat: dict[str, Any], message_id: str, claim: dict[str, Any], contested: bool) -> None:
        """List one claim once. Two seats' message is neither's post, and two places for a message are none."""
        places = claim["places"]
        [place] = places if len(places) == 1 else [(None, None)]
        entry = {"workspace": self.run["workspace"], "message_id": message_id, "sends": claim["sends"]}
        entry |= {"sources": [source for source in SOURCES if source in claim["sources"]]}
        entry |= {"conversation_id": place[0], "seq": place[1]}
        if contested or len(places) > 1:
            _gap(seat, "proof_conflict")
        if contested:
            seat["conflicts"].append(entry)
        elif claim["sends"]:
            seat["posts"].append(entry | dict.fromkeys(("parent", "references", "resolution")))
        else:
            seat["alias_only"].append({name: entry[name] for name in ("message_id", "conversation_id", "seq")})


def _in_order(seat: dict[str, Any]) -> None:
    """Put a seat's posts in the order of the first send that names each."""
    order = [intent["send"] for intent in seat["intents"]]
    seat["posts"].sort(key=lambda post: order.index(post["sends"][0]))


def offers(
    value: str | Path,
    *,
    reconciled: Iterable[dict[str, Any]] = (),
    collected: Iterable[dict[str, Any]] = (),
    host: dict[str, Any] | None = None,
    exclusive: bool = False,
) -> dict[str, Any]:
    """The `offer-observations/v1` view of the saved run at `value`: what became of each target a seat was offered.

    It reads `view` of the same inputs and nothing else, so it contacts no host, writes nothing and releases
    nothing. A seat's sealed assignment is a reservation, and its `targets`, in their sealed order, are what it
    was offered. Each reservation has `workspace`, `run`, `seat`, `assignment`, `revision`, `mode`, its
    `observations` and `unoffered`, the posts the seat inspected that its assignment did not name. A seat whose
    binding the record does not prove has no observations and the `reason` `binding_unproven`, since nothing
    shows what it was offered. An observation has these keys.

    - `workspace`, `run`, `seat`, `assignment`, `revision`, `target`: which offer this is. `position` counts
      the targets from 1 in the sealed order. `mode` is the supervisor's `selection`, or null. Neither is
      evidence of what the seat did.
    - `inspected` is true when a receipt of this seat names the target, from its own log or from `host`.
      `inspected_by` lists which, `receipt` and `host`, so an inspection the host kept and whose reply was
      lost stays. `openings` are the openings those receipts name, in order, and `opening` the one opening
      when there is exactly one. No opening is ever taken from the board as it is now.
    - `assigned_read` is true when the seat's log holds an exact read of the target. It is no inspection.
    - `confirmed` is true when `host` shows a stored post of this seat that replies to the target or names it
      in `references`. `attempted` is true then too. Neither is ever taken from a post's place or a target's.
    - `selected` is true when the target is inspected or confirmed, false when it is unchosen, else null.
    - `uncertain` is true when the seat's turn is no settled, whole account: its `reason` is one of `HOLDS`
      other than `never_started`.
    - `unchosen` is true only for a `choice` seat whose turn is settled with whole evidence, for a target with
      no inspection, read, attempt or contribution, and with proof that covers what the record cannot:
      `host` for this seat, which lists every inspection the host kept for its alias, or `exclusive` with
      exactly one other target of the seat known selected. It is false everywhere else, which says only that
      it is not proven.
    - `reason` is one word of `REASONED` for how far the observation can be trusted.

    A false `inspected`, `assigned_read`, `attempted` or `confirmed` is a proven negative: the turn is settled
    and whole, or never started, and for an inspection or a contribution `host` covers the seat. A null is
    unknown. A true one is kept whatever became of the client afterwards.

    `host` is what `attention.host_evidence` returned for this record on the host that served it, or None.
    It is used only whole: of version `HOST`, with the seal `host_seal` gives it, for this run and workspace,
    and with every seat's entry in the one shape (`_host`). Anything else is not used at all, and `host` then
    reads `mismatched`. Each seat's entry is then held to that seat (`_joined`). One for another assignment or
    revision is not used. One taken of another state of the seat, as before its turn settled or before a
    recovery, or one that lacks an inspection or a stored post the record proves, still gives what it shows
    and proves no negative. One that the record contradicts is not used, and the seat's observations read
    `evidence_conflict`. `host` reads `partial` when any entry was held back in one of those ways, and
    `joined` otherwise.

    `exclusive` is the caller's own statement that a `choice` seat of this run could select at most one of its
    targets. Nothing here checks it. A seat with more than one target known selected contradicts it: every
    observation of that seat is then `uncertain`, and none of them is unchosen by any proof. Nothing here
    schedules, releases, scores or retries anything.
    """
    seen = view(value, reconciled=reconciled, collected=collected)
    word, hosted = _host(host, seen["run"])
    held = {seat["seat"]: _proven(seat) for seat in seen["seats"]}
    joined: list[Joined] = []
    for seat in seen["seats"]:
        foreign = {name for number, names in held.items() if number != seat["seat"] for name in names}
        joined.append(_joined(seat, hosted.get(seat["seat"]), foreign))
    wholes = [whole for _, whole, _ in joined]
    if any(seat["seat"] in hosted and not whole for seat, whole in zip(seen["seats"], wholes, strict=True)):
        word = "partial"
    made = [_reservation(seat, one, exclusive is True) for seat, one in zip(seen["seats"], joined, strict=True)]
    return {
        "view": OFFERS,
        "run": seen["run"],
        "exclusive": exclusive is True,
        "host": word,
        "released": 0,
        "reservations": made,
    }


def seat_state(seat: dict[str, Any]) -> str:
    """A digest of one seat of `view` as it reads now: its binding, how it ended, its log and every proof joined.

    `attention.host_evidence` keeps it beside what the host showed for the seat, and `offers` takes that as the
    host's whole account only of a seat that still reads the same.
    """
    return receipts.prompt_digest(receipts.written(seat) or "")


def seat_identity(seat: dict[str, Any]) -> str | None:
    """A digest of who one seat of `view` is: its workspace, run, number, alias and code. None without an alias.

    It does not change with how the seat's turn went or with what was later proven of it, so it ties what a
    host showed under an alias to that same alias and code whenever the record is read. A record whose saved
    alias or code has changed gives another, and a seat that was never bound gives none.
    """
    named = [seat[name] for name in ("workspace", "run", "seat", "alias", "code")]
    spelled = None if None in named else receipts.written(["baton-swarm-seat-identity-v1", *named])
    return None if spelled is None else receipts.prompt_digest(spelled)


def host_seal(found: dict[str, Any]) -> str | None:
    """What a host's evidence holds as `seal`: a digest of everything else in it. None when it has no one spelling."""
    spelled = receipts.written({name: value for name, value in found.items() if name != "seal"})
    return None if spelled is None else receipts.prompt_digest(spelled)


def _host(host: Any, run: dict[str, Any]) -> tuple[str, dict[int, dict[str, Any]]]:
    """How a caller's host evidence is used, and each seat's entry of it when it is whole and this run's.

    The words are `none`, `joined` and `mismatched`. Whole means the version this Baton reads, the seal over
    everything in it, and every entry with exactly the keys of `HOSTED`, IDs of the checked shapes and a seat
    that no other entry names. Anything less gives no entry at all, since part of an account proves no absence.
    """
    if host is None:
        return "none", {}
    try:
        sealed = host["evidence"] == HOST and host["seal"] is not None and host["seal"] == host_seal(host)
        ours = run["workspace"] is not None and (host["workspace"], host["run"]) == (run["workspace"], run["id"])
        listed = {one["seat"]: one for one in host["seats"] if _hosted(one)}
        if not (sealed and ours and isinstance(host["seats"], list) and len(listed) == len(host["seats"])):
            raise ValueError("no account")
    except BROKEN:
        return "mismatched", {}
    return "joined", listed


def _hosted(one: Any) -> bool:
    """Whether one seat's entry of a host's evidence has exactly its keys, each of the one kind it may be."""
    if not isinstance(one, dict) or one.keys() != set(HOSTED) or type(one["seat"]) is not int:
        return False
    post, observation = receipts.FIELDS["message_id"], receipts.FIELDS["observation"]
    looked, linked, stored = one["inspections"], one["linked"], one["stored"]
    if not (isinstance(looked, list) and isinstance(linked, dict) and isinstance(stored, list)):
        return False
    names = {"observation", "message_id", "opening"}
    shaped = all(isinstance(row, dict) and row.keys() == names for row in looked)
    shaped = shaped and all(observation(row["observation"]) and post(row["message_id"]) for row in looked)
    shaped = shaped and all(post(row["opening"]) for row in looked) and all(map(post, stored))
    replies = all(isinstance(posts, list) and posts and all(map(post, posts)) for posts in linked.values())
    named = isinstance(one["state"], str) and isinstance(one["identity"], str)
    return shaped and replies and all(map(post, linked)) and named


def _proven(seat: dict[str, Any]) -> set[str]:
    """The observations and stored posts the record itself proves are this seat's."""
    return {one["observation"] for one in seat["inspections"]} | {post["message_id"] for post in seat["posts"]}


Joined = tuple[dict[str, Any] | None, bool, bool]


def _joined(seat: dict[str, Any], held: dict[str, Any] | None, foreign: set[str]) -> Joined:
    """One seat's entry of the host's evidence as far as it may be used: the entry, whether it is whole, a clash.

    An entry for another identity (`seat_identity`), assignment or revision is no entry, so nothing it shows
    is credited to the seat. One is whole, and so proves what the host does
    not hold, only when it was taken of the seat as it reads now (`seat_state`) and shows every inspection and
    every stored post the record proves for the seat. One that is not whole keeps what it shows and proves no
    absence. A clash is an entry the record contradicts: an observation of the seat's that the host gives
    another post or opening, or an observation or linked post that the record proves is another seat's. Such
    an entry is not used, and the seat's account is then no settled one.
    """
    if held is None or seat["assignment_id"] is None:
        return None, False, False
    # What a host showed under one alias and code is nothing of a seat the record now gives another, or none.
    if held["identity"] != seat_identity(seat):
        return None, False, False
    if (held["assignment"], held["revision"]) != (seat["assignment_id"], seat["assignment_version"]):
        return None, False, False
    kept = {one["observation"]: (one["message_id"], one["opening"]) for one in held["inspections"]}
    local = {one["observation"]: (one["message_id"], one["opening"]) for one in seat["inspections"]}
    linked = {post for posts in held["linked"].values() for post in posts}
    if any(kept.get(name, place) != place for name, place in local.items()) or (kept.keys() | linked) & foreign:
        return None, False, True
    stored = {post["message_id"] for post in seat["posts"]}
    whole = held["state"] == seat_state(seat) and local.keys() <= kept.keys() and stored <= set(held["stored"])
    return held, whole, False


def _hold(seat: dict[str, Any]) -> str | None:
    """Why a seat's turn is no settled, whole account of what it did, as one of `HOLDS`. None when it is one."""
    gaps, execution = set(seat["gaps"]), seat["execution"]
    outcome, reason = execution["outcome"], execution["reason"]
    unstarted = outcome in ("not_started", "refused") or reason in ("local_setup", "client_not_started")
    tested = (
        ("record_damaged" in gaps, HOLDS[0]),
        (bool(gaps & {"proof_conflict", "inspection_conflict", "read_conflict"} or seat["conflicts"]), HOLDS[1]),
        (unstarted and execution["state"] != "may_have_started", HOLDS[2]),
        (outcome is None or execution["state"] == "may_have_started", HOLDS[3]),
        (outcome != "completed", HOLDS[4]),
        (seat["coverage"] != "complete", HOLDS[5]),
        (bool(seat["uncertain"]) or "attempts_unfinished" in gaps, HOLDS[6]),
    )
    return next((word for failed, word in tested if failed), None)


def _reservation(seat: dict[str, Any], joined: Joined, exclusive: bool) -> dict[str, Any]:
    """One seat's reservation: an observation for each target its sealed assignment offered, in that order.

    `joined` is `_joined` for the seat: the host's entry as far as it may be used, whether it is the host's
    whole account of the seat as it reads now, and whether the record contradicts it. What an entry shows is
    kept. Only a whole one proves that the host holds no inspection or contribution.
    """
    targets = seat["targets"]
    held, whole, clash = joined
    hold = _hold(seat)
    if clash and hold != HOLDS[0]:  # the host and the record disagree about this seat, so neither settles it
        hold = HOLDS[1]
    looked = [(one["message_id"], one["opening"], "receipt") for one in seat["inspections"]]
    looked += [(one["message_id"], one["opening"], "host") for one in (held["inspections"] if held else ())]
    linked = held["linked"] if held else {}
    # A negative holds for a turn that is settled and whole, and for one the launcher itself says never ran.
    settled, unstarted = hold is None, hold == HOLDS[2]
    # Without the host's whole account, only a seat with no post of any kind is known to have contributed nowhere.
    covered = whole or not (seat["posts"] or seat["alias_only"] or linked)
    tried = seat["attempts"].get("entries")
    # A try the record cannot tie to a target: a result or write that came to nothing, or a send not stored.
    refused = any(one["local"] == "refused" for one in seat["intents"])
    stray = bool(seat["rejected"] or seat["blocked_writes"] or refused)
    stray = stray or any(one["outcome"] != "intent_saved" for one in tried or ())
    base = {"workspace": seat["workspace"], "run": seat["run"], "seat": seat["seat"]}
    base |= {"assignment": seat["assignment_id"], "revision": seat["assignment_version"]}
    made = []
    for position, target in enumerate(targets or (), 1):
        openings = list(dict.fromkeys(opening for post, opening, _ in looked if post == target))
        sources = list(dict.fromkeys(source for post, _, source in looked if post == target))
        confirmed = True if target in linked else False if unstarted or (settled and covered) else None
        # A record that does not order attempts can hold a try it never saved, so it proves no absence of one.
        idle = unstarted or (settled and confirmed is False and tried is not None and not stray)
        found = {
            "target": target,
            "position": position,
            "mode": seat[receipts.SELECTION],
            "opening": openings[0] if len(openings) == 1 else None,
            "openings": openings,
            "offered": True,
            "inspected": True if sources else False if unstarted or (settled and whole) else None,
            "inspected_by": sources,
            "assigned_read": _read(seat, target, settled, unstarted),
            "attempted": True if confirmed else False if idle else None,
            "confirmed": confirmed,
            "uncertain": not (settled or unstarted),
        }
        made.append(base | found)
    _choose(made, hold, whole, exclusive, tried is not None)
    named = set(targets or ())
    beyond = list(dict.fromkeys((post, opening) for post, opening, _ in looked if post not in named))
    return {
        **base,
        "mode": seat[receipts.SELECTION],
        "reason": "binding_unproven" if targets is None else hold,
        "observations": made,
        "unoffered": [{"target": post, "opening": opening} for post, opening in beyond],
    }


def _read(seat: dict[str, Any], target: str, settled: bool, unstarted: bool) -> bool | None:
    """Whether the seat's log holds an exact read of `target`. A log that saves none proves no absence of one."""
    if any(read["message_id"] == target for read in seat.get("reads", ())):
        return True
    return False if unstarted or (settled and "reads" in seat) else None


def _choose(made: list[dict[str, Any]], hold: str | None, hosted: bool, exclusive: bool, ordered: bool) -> None:
    """Give each observation of one seat its `selected`, `unchosen` and `reason`, from what the others hold.

    A target is unchosen only when the turn is settled and whole, the seat had a choice and the target has no
    inspection, read or contribution. It then needs one of two proofs. The host's own account covers the
    seat, shows no inspection of the target and no post that links to it, and the record shows the seat tried
    nothing it cannot place. Or the caller's exclusive rule applies and exactly one other target of the seat
    is known selected. `hosted` says the host's account is its whole one of the seat as it reads now.

    Two selected targets of a `choice` seat under the exclusive rule contradict it. Then neither proof stands,
    the host's included: no target of the seat is unchosen, each one not selected reads `selection_conflict`,
    and every observation of the seat is `uncertain`. What was selected stays selected.
    `ordered` says the record orders attempts, and one that does not can never show that nothing was tried.
    """
    chosen = sum(bool(one["inspected"] or one["confirmed"]) for one in made)
    for one in made:
        picked = bool(one["inspected"] or one["confirmed"])
        clash = exclusive and chosen > 1 and one["mode"] == "choice"
        free = hold is None and one["mode"] == "choice" and not picked and one["assigned_read"] is not True
        free = free and not clash
        by_host = free and hosted and (one["inspected"], one["confirmed"], one["attempted"]) == (False, False, False)
        by_rule = free and exclusive and chosen == 1
        proven = by_host or by_rule
        tested = (
            (hold is not None, hold),
            (one["confirmed"] is True, "confirmed"),
            (picked, "inspected"),
            (clash, "selection_conflict"),
            (one["assigned_read"] is True, "read_not_selected"),
            (one["mode"] is None, "mode_unknown"),
            (one["mode"] != "choice", "not_a_choice"),
            (by_host, "settled_unchosen"),
            (by_rule, "exclusive_unchosen"),
            (one["attempted"] is None, "attempt_unattributed" if ordered else "attempts_unrecorded"),
        )
        one["selected"] = True if picked else False if proven else None
        one["unchosen"] = bool(proven)
        one["uncertain"] = bool(one["uncertain"] or clash)
        one["reason"] = next((word for applies, word in tested if applies), "host_unread")


def tally(*offered: dict[str, Any]) -> dict[str, Any]:
    """Count the observations of any number of `offers` views, each offer once however often it is given.

    An offer is one target of one seat of one run of one workspace. The same observation given twice counts
    once. Two that differ for one offer, as a view from before a recovery beside one from after it, are counted
    under `differing` and nowhere else, so pass one view of each run. `targets` has, for each target, how many
    offers named it and how many of those are true for each of `COUNTED`. A null counts as nothing.
    """
    found: dict[tuple, dict[str, Any] | None] = {}
    for one in offered:
        for reservation in one["reservations"]:
            for seen in reservation["observations"]:
                key = (seen["workspace"], seen["run"], seen["seat"], seen["target"])
                found[key] = seen if found.get(key, seen) == seen else None
    counted: dict[str, dict[str, int]] = {}
    for key, seen in found.items():
        if seen is not None:
            counts = counted.setdefault(key[3], {"offers": 0, **dict.fromkeys(COUNTED, 0)})
            counts["offers"] += 1
            for name in COUNTED:
                counts[name] += seen[name] is True
    differing = sum(seen is None for seen in found.values())
    return {"view": OFFERS, "offers": len(found) - differing, "differing": differing, "targets": counted}
