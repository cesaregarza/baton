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
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from baton.errors import InvalidRequest
from baton.swarm import collector, receipts, recovery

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
SENT = ("send", "request", "request_id", "digest")  # what ties a reconcile entry to one saved send
SOURCES = ("local_receipt", "host_reconcile", "collected_page")  # what can name a message, in the order listed
BROKEN = (LookupError, TypeError, ValueError, AttributeError)  # what reading a value that is not whole raises


def view(
    value: str | Path, *, reconciled: Iterable[dict[str, Any]] = (), collected: Iterable[dict[str, Any]] = ()
) -> dict[str, Any]:
    """The `seat-evidence/v1` view of the saved run at `value`, with the host proof the caller already holds.

    `reconciled` are reports from `recovery.reconcile` and `collected` are pages from `collector.collect`, in
    any number and with repeats. `provenance` has one entry for each. Its `use` is `joined`, `unmatched` or
    `malformed_entry` when an entry fit nothing or was not whole while the rest were joined, `failed_page`,
    `run_mismatch`, `workspace_mismatch`, or `malformed` when nothing of it was read. Its `coverage` is
    `complete`, `incomplete` or `failed`, and a page also has its retention `gaps` and `record_changed`.
    A record that cannot be read raises `receipts.Unavailable`, as `receipts.inspect` does.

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
    """
    fold = _Fold(receipts.inspect(value))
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
        self.ordered = "record_schema" in saved["run"]  # the record orders attempts, so they are not unavailable
        self.digest = collector.record_digest(saved)
        assigned = any("assignment_id" in seat for seat in saved["seats"])
        self.raw: dict[int, dict[str, Any]] = {seat["seat"]: seat for seat in saved["seats"]}
        detailed = saved["run"].get("record_schema") == receipts.DIAGNOSTICS
        self.seats = {number: _seat(self.run, seat, assigned, detailed) for number, seat in self.raw.items()}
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
