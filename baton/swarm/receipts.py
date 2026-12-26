"""Opt-in durable receipts for one swarm run, and the offline read of them.

A run's record is one private directory that the launcher makes and that holds one run. The launcher appends
to `run.jsonl`. It opens `sends-<seat>.jsonl` before a seat's client can start and closes it after the turn.
In between, the seat's bridge appends each `send_message` call there. Beside the log the launcher makes an
empty `intact-<seat>`. A bridge that cannot keep its log removes that marker, which needs no room on the
disk, and the launcher and the reader take its absence as failure. Every line is one JSON object, written
whole under a lock and synced before the step it announces.

A launch with an assignments file marks its plan with a digest of each seat's binding, and saves one `bound`
line for each seat straight after the plan, all in one write. Each holds its seat's number and that seat's
assignment ID, version and targets. Its `assigned` line also holds the digest of each seat's whole prompt.
A seat that a launch adapter gave a policy also has that policy's revision in its `bound` line and its digest.
So does a seat with a result form, for the form's name and version. Its send log also holds one `rejected`
line for each result its bridge turned away, and the digest of the exact text of the one it forwarded.

A seat whose supervisor declared how it came to its question has that `selection` in its `bound` line and its
digest, under its own name. A send log also holds one `inspected` line for each `inspect_open_post` the host
answered with its receipt, and one `blocked` line for each call to a tool that writes which was refused or is not
known to have been made. Its closing line then counts those two kinds of line, so a log that lost one is not whole.
A Baton from before these lines counts them as damage, so a record that holds them is read with this version.

A launch that asks for schema `ATTEMPTS` marks its plan and each `opened` line with it, and each `bound` line
carries a digest of the policy and form in that seat's private file. A seat's bridge then saves an `attempt`
line when a submitted result arrives, before it waits or validates, and the `rejected`, `blocked` or `intent`
line that ends the submission names that attempt. An intent is saved only for an attempt still unfinished under
the same lock. It saves a `read` line for each `get_message` by ID of a post the record assigns the seat, with
the post, its place and a digest of the text that came back. The closing line of such a log always counts its
notes and its attempts and seals a digest of the lines before it. A Baton from before this schema refuses such
a plan, so it reads nothing of the record, and a record of schema 1 is written and read as it always was.

A launch that asks for schema `DIAGNOSTICS` gets all of that, and its bridges also say where and why. A
`rejected` line names the `field` that was refused, a fixed part of a result or a field of the form by its
place (`FIELD`), and, when the seat's check gave one the form declares, the `check_reason` from `REASONS`. A
`blocked` line that ends an attempt gives its `cause` from `BLOCKS`. Each is a word from a fixed list, so a
line holds no name or word of a form's, a check's or a model's, and one with any other value is damaged and
never echoed. A bridge saves a field or reason only when the seat's sealed form has it. A log of any other
schema that holds one is damaged, and a Baton from before the schema refuses the plan.

A launch that asks for schema `EVIDENCE` gets all of that, and its send logs may also hold the lines of
`OPTIONAL`. A `concluded` line is the one private conclusion a seat left through its bridge, a word from
`CONCLUSIONS` bound to a post the same log shows the seat read or inspected. An `observed` line is a count a
trusted adapter gave of what a client's tools did, a `mark` line one reading of `baton.monotonic` at a step of
a seat's start, and a `span` line a duration the client's own adapter measured. None of them is part of the
strict account: no count or digest of the closing line covers one, and one that is missing, damaged or out
of place is left out and reads as unknown. So they can never make a whole log partial or a stored send
uncertain. In a log of any other schema such a line is damage, and a Baton from before the schema refuses
the plan.

Only numbers, digests, identifiers of a checked shape and words from fixed lists are written. A line that is
not exactly one of the known events, or that does not follow from the lines before it, is counted as damaged
on the way back in and is never echoed. A record holds no prompt, message text, login, binding, host address
or error text.

`inspect` only reads. It contacts no host, runs no client and replays nothing.
"""

from __future__ import annotations

import fcntl
import functools
import hashlib
import json
import os
import re
import secrets
import stat
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from baton import datadir, events, monotonic
from baton.config import ROLE_NAME, ConfigError
from baton.messages.content import new_request_id
from baton.swarm import rollout as allocation
from baton.swarm.policy import CONVERSATION_ID, REVISION

SCHEMA = 1
# The schema a launch must ask for by name. Its send logs order every submitted result as an attempt, saved
# before it is validated, and hold a receipt for each exact assigned read. Only a reader that knows it reads it.
ATTEMPTS = 2
# `ATTEMPTS`, with the field and reason of each rejected result and the cause of each blocked attempt (`DETAIL`).
# It is asked for by name too, and a Baton that lists only the two before it refuses the record whole.
DIAGNOSTICS = 3
# `DIAGNOSTICS`, whose send logs may also hold the optional private lines of `OPTIONAL`: a seat's one conclusion,
# an adapter's counts of what a client's tools did, and readings of the steps of a seat's start. Asked for by
# name like the two before it, and a Baton that does not list it refuses the record whole.
EVIDENCE = 4
SCHEMAS = (SCHEMA, ATTEMPTS, DIAGNOSTICS, EVIDENCE)  # what this Baton reads, and so the only schemas it will write
# The schemas whose send logs order attempts and whose plans seal each seat's private limits.
ORDERED = (ATTEMPTS, DIAGNOSTICS, EVIDENCE)
# The schemas whose send logs keep `DETAIL` on the line that ends an attempt.
DETAILED = (DIAGNOSTICS, EVIDENCE)
RUN_LOG = "run.jsonl"
SEND_LOG = re.compile(r"sends-([1-9][0-9]{0,2})\.jsonl")
MARKER = re.compile(r"intact-([1-9][0-9]{0,2})")
MAX_LOG = 64 * 1024 * 1024
MAX_SEATS = allocation.MAX_SEATS
OUTCOMES = ("completed", "failed", "timed_out", "interrupted", "not_started", "refused")
SEND_STATUSES = ("confirmed", "replayed", "refused", "unknown")
# How far an `unknown` send is known to have come, as its bridge saved it: the host was called and no reply
# came back, or a reply came that proves nothing. Both mean the post may be on the board.
SEND_STAGES = ("no_reply", "unusable_reply")
# The only words a record gives as a reason. Anything else a host or a client says is replaced by one of them.
FAILURES = frozenset(
    {
        "turn_failed",
        "client_exit_status",
        "no_completed_turn",
        "client_not_started",
        "classification_failed",
        "output_limit",
        "local_setup",
        "withheld",
        "other",
    }
)
SEAT_REFUSALS = frozenset(
    {"forbidden", "limit_exceeded", "rate_limited", "invalid_request", "unauthorized", "host_unreachable", "host_error"}
)
RECOVERY_REFUSALS = SEAT_REFUSALS | {"insufficient_scope"}
SHARED_BIND_REFUSALS = frozenset({"unauthorized", "forbidden", "limit_exceeded", "rate_limited", "insufficient_scope"})
# The host's refusals of `send_message` that mean it stored nothing.
SEND_REFUSALS = frozenset(
    {
        "invalid_request",
        "idempotency_conflict",
        "request_too_old",
        "forbidden",
        "forbidden_field",
        "conversations_disabled",
        "unknown_conversation",
        "not_a_participant",
        "conversation_rate_limited",
        "unknown_message",
        "unknown_role",
        "insufficient_scope",
        "limit_exceeded",
        "rate_limited",
    }
)
# The limits a guest post can hit. The host names which beside `limit_exceeded`.
POST_LIMITS = ("posts_per_alias", "posts_per_credential")
# What a newer host's `resolution` argument may ask for.
RESOLUTIONS = ("open", "resolve", "reopen")
MESSAGE_ID = re.compile(r"msg_[a-f0-9]{16}")
REQUEST_ID = re.compile(r"[0-9]{8}T[0-9]{6}Z-[a-f0-9]{12}")  # the format of a request ID the host or a bridge makes
# Every key the host's receipt for a stored conversation post may hold.
RECEIPT = frozenset({"message_id", "conversation_id", "seqs", "request_id", "created", "resolution", "references"})
# Every key of the host's receipt for a stored direct message, all of them always there.
DIRECT_RECEIPT = frozenset({"message_id", "seq", "request_id", "created"})
LOCK_WAIT = 5.0  # seconds a writer waits for another writer's one line before it gives up
# One seat's own work on an assigned run, under the names every report uses. The supervisor chooses the ID.
WORK = ("assignment_id", "assignment_version", "targets")
# The names a launch adapter's supervisor gave the rules and the result form one seat ran under. Each is saved
# only for a seat that has one.
POLICY = ("policy_revision", "result_type", "result_version")
# What a launch adapter's supervisor may say of how a seat came to its question: it had a choice of them, or was
# given one. It is saved under its own name, only for a seat that has it, and a seat without it reads as unknown.
SELECTION = "selection"
SELECTIONS = ("choice", "assigned")
# The opaque ID the host gives a recorded inspection of an open post (`baton.messages.inspections`).
OBSERVATION = re.compile(r"obs_[a-f0-9]{32}")
# Why a bridge turned a submitted result away. `baton.swarm.results` holds a value to its form in these words.
PROBLEMS = (
    "unreadable",
    "repeated_key",
    "wrong_type",
    "missing",
    "unexpected_field",
    "not_allowed",
    "out_of_range",
    "blank",
    "too_long",
    "invalid_text",
    "failed_check",
    "check_unavailable",
)
# Where a result was refused, as a `DIAGNOSTICS` log saves it: the whole result, one of its fixed parts, or a
# field of the supervisor's form by its place among the form's field names in sorted order, from 1 to
# `results.MAX_FIELDS`. No name is saved, the form's own or any other, so a line can hold no word of anyone's.
FIELD = re.compile(r"result|version|kind|subject|uncertainty|reason|fields(?:\.([1-9]|1[0-9]|20))?")
# Every reason a check may give for a field it refuses. A form declares the ones its check uses, and no other
# word is saved or read back as one.
REASONS = (
    "ambiguous",
    "duplicate",
    "incomplete",
    "inconsistent",
    "out_of_scope",
    "stale",
    "unsupported",
    "unverified",
    "other",
)
# Why a bridge blocked a submitted result before it read it: one is posted or may be, no correction is left, or
# the run's record does not assign the seat that result.
BLOCKS = ("settled", "spent", "misbound")
# What one attempt counts as spent when it ends the submitting under a form that names its kinds: more than
# any form's corrections.
NO_MORE = 10**6
# What only a `DIAGNOSTICS` log holds, on the line that ends an attempt. `check_reason` is a word from `REASONS`
# that the seat's form declares and its check gave. An attempt without one of these says nothing of it, and
# that is unknown.
DETAIL = ("field", "check_reason", "cause")
# Whether a seat's own tools, policy and result form left it a linked answer to a question it inspected.
REPLY_PATHS = ("allowed", "unavailable")
# What a seat may leave as its one private conclusion about a post it read or inspected. Each is the seat's own
# word and proves nothing: not that a tool worked, a page was reached or a post was stored.
CONCLUSIONS = ("unchanged", "insufficient_proof", "already_covered", "out_of_scope", "unable", "other")
# What `SendLog.conclude` answers: the conclusion was saved, it repeats the one saved, it differs from the one
# saved, it names no post this seat's log shows it read or inspected, or this log keeps none.
CONCLUDED = ("recorded", "repeated", "conflict", "unbound", "unavailable")
# Who vouches for an `observed` count: the client's own adapter reading the client's account, or that adapter
# reading a tool's own completion. Neither is the seat's word, and a seat can write neither.
SOURCES = ("provider", "tool")
# What a client's tools can be counted doing. A search that was asked for proves no page was opened.
ACTIONS = ("search", "open", "find")
MAX_COUNT = 10**6  # the most one `observed` line counts of anything
# The steps of a seat's start that are read on `baton.monotonic`. The launcher reads `LAUNCH_MARKS`: the run's
# prompts were settled, the seat's thread began, it held capacity, the host confirmed its alias, its client was
# about to be started, and the client had returned. Each start of the seat's bridge reads the rest: the process
# began, the host answered, the host's tools were listed, the host confirmed the seat's credentials, the
# bridge began to serve, the first call arrived, and the first exact assigned read came back.
#
# `preparing` and `prepared` are read once for the run, around the provider's own preparation, which comes before
# `planned` and is no part of any seat's wait. `invoking` and `returned` are read straight before and after the
# call that ran the client's process, and only for a process that ran.
LAUNCH_MARKS = ("preparing", "prepared", "planned", "dispatched", "admitted", "bound", "invoking", "returned")
BRIDGE_MARKS = (
    "bridge_started",
    "host_connected",
    "catalog_listed",
    "identity_confirmed",
    "serving",
    "first_call",
    "first_read",
)
MARKS = (*LAUNCH_MARKS, *BRIDGE_MARKS)
# The durations only a client's own adapter can give, each on the client's own clock: the outer relay or
# wrapper before the client proper, the client's own setup, and its start to a usable session.
SPANS = ("relay", "native_setup", "session")
MAX_MARKS = 64  # the most `mark` lines the bridges of one seat write, however often a client starts one
MAX_REFUSED = 8  # the most refused conclusions one seat's log notes
# The send log's lines that no count or seal covers, which only an `EVIDENCE` log holds.
OPTIONAL = ("concluded", "observed", "mark", "span")
SPARE_WAIT = 1.0  # seconds an optional line waits for the log's lock before it is given up
# What every `OPTIONAL` line is written after. No other line starts with it, so what is left of an optional line
# that was cut short is told from a mandatory one by its first byte and is left out like any other optional
# line that is not whole. JSON reads past it.
SPARE_LEAD = b" "
ASSIGNMENT_ID = allocation.ASSIGNMENT_ID
MAX_VERSION = allocation.MAX_VERSION
MAX_TARGETS = 20
_DIGEST = re.compile(r"[a-f0-9]{64}")
_MODEL = allocation.MODEL


def _matches(pattern: re.Pattern[str], *, optional: bool = False) -> Any:
    return lambda value: (optional and value is None) or (isinstance(value, str) and bool(pattern.fullmatch(value)))


def _whole(low: int, high: int) -> Any:
    return lambda value: type(value) is int and low <= value <= high


def _one_of(words: Any) -> Any:
    return lambda value: isinstance(value, str) and value in words


def _targets(value: Any) -> bool:
    """A short list of distinct message IDs. It may be empty."""
    listed = isinstance(value, list) and len(value) <= MAX_TARGETS
    return listed and all(_matches(MESSAGE_ID)(target) for target in value) and len(set(value)) == len(value)


def _digests(value: Any) -> bool:
    """One digest for each seat of an assigned run, in seat order."""
    return isinstance(value, list) and 1 <= len(value) <= MAX_SEATS and all(map(_matches(_DIGEST), value))


# Every field a line may hold, with the only shapes it may take.
FIELDS: dict[str, Any] = {
    "at": _matches(re.compile(r"[0-9]{8}T[0-9]{6}Z")),
    "run": _matches(re.compile(r"[a-f0-9]{8}")),
    "event": lambda value: isinstance(value, str) and value in EVENTS,
    "schema": lambda value: type(value) is int and value in SCHEMAS,
    "workspace": _matches(ROLE_NAME, optional=True),
    "provider": _matches(ROLE_NAME, optional=True),
    "model": _matches(_MODEL),
    "rollout": allocation.valid,
    "rollout_digest": _matches(_DIGEST),
    "scope": _matches(_DIGEST),
    "pipeline": _matches(_DIGEST),
    "marker": _matches(_DIGEST),
    "agents": _whole(1, MAX_SEATS),
    "seat": _whole(1, MAX_SEATS),
    "assignment": _matches(_DIGEST),
    "assignment_id": _matches(ASSIGNMENT_ID),
    "assignment_version": _whole(1, MAX_VERSION),
    "targets": _targets,
    "policy_revision": _matches(REVISION),
    "result_type": _matches(REVISION),
    "result_version": _whole(1, MAX_VERSION),
    "selection": _one_of(SELECTIONS),
    "observation": _matches(OBSERVATION),
    "opening": _matches(MESSAGE_ID),
    "inspector": _matches(_DIGEST),
    "reply_path": _one_of(REPLY_PATHS),
    "notes": _whole(0, 10**9),
    "attempt": _whole(1, 10**9),
    "attempts": _whole(0, 10**9),
    "seq": _whole(1, 2**63 - 1),
    "content": _matches(_DIGEST),
    "limits": _matches(_DIGEST),
    "log": _matches(_DIGEST),
    "clock": _matches(_DIGEST),
    "ticks": _whole(0, 2**63 - 1),
    "problem": _one_of(PROBLEMS),
    "field": _matches(FIELD),
    "check_reason": _one_of(REASONS),
    "cause": _one_of(BLOCKS),
    "conclusion": _one_of(CONCLUSIONS),
    "source": _one_of(SOURCES),
    "action": _one_of(ACTIONS),
    "requested": _whole(0, MAX_COUNT),
    "failed": _whole(0, MAX_COUNT),
    "returned": _whole(0, MAX_COUNT),
    "phase": _one_of((*MARKS, *SPANS)),
    "payload": _matches(_DIGEST),
    "bindings": _digests,
    "assignments": _digests,
    "alias": _matches(re.compile(r"swarm-[a-f0-9]{8}-[1-9][0-9]{0,2}")),
    "code": _matches(re.compile(r"[a-f0-9]{4}"), optional=True),
    "outcome": _one_of(OUTCOMES),
    "reason": _one_of(FAILURES | RECOVERY_REFUSALS),
    "seconds": lambda value: type(value) in (int, float) and 0 <= value < 1e9,
    "send": _matches(re.compile(r"[a-f0-9]{16}")),
    "sends": _whole(0, 10**9),
    "request": _matches(_DIGEST),
    "request_id": _matches(REQUEST_ID, optional=True),
    "digest": _matches(_DIGEST),
    "status": _one_of(SEND_STATUSES),
    "stage": _one_of(SEND_STAGES),
    "saves": lambda value: value is True,
    "message_id": _matches(MESSAGE_ID),
    "refusal": _one_of(SEND_REFUSALS),
    "limit": _one_of(POST_LIMITS),
}
# Each event's required fields, then its optional ones. Every line also has `at`, `run` and `event`.
EVENTS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    # An assigned run's plan seals each seat's binding, and its `assigned` line holds each seat's prompt digest.
    "plan": (
        frozenset({"schema", "workspace", "provider", "model", "agents"}),
        frozenset({"bindings", "rollout", "scope", "pipeline"}),
    ),
    "assigned": (frozenset({"assignment"}), frozenset({"assignments", "rollout_digest"})),
    # `limits` is `limits_digest` of the policy and form in the seat's private file, on an `ORDERED` run only.
    "bound": (frozenset({"seat", *WORK}), frozenset({*POLICY, SELECTION, "limits"})),
    "admitted": (frozenset({"seat"}), frozenset()),
    "identity": (frozenset({"seat", "alias", "code"}), frozenset({"inspector"})),
    "starting": (frozenset({"seat", "assignment"}), frozenset({"marker"})),
    "outcome": (frozenset({"seat", "outcome"}), frozenset({"reason", "seconds"})),
    "finished": (frozenset(), frozenset()),
    "aborted": (frozenset(), frozenset()),
    # `saves` on the opening line says each settling result in this log counts only with a `saved` line after it.
    # `schema` is there only as one of `ORDERED`, and marks a log whose submissions are ordered as attempts.
    "opened": (frozenset({"seat"}), frozenset({"saves", "schema"})),
    "saved": (frozenset({"seat", "send"}), frozenset()),
    # Only a seat with a result form has these two: a result that was turned away, and the digest of an accepted one.
    # In an ordered log each also names the `attempt` it ends, which was saved before the result was validated.
    # In a `DIAGNOSTICS` log a rejection also names the `field`, and the `check_reason` when the check gave one.
    "attempt": (frozenset({"seat", "attempt"}), frozenset()),
    "rejected": (frozenset({"seat", "problem"}), frozenset({"attempt", "field", "check_reason"})),
    "intent": (frozenset({"seat", "send", "request", "request_id", "digest"}), frozenset({"payload", "attempt"})),
    # A record from before `stage` has none, and its unknown sends read as `unestablished`.
    # Only a recoverable run saves the host's post limit, and only on a refusal for that limit.
    "result": (frozenset({"seat", "send", "status"}), frozenset({"message_id", "refusal", "limit", "stage"})),
    # `notes` is how many `NOTES` lines the log held when it was closed. Only a log that held a `COUNTED` line has
    # the count, so a log with nothing but `rejected` lines closes as it did before inspections. `clock` and
    # `ticks` are the launcher's reading of `baton.monotonic` once the seat's turn was over, kept only for a log
    # that holds an `inspected` line and only where the machine has such a clock.
    # An `ORDERED` log always closes with `notes`, which may be 0, with `attempts`, the number of its attempts,
    # and with `log`, `log_digest` of every line before the close, so one line put in another's place is seen.
    "closed": (frozenset({"seat", "sends"}), frozenset({"notes", "attempts", "log", "clock", "ticks"})),
    # An inspection of an open post that the host answered with its receipt: the observation's ID, the post, the
    # opening and a digest of the seat's own alias ID. And a call to a tool that writes which was refused, or
    # which is not known to have been made. A record from before either has none. `reply_path` is whether the
    # seat's bridge left it a way to answer that question when it inspected, and is absent when that is unknown.
    "inspected": (frozenset({"seat", "observation", "message_id", "opening", "inspector"}), frozenset({"reply_path"})),
    # In a `DIAGNOSTICS` log, one that ends an attempt also gives its `cause`.
    "blocked": (frozenset({"seat"}), frozenset({"attempt", "cause"})),
    # One `get_message` that the seat's policy held to exact posts, as the host answered it: the post that was
    # asked for, its place and a digest of its text. Only an `ORDERED` log has it. No inspection is one.
    "read": (frozenset({"seat", "message_id", "seq", "content"}), frozenset()),
    # The lines of `OPTIONAL`, in an `EVIDENCE` log only. A `concluded` line with a `conclusion` is the seat's one
    # kept conclusion about `message_id`, at the `opening` it inspected when it inspected one. A bare one notes
    # a conclusion that was refused, and holds nothing of it. `observed` counts one `action` as one `source`
    # saw it, with `failed` and `returned` only where that source can prove them. `mark` is one reading of
    # `baton.monotonic` at one of `MARKS`, and `span` a duration of one of `SPANS` on the client's own clock.
    # A kept conclusion's `assignment` is `binding_digest` of the seat's binding as its bridge read it then. A
    # reader takes the conclusion only while the run's plan still seals that same binding for the seat.
    "concluded": (frozenset({"seat"}), frozenset({"conclusion", "message_id", "opening", "assignment"})),
    "observed": (frozenset({"seat", "source", "action", "requested"}), frozenset({"failed", "returned"})),
    "mark": (frozenset({"seat", "phase", "clock", "ticks"}), frozenset()),
    "span": (frozenset({"seat", "phase", "seconds"}), frozenset()),
}
SEND_EVENTS = (
    *("opened", "attempt", "rejected", "intent", "result", "saved", "closed", "inspected", "blocked", "read"),
    *OPTIONAL,
)
# How an attempt ended, by the line that names it. One that no line names was `interrupted`. A saved intent
# says only that the result passed and was bound to a send. What the host did is that send's own status.
ATTEMPT_ENDS = {"rejected": "rejected", "blocked": "blocked", "intent": "intent_saved"}
# The send log's lines that are no part of any one send. `_noted` reads them.
NOTES = ("rejected", "inspected", "blocked", "read")
# The notes that make a closing line count every note, so a log that lost one of them is not read as whole.
COUNTED = NOTES[1:]
RUN_EVENTS = tuple(name for name in EVENTS if name not in SEND_EVENTS)
# How far a seat has come, by the last of these the launcher saved for it.
STAGES = {"admitted": 1, "identity": 2, "starting": 3}
# The stages at which the launcher can save each outcome. A failure's stages depend on its reason.
ENDS = {"completed": {3}, "timed_out": {3}, "interrupted": {3}, "not_started": {0, 2, 3}, "refused": {1}}
# Outcomes after a start marker that are the launcher's own word that no client ran.
NEVER_RAN = (("not_started", None), ("failed", "client_not_started"))


class Unavailable(ConfigError):
    """The run's record cannot be made, or read, safely."""


def _valid(record: Any) -> bool:
    if not isinstance(record, dict) or not FIELDS["event"](record.get("event")):
        return False
    required, optional = EVENTS[record["event"]]
    required = required | {"at", "run", "event"}
    if not required <= record.keys() <= required | optional:
        return False
    return all(FIELDS[name](value) for name, value in record.items()) and _coherent(record) and _evident(record)


def _evident(record: dict[str, Any]) -> bool:
    """The fields of an `OPTIONAL` line that depend on each other. Every other line passes.

    A kept conclusion names its word and its post, and a bare line names neither and no opening. A count of
    what failed and what returned is never more than what was requested. A mark names a step of `MARKS` and a
    span one of `SPANS`.
    """
    event = record["event"]
    if event == "concluded":
        kept = record.keys() & {"conclusion", "message_id", "opening", "assignment"}
        return not kept or {"conclusion", "message_id"} <= kept
    if event == "observed":
        return record.get("failed", 0) + record.get("returned", 0) <= record["requested"]
    if event in ("mark", "span"):
        return record["phase"] in (MARKS if event == "mark" else SPANS)
    return True


def _plan(record: dict[str, Any]) -> bool:
    if len(record.get("bindings", ())) not in (0, record["agents"]):
        return False
    if "scope" in record or "pipeline" in record:
        if record["schema"] != EVIDENCE or "bindings" not in record:
            return False
        if "rollout" in record and "pipeline" not in record:
            return False
    return "rollout" not in record or (
        record["provider"] == record["model"] == "mixed"
        and record["workspace"] is not None
        and len(record["rollout"]["arms"]) == record["agents"]
    )


def _coherent(record: dict[str, Any]) -> bool:
    """The fields that depend on the outcome or the status beside them."""
    if record["event"] == "outcome":
        reasons = {"refused": RECOVERY_REFUSALS, "failed": FAILURES}.get(record["outcome"])
        return record.get("reason") in reasons if reasons else "reason" not in record
    if record["event"] == "result":
        stored = record["status"] in ("confirmed", "replayed")
        if "stage" in record and record["status"] != "unknown":
            return False
        refused = record["status"] == "refused"
        valid_limit = "limit" not in record or record.get("refusal") == "limit_exceeded"
        return valid_limit and ("message_id" in record) == stored and ("refusal" in record) == refused
    if record["event"] == "plan":
        return _plan(record)
    if record["event"] == "bound":  # a form has a name and a version, and comes only with a policy
        named = record.keys() & set(POLICY)
        return named in (set(), {"policy_revision"}, set(POLICY))
    if record["event"] == "intent":  # a request ID the bridge made is saved beside its own digest
        made = record["request_id"]
        formed = "attempt" not in record or "payload" in record  # only a submitted result is an attempt
        return formed and (made is None or request_hash(made) == record["request"])
    if record["event"] == "opened":
        return "schema" not in record or (record["schema"] in ORDERED and "saves" in record)
    if record["event"] == "rejected":  # a detail is of an attempt, and a check's reason is of the field it refused
        told = record.keys() & set(DETAIL)
        reasoned = "check_reason" not in told or (record["problem"] == "failed_check" and "field" in told)
        return reasoned and (not told or "attempt" in record)
    if record["event"] == "blocked":
        return "cause" not in record or "attempt" in record
    if record["event"] == "closed":  # a count of no notes and a digest are written only beside a count of attempts
        if "attempts" in record:
            return {"notes", "log"} <= record.keys()
        return record.get("notes", 1) > 0 and "log" not in record
    return True


def request_hash(request_id: str) -> str:
    """What a record saves as `request` for a request ID. A made ID is trusted only beside this hash of itself."""
    return hashlib.sha256(request_id.encode()).hexdigest()


class RepeatedKey(ValueError):
    """A JSON object gives a key twice, so it has no one reading."""


def unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """A JSON object's pairs as a dict. A key given twice is refused, where the stock parser keeps the last."""
    made = dict(pairs)
    if len(made) != len(pairs):
        raise RepeatedKey("an object gives a key twice")
    return made


def written(value: Any) -> str | None:
    """One spelling of a JSON value, with each number and truth value kept as its own kind. None if it has none."""
    try:
        return json.dumps(value, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        return None


def _lock(fd: int, mode: int, wait: float = LOCK_WAIT) -> bool:
    """Take the file's lock, or give up after `wait` seconds. A stuck writer never blocks another for good."""
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)


def _append(fd: int, *records: dict[str, Any], lead: bytes = b"") -> None:
    """Write whole lines at once and sync once, under the file's lock. A line torn by an earlier death is closed off.

    `lead` goes before each line. Only an `OPTIONAL` line has one, `SPARE_LEAD`.
    """
    line = b"".join(lead + json.dumps(record, separators=(",", ":")).encode() + b"\n" for record in records)
    size = os.fstat(fd).st_size
    if size and os.pread(fd, 1, size - 1) != b"\n":
        line = b"\n" + line
    if os.write(fd, line) != len(line):
        raise OSError("short write")
    os.fsync(fd)


def _parsed(fd: int) -> tuple[list[dict], int]:
    """A log's well-formed records in order, and how many of its lines are damaged.

    In an `EVIDENCE` log, what an optional write left unfinished is no damage: a line that starts with
    `SPARE_LEAD` and is not JSON, in the log or at its end. What it held is unknown. A line that starts with
    anything else and is not whole is damage in every log, so a mandatory line that was cut short still is.

    The lead governs the whole of such a line. One that is JSON and is no whole `OPTIONAL` line is left out
    too, whatever it holds: another event's name, an unknown one, none, or no object at all. And a line with
    the lead is never read as any other event. One that is a whole line of a mandatory event is damage,
    since no writer makes one, so nothing written as optional can act as a send, a result or a close.
    """
    raw = os.pread(fd, MAX_LOG + 1, 0)
    lines = raw[:MAX_LOG].split(b"\n")
    damaged = int(len(raw) > MAX_LOG)
    last = lines.pop()  # what follows the last newline is a line that was never finished
    records: list[dict] = []
    spared = 0
    for line in lines:
        evident = _schema(records) == EVIDENCE
        framed = evident and line.startswith(SPARE_LEAD)
        try:
            record = json.loads(line, object_pairs_hook=unique_keys)
        except (ValueError, RecursionError):  # not JSON, or nested too deep to read: damaged like any other
            spared += framed
            continue
        named = isinstance(record, dict) and isinstance(record.get("event"), str) and record["event"] in OPTIONAL
        if _valid(record):
            if named or not framed:  # a whole mandatory line under the optional lead is damage, and is not read
                records.append(record)
        elif framed or (evident and named):
            spared += 1  # an optional line that is not whole is left out, and what it held is unknown
    if last and not (_schema(records) == EVIDENCE and last.startswith(SPARE_LEAD)):
        damaged += 1
    return records, damaged + len(lines) - len(records) - spared


def _marked(directory: int | None, seat: int, made: tuple[int, int] | None = None) -> bool:
    """Whether the seat's marker is still an empty private file of one name, and the one `made` if that is known."""
    try:
        if directory is None:
            return False
        found = os.stat(f"intact-{seat}", dir_fd=directory, follow_symlinks=False)
    except OSError:
        return False
    private = stat.S_ISREG(found.st_mode) and stat.S_IMODE(found.st_mode) == 0o600 and found.st_uid == os.geteuid()
    ours = private and found.st_nlink == 1 and found.st_size == 0
    return ours and made in (None, (found.st_dev, found.st_ino))


class _Log:
    """One append-only file of a record. After any failed write it saves nothing more.

    Every write first checks that the open file is still the one its name gives in the record's directory,
    private and with one name, and that the directory is still the private one at the record's path.
    """

    def __init__(self, path: Path, name: str, run: str, making: int = 0) -> None:
        self.path, self.name, self.run = path, name, run
        self._lock = threading.RLock()
        self._fd: int | None = None
        self._directory: int | None = None
        try:
            with datadir.opened(path, create=False) as directory:
                self._fd = datadir.open_file(directory, name, os.O_RDWR | os.O_APPEND | making, directory=path)
                self._directory = os.dup(directory)
                os.fsync(directory)
        except (OSError, datadir.UnsafeDataDir):
            self.close()

    @property
    def saved(self) -> bool:
        return self._fd is not None

    def note(self, event: str, **fields: Any) -> bool:
        """Save one event before the caller acts on it. False means it is not saved and the caller must not act."""
        return self._save(event, fields)

    def _save(self, event: str, fields: dict[str, Any] | list[dict[str, Any]], given: Any = None) -> bool:
        """Append one line. `given` reads the log under the same lock as the append and so decides with it.

        It returns more fields for the line, or None to leave the line unwritten with the log still good.
        An error from it, like any failed write, ends this writer. A list of `fields` is saved as that many
        lines of the one event, in one write with one sync, and all of them or none.
        """
        rows = fields if isinstance(fields, list) else [fields]
        with self._lock:
            try:
                fd = self._fd
                if fd is None or not _lock(fd, fcntl.LOCK_EX):
                    raise OSError("the log is closed, or another writer holds it")
                try:
                    self._checked()  # after the wait for the lock, so the file is judged as it is now
                    more = {} if given is None else given(fd)
                    if more is None:
                        return False
                    stamp = f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}"
                    records = [{"at": stamp, "run": self.run, "event": event, **row, **more} for row in rows]
                    if not all(map(_valid, records)):
                        raise ValueError(event)
                    _append(fd, *records)
                    self._checked()  # and again after the write and sync, before the caller acts on the line
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except (OSError, ValueError):
                self.failed()
                self.close()
                return False
            return True

    def _checked(self) -> int:
        fd, directory = self._fd, self._directory
        if fd is None or directory is None:
            raise OSError("closed")
        held, folder = os.fstat(fd), os.fstat(directory)
        named = os.stat(self.name, dir_fd=directory, follow_symlinks=False)
        private = stat.S_ISREG(held.st_mode) and stat.S_IMODE(held.st_mode) == 0o600 and held.st_uid == os.geteuid()
        in_place = os.path.samestat(held, named) and held.st_nlink == 1 and datadir.same_file(self.path, folder)
        if not (private and in_place and stat.S_IMODE(folder.st_mode) == 0o700):
            raise OSError("the record is no longer the private file its writer opened")
        return fd

    def failed(self) -> None:
        """What a writer does, besides stopping, when a line cannot be saved."""

    def spare(self, event: str, rows: list[dict[str, Any]], given: Any = None) -> bool:
        """Append the lines of one `OPTIONAL` event, or leave the log and this writer exactly as they were.

        `given` decides under the log's lock, as in `_save`, and None from it leaves the lines unwritten. A
        lock that is not free in `SPARE_WAIT` seconds, a line that is not valid and a write that fails all
        give False and nothing else: the writer is not stopped, the seat's marker is not touched and no
        caller may act on the answer. So nothing optional can cost a seat a line it must save.
        """
        with self._lock:
            fd = self._fd
            if fd is None or event not in OPTIONAL or not rows or not _lock(fd, fcntl.LOCK_EX, SPARE_WAIT):
                return False
            try:
                self._checked()
                more = {} if given is None else given(fd)
                if more is None:
                    return False
                stamp = f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}"
                records = [{"at": stamp, "run": self.run, "event": event, **row, **more} for row in rows]
                if not all(map(_valid, records)):
                    return False
                _append(fd, *records, lead=SPARE_LEAD)  # so a write cut short here is never read as damage
            except (OSError, ValueError, TypeError):
                return False
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
            return True

    def close(self) -> None:
        with self._lock:
            for fd in (self._fd, self._directory):
                if fd is not None:
                    os.close(fd)
            self._fd = self._directory = None


def _shared_refusal(sends: list[dict]) -> bool:
    """Only a proven alias limit is local. An older refusal without a limit cannot rule out a shared cap."""
    return any(
        send.get("refusal") in ("insufficient_scope", "rate_limited")
        or (send.get("refusal") == "limit_exceeded" and send.get("limit") != "posts_per_alias")
        for send in sends
    )


class Recorder(_Log):
    """The launcher's side of one run's record. Its lock orders every step, so none uses a closed record."""

    schema = SCHEMA  # `create` sets the one the launch asked for
    rollout_digest: str | None = None
    recoverable = False
    shared_refusal = False

    def __init__(self, path: Path, run: str, *, existing: bool = False) -> None:
        self.previous: dict[int, dict[str, Any]] = {}
        self.inspectors: set[str] = set()
        self._assigned: dict[str, Any] | None = None
        self._markers: dict[int, tuple[int, int]] = {}
        self._active: set[int] = set()
        # Readings of `baton.monotonic` kept for each seat until its send log can take them, on an `EVIDENCE` run.
        self._steps: dict[int, list[tuple[str, tuple[str, int]]]] = {}
        self._planned: tuple[str, int] | None = None
        self._lead: list[tuple[str, tuple[str, int]]] = []  # the run's own readings, which every seat's begin with
        super().__init__(path, RUN_LOG, run, 0 if existing else os.O_CREAT | os.O_EXCL)

    def supervise(self, scope: str, *, recoverable: bool = True) -> str:
        """Lock the original directory until close. A copy cannot serve as a second writable record."""
        try:
            self._checked()
            if self._directory is not None and _lock(self._directory, fcntl.LOCK_EX, 0):
                info = os.fstat(self._directory)
                # A one-shot reservation takes the same lock but has no resume scope in its original plan.
                self.recoverable = recoverable
                return prompt_digest(f"{scope}/{info.st_dev}/{info.st_ino}")
        except OSError:
            pass
        self.close()
        raise Unavailable("the launch record is unavailable or another supervisor holds it")

    @contextmanager
    def lease(self, seat: int, previous: str | None = None) -> Generator[tuple[int, ...]]:
        """Only a read-only, empty marker reaches a child. A surviving child holds its lock until exit.

        On resume, probe the same lock before dispatch and remember the marker for subsequent checks.
        The directory and journal descriptors always stay with the supervisor.
        """
        if not self.recoverable:
            yield ()
            return
        try:
            with self._lock:
                if self._directory is None:
                    raise OSError
                fd = datadir.open_file(
                    self._directory, f"intact-{seat}", os.O_RDONLY | os.O_NONBLOCK, directory=self.path
                )
        except (OSError, datadir.UnsafeDataDir):
            self.close()
            raise Unavailable("cannot open the seat's private marker") from None
        try:
            with self._lock:
                info = os.fstat(fd)
                key = info.st_dev, info.st_ino
                expected = self._markers.get(seat) == key if previous is None else previous == prompt_digest(str(key))
                if not expected or not _marked(self._directory, seat, key) or not _lock(fd, fcntl.LOCK_EX, 0):
                    self.close()
                    raise Unavailable("a client still holds a seat or its marker changed")
                self._markers[seat] = key
            yield (fd,)
        finally:
            os.close(fd)  # no LOCK_UN on a descriptor shared with the client

    def _check_active(self, seat: int) -> None:
        """A running sibling may already have a saved refusal. Read under the same lock as the bridge."""
        if self._directory is None:
            raise Unavailable("the launch record is closed")
        try:
            records, torn = _read(self._directory, f"sends-{seat}.jsonl", self.path, strict=True)
        except (OSError, datadir.UnsafeDataDir):
            raise Unavailable("cannot verify a seat's send log") from None
        sends, damaged, _, _ = _scan(self.run, seat, records)
        if torn or damaged or _schema(records) != self.schema:
            raise Unavailable("a seat has an unsafe send log")
        self.shared_refusal |= _shared_refusal(sends)

    def can_start(self) -> bool:
        """Check all markers and only the still active logs. Settled refusals remain in force."""
        with self._lock:
            try:
                self._checked()
                for seat in self._active:
                    self._check_active(seat)
                if all(_marked(self._directory, seat, key) for seat, key in self._markers.items()):
                    return not self.shared_refusal
            except (OSError, Unavailable):
                pass
            self.close()
            return False

    def reading(self) -> tuple[str, int] | None:
        """One reading of `baton.monotonic` for a caller to hand back, or None on a run that keeps none."""
        return monotonic.now() if self.schema == EVIDENCE else None

    def prepare(self, began: tuple[str, int] | None, ended: tuple[str, int] | None) -> None:
        """Keep the two readings around the provider's own preparation, which is the run's and no seat's.

        It comes before the run is planned, so it is in no seat's wait and in no span that starts at `bound`.
        """
        if self.schema == EVIDENCE and began is not None and ended is not None:
            with self._lock:
                self._lead = [("preparing", began), ("prepared", ended)]

    def ran(self, seat: int, began: tuple[str, int] | None, ended: tuple[str, int] | None) -> None:
        """Keep the readings taken straight before and after the call that ran a seat's client, and save them.

        Only the launcher's call for a process that ran is given here. So a client that was never started has
        neither reading, and nothing a provider does before or after the process is between the two.
        """
        if self.schema == EVIDENCE and began is not None and ended is not None:
            self.mark(seat, "invoking", began)
            self.mark(seat, "returned", ended)
            self._flush(seat)

    def mark(self, seat: int, phase: str, read: tuple[str, int] | None = None) -> None:
        """Keep one reading of `baton.monotonic` for a step of a seat's start. Only an `EVIDENCE` run keeps any.

        `read` is a reading the caller already took. The readings are saved as `mark` lines once the seat's
        send log exists (`_flush`). A machine with no such clock keeps none, and nothing ever waits on one.
        """
        if self.schema != EVIDENCE:
            return
        read = read or monotonic.now()
        if read is None:
            return
        with self._lock:
            planned = self._planned
            if seat not in self._steps and planned is not None:
                self._steps[seat] = [*self._lead, ("planned", planned)]
            self._steps.setdefault(seat, []).append((phase, read))

    def _flush(self, seat: int) -> None:
        """Save the readings kept for a seat as `mark` lines of its send log. No step depends on the answer."""
        if self.schema != EVIDENCE:
            return
        with self._lock:
            kept, self._steps[seat] = self._steps.get(seat, []), []
            marks = [{"phase": phase, "clock": clock, "ticks": ticks} for phase, (clock, ticks) in kept]
            self._spare(seat, "mark", marks)

    def _spare(self, seat: int, event: str, rows: list[dict[str, Any]]) -> bool:
        """Append `OPTIONAL` lines to a seat's send log while it is open. False means none was written.

        Only an `EVIDENCE` log that is not yet closed takes one. A failure changes nothing: this recorder
        goes on, and the seat's log is closed and judged exactly as it would have been.
        """
        if self.schema != EVIDENCE or not rows:
            return False
        with self._lock:
            if not self.saved:
                return False

            def open_(fd: int) -> dict[str, Any] | None:
                records, _ = _parsed(fd)
                closed = any(record["event"] == "closed" for record in records)
                return {} if _schema(records) == EVIDENCE and not closed else None

            log = _Log(self.path, f"sends-{seat}.jsonl", self.run)
            kept = log.spare(event, [{"seat": seat, **row} for row in rows], open_)
            log.close()
            return kept

    def observed(self, seat: int, counts: Any) -> bool:
        """Save a trusted adapter's counts of what a seat's client did, as `observed` lines (`_observations`).

        Called by the launcher with what the launch's client object gave for the turn, before the seat's log
        is closed. Nothing a model sent reaches it. Whatever is not a whole entry in fixed words is left out.
        """
        return self._spare(seat, "observed", _observations(counts))

    def timed(self, seat: int, spans: Any) -> bool:
        """Save the durations a client's own adapter measured for a seat's turn, as `span` lines (`_durations`)."""
        return self._spare(seat, "span", _durations(spans))

    def assign(self, prompt: str, own: list[str] | None = None) -> str:
        """Save the version of the work every seat is given, before any seat is dispatched: a digest, no prompt.

        `own` is an assigned run's digest of each seat's whole prompt, in seat order. A seat's start marker is
        later read against its entry here.
        """
        version = prompt_digest(prompt)
        fields: dict[str, Any] = {"assignments": own} if own else {}
        if self.rollout_digest is not None:
            fields["rollout_digest"] = self.rollout_digest
        if self._assigned is not None:
            if self._assigned["assignment"] != version or self._assigned["assignments"] != own:
                raise Unavailable("the shared goal or a seat's prompt changed since launch")
        elif not self.note("assigned", assignment=version, **fields):
            raise Unavailable("the run's assignment could not be saved under --record")
        self._planned = monotonic.now() if self.schema == EVIDENCE else None  # where every seat's wait begins
        return version

    def admit(self, seat: int) -> None:
        """Save that the seat has capacity, before its alias is claimed. An unsaved admission claims nothing."""
        if not self.note("admitted", seat=seat):
            raise Unavailable("the seat's admission could not be saved under --record")
        self.mark(seat, "admitted")

    def identity(self, seat: int, alias: str, code: str, inspector: str | None = None) -> bool:
        proof = {"inspector": inspector} if inspector is not None else {}
        kept = self.note("identity", seat=seat, alias=alias, code=code if FIELDS["code"](code) else None, **proof)
        self.mark(seat, "bound")
        return kept

    def start(self, seat: int, assignment: str) -> bool:
        """Make the seat's `intact` marker and send log, then save that its client may start. False means do not."""
        with self._lock:
            making = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            try:
                if self._directory is None:
                    return False
                fd = datadir.open_file(self._directory, f"intact-{seat}", making, directory=self.path)
                made = os.fstat(fd)
                os.close(fd)
                self._markers[seat] = (made.st_dev, made.st_ino)
            except (OSError, datadir.UnsafeDataDir):
                self.close()
                return False
            log = _Log(self.path, f"sends-{seat}.jsonl", self.run, os.O_CREAT | os.O_EXCL)
            ordered = {"schema": self.schema} if self.schema in ORDERED else {}
            opened = log.note("opened", seat=seat, saves=True, **ordered)
            log.close()
            if not opened:
                self.close()
            proof = {"marker": prompt_digest(str(self._markers[seat]))} if self.recoverable else {}
            started = opened and self.note("starting", seat=seat, assignment=assignment, **proof)
            if started:  # the readings so far go into the log now, so a launcher that dies leaves them
                if self.recoverable:
                    self._active.add(seat)
                self._flush(seat)  # no reading is taken here: only `ran` says a client's process was run
            return started

    def settle(self, seat: int, killed: bool, read: Any = ...) -> None:
        """Close the seat's send log once its turn is over, so no bridge can add a send to it afterwards.

        `read` is the caller's reading of `baton.monotonic` from the moment the turn's outcome was decided,
        or None when the machine gave none then. It is what the closing line keeps, and no later reading is
        taken in its place, so nothing done between the turn's end and this call moves it. Left out, the
        reading is taken here.

        The close is clean only for an undamaged log that is still safe to write, with the marker this
        launcher made still beside it. A bridge removes the marker when it cannot keep the log. Every send must
        also have its answer saved and every attempt its end, unless the launcher `killed` the client and so
        cut one short itself. A close that is not clean ends the record: the seat's outcome is not saved, no
        later seat starts, and the launch reports an unsaved record.

        The closing line of a log that holds an inspection also keeps a reading of `baton.monotonic`, taken
        here after the client returned. A report compares it with the host's reading of a round's close.
        """
        if read is ...:
            read = monotonic.now()  # before any wait for a lock, and always after the turn it speaks of
        with self._lock:
            if not self.saved:
                return
            log = _Log(self.path, f"sends-{seat}.jsonl", self.run)
            clean: list[bool] = []

            def counted(fd: int) -> dict[str, Any]:
                records, torn = _parsed(fd)
                sends, damaged, closed, tries = _scan(self.run, seat, records)
                ended = all(send["answered"] for send in sends) and not _cut(tries)
                marked = _marked(log._directory, seat, self._markers.get(seat, (-1, -1)))
                clean.append((killed or ended) and marked and not (torn or damaged or closed))
                if self.recoverable:
                    self.shared_refusal |= _shared_refusal(sends)
                    self._active.discard(seat)
                noted = sum(len(_noted(self.run, seat, records, event)) for event in COUNTED)
                noted += len(_rejected(self.run, seat, records)) if noted or tries is not None else 0
                looked = _noted(self.run, seat, records, "inspected")
                at = {"clock": read[0], "ticks": read[1]} if read is not None and looked else {}
                # An ordered log counts its notes and attempts whatever they are, so no lost line goes unseen.
                counts: dict[str, Any] = {"notes": noted} if noted or tries is not None else {}
                counts |= {} if tries is None else {"attempts": len(tries), "log": log_digest(_strict(records))}
                return {"sends": len(sends), **counts, **at}

            try:  # optional, and before the close, after which the log takes nothing
                self._flush(seat)
            except Exception:  # nothing optional decides whether or how the log is closed
                pass
            closed = log._save("closed", {"seat": seat}, counted)
            log.close()
            if not (closed and clean[0]):
                self.close()

    @property
    def seat_refusals(self) -> frozenset[str]:
        return RECOVERY_REFUSALS if self.recoverable else SEAT_REFUSALS

    def outcome(self, seat: int, receipt: dict[str, Any]) -> bool:
        """Save how a seat ended, in the printed receipt's words where they are from the fixed lists."""
        result, reason = receipt["outcome"], receipt.get("reason")
        known: dict[str, Any] = {}
        if result == "refused":
            known["reason"] = reason if reason in self.seat_refusals else "host_error"
        if result == "failed":
            known["reason"] = reason if reason in FAILURES else "other"
        if "seconds" in receipt:
            known["seconds"] = receipt["seconds"]
        return self.note("outcome", seat=seat, outcome=result, **known)

    def evidence(self, seat: int, formed: bool = False) -> dict[str, Any]:
        """What the seat's send log shows now, as `summary` gives it: how far to trust it and its sends by status.

        A seat with a result form, `formed`, also has how many of its results were turned away. Read from the
        files, so it is also given after this recorder has stopped saving. A seat with no readable log has none.
        """
        try:
            with datadir.opened(self.path, create=False) as directory:
                log = (*_read(directory, f"sends-{seat}.jsonl", self.path), _marked(directory, seat))
        except (OSError, datadir.UnsafeDataDir, Unavailable):
            return {}
        sends, coverage, _, _ = _sends(self.run, seat, log, self.schema, recoverable=self.recoverable)
        turned = {"rejected": len(_rejected(self.run, seat, log[0]))} if formed else {}
        return {"send_log": coverage, "sends": _counts(sends), **turned}

    def seat_file(self, seat: int, alias_id: str) -> dict[str, Any]:
        """What the seat's bridge is told, in the private seat file. The model never sees or sets any of it."""
        ordered = {"schema": self.schema} if self.schema in ORDERED else {}
        return {"record": {"path": str(self.path), "run": self.run, "seat": seat, "alias_id": alias_id, **ordered}}

    def report(self) -> dict[str, Any]:
        return {"record": {"path": str(self.path), "saved": self.saved}}


class Unrecorded(Recorder):
    """The launcher's recorder when no record was asked for: every step may go ahead and nothing is written."""

    def __init__(self) -> None:
        self.previous = {}
        self.inspectors = set()
        self._assigned = None

    def note(self, event: str, **fields: Any) -> bool:
        return True

    def start(self, seat: int, assignment: str) -> bool:
        return True

    def settle(self, seat: int, killed: bool, read: Any = ...) -> None:
        pass

    def evidence(self, seat: int, formed: bool = False) -> dict[str, Any]:
        return {}

    def seat_file(self, seat: int, alias_id: str) -> dict[str, Any]:
        return {}

    def report(self) -> dict[str, Any]:
        return {}

    def close(self) -> None:
        pass


def create(
    value: str | Path,
    *,
    run: str,
    workspace: str,
    provider: str,
    model: str,
    agents: int,
    apart_from: Path | None = None,
    work: list[dict[str, Any]] | None = None,
    schema: int = SCHEMA,
    rollout: dict[str, Any] | None = None,
    scope: str | None = None,
    resume: bool = False,
    pipeline: str | None = None,
) -> Recorder:
    """Make the new private directory for this one run and save its plan.

    `schema` is the record's own, one of `SCHEMAS`. A caller asks for any but the first of them only once
    every reader of the record is a Baton that lists it there, since an earlier one refuses the plan. Anything
    else is refused before a directory is made.

    `work` is an assigned run's `WORK` values for each seat, in seat order, with the `POLICY` values a seat has.
    The plan then holds a digest of each seat's binding, which marks the run as assigned. The values follow
    as one `bound` line for each seat, in one write, before the host or the client is asked anything.

    Only the last directory of the path is made, and only if nothing is there. A path at or under
    `apart_from`, the shared queue's directory, is refused before anything is made. That is judged by the
    directories themselves, so another spelling of the same place is refused too.
    """
    if not FIELDS["schema"](schema):
        known = ", ".join(map(str, SCHEMAS))
        raise Unavailable(f"this Baton writes and reads a run's record in schema {known} only")
    plan: dict[str, Any] = {
        "schema": schema,
        "workspace": workspace if ROLE_NAME.fullmatch(workspace) else None,
        "provider": provider if ROLE_NAME.fullmatch(provider) else None,
        "model": model,
        "agents": agents,
    }
    bound = [{"seat": seat, **one} for seat, one in enumerate(work or (), 1)]
    if bound:
        plan["bindings"] = [binding_digest(one) for one in bound]
    if rollout is not None:
        plan["rollout"] = rollout
    if pipeline is not None:
        plan["pipeline"] = pipeline
    if resume and scope is None:
        raise Unavailable("resume needs a recoverable launch")
    path = _record_path(Path(value), apart_from, resume)
    recorder = Recorder(path, run, existing=resume)
    recorder.schema = schema
    recorder.rollout_digest = rollout["digest"] if rollout is not None else None
    if scope is not None:
        plan["scope"] = recorder.supervise(scope)
    if resume:
        try:
            _restore(recorder, plan)
            return recorder
        except BaseException:
            recorder.close()
            raise
    if not recorder.note("plan", **plan):
        raise Unavailable("the run's plan could not be saved under --record")
    if bound and not recorder._save("bound", bound):
        raise Unavailable("the run's assignments could not be saved under --record")
    return recorder


def _record_path(path: Path, apart_from: Path | None, resume: bool) -> Path:
    if not path.is_absolute():
        raise Unavailable("--record must name an absolute directory")
    try:
        path = datadir.canonical(path)
        if apart_from is not None and any(_same(place, apart_from) for place in (path, *path.parents)):
            raise Unavailable("--record must be outside the swarm queue's directory")
        if not resume:
            with datadir.created(path):
                pass
        return path
    except FileExistsError:
        raise Unavailable("--record names a directory for this launch to make, and one is already there") from None
    except (OSError, datadir.UnsafeDataDir):
        raise Unavailable("--record needs an existing parent directory and a path without symlinks or '..'") from None


def _restore(recorder: Recorder, plan: dict[str, Any]) -> None:
    """Read the same strict evidence as inspect under the supervisor lock. Only a pristine seat can run."""
    try:
        names, records, saved = _snapshot(recorder.path)
        recorder._checked()
    except OSError:
        raise Unavailable("cannot verify the saved launch") from None
    if saved["run"]["state"] not in ("unfinished", "finished"):
        raise Unavailable("cannot resume an aborted or damaged launch")
    original, *events = records
    if original != {"at": original["at"], "run": recorder.run, "event": "plan", **plan}:
        raise Unavailable("the record does not match this run, scope or assignment plan")
    recorder._assigned = next((one for one in events if one["event"] == "assigned"), None)
    if recorder._assigned is None:
        raise Unavailable("the original launch did not seal its prompts")
    identities = [one["inspector"] for one in events if one["event"] == "identity"]
    recorder.inspectors = set(identities)
    if len(recorder.inspectors) != len(identities):
        raise Unavailable("two seats share one recorded alias")
    markers = {one["seat"]: one["marker"] for one in events if one["event"] == "starting"}
    expected = {RUN_LOG}
    for seat in saved["seats"]:
        number = seat["seat"]
        recorder.shared_refusal |= seat.get("reason") in SHARED_BIND_REFUSALS or _shared_refusal(seat["sends"])
        if seat["assignment"] is not None:
            expected.update((f"intact-{number}", f"sends-{number}.jsonl"))
            if seat["send_log"] not in ("complete", "incomplete"):
                raise Unavailable("one seat has an unsafe send log")
            with recorder.lease(number, markers[number]):
                if seat["send_log"] == "incomplete":
                    # A surviving bridge could have settled a send between the snapshot and the lease.
                    recorder._check_active(number)
        if seat["state"] != "untouched" or seat["outcome"] is not None:
            recorder.previous[number] = seat
    if names != expected:
        raise Unavailable("the record has files that do not match its start markers")


def binding_digest(bound: dict[str, Any]) -> str:
    """What an assigned run's plan saves for one seat: a digest of its number, assignment ID, version and targets.

    A seat with a policy revision or a result form has them in the digest too. Any other keeps the digest it had.
    A seat's selection is sealed last as an object under its own name. The values before it are all strings,
    numbers and lists, so no policy revision or form name can stand in for a selection or the reverse.
    """
    sealed = [bound.get(name) for name in ("seat", *WORK)] + [bound[name] for name in POLICY if name in bound]
    sealed += [{name: bound[name]} for name in (SELECTION, "limits") if name in bound]
    return prompt_digest(json.dumps(sealed, separators=(",", ":")))


def limits_digest(limits: dict[str, Any]) -> str:
    """What a `bound` line saves as `limits`: a digest of the `policy` and `form` a seat's private file holds.

    The launcher takes it from what it writes into the seat file, and the seat's bridge from what it read
    there. So a policy or form that was changed, added or removed since the plan no longer has the digest the
    plan sealed. A seat with neither has the digest of the empty object. Nothing of either is saved.
    """
    return prompt_digest(written(limits) or "")


def log_digest(records: list[dict]) -> str:
    """What an ordered log's closing line saves as `log`: a digest of every line before it, in order."""
    return prompt_digest(written(records) or "")


def prompt_digest(prompt: str) -> str:
    """What a record saves as `assignment` for a prompt."""
    return hashlib.sha256(prompt.encode()).hexdigest()


def _same(place: Path, other: Path) -> bool:
    try:
        return os.path.samefile(place, other)
    except OSError:
        return False


def as_sent(arguments: dict[str, Any]) -> dict[str, Any]:
    """The arguments as the host reads them: a `references` string that spells a JSON list is that list.

    The host's `send_message` takes the list in either spelling, and stores, digests and answers with the
    list. So the list is what a bridge saves a digest of, forwards and compares the answer with. Any other
    string stays the string it was sent as, for the host to refuse. Nothing is checked, dropped or repaired.

    A string that gives a key twice raises `RepeatedKey`. The stock parser would keep the last of the two and
    make a list the caller never plainly named, so the bridge sends nothing for it.
    """
    given = arguments.get("references")
    if not isinstance(given, str):
        return arguments
    try:
        spelled = json.loads(given, object_pairs_hook=unique_keys)
    except RepeatedKey:
        raise
    except (ValueError, RecursionError):
        return arguments
    return {**arguments, "references": spelled} if isinstance(spelled, list) else arguments


def answer_of(reply: Any) -> Any:
    """The host's one JSON answer in an MCP tool result. None unless the whole result says one thing.

    A host gives its answer as one text block of JSON, as structured content, or as both. Given both, they
    must hold the same answer, value for value and kind for kind. A second block, a block that is not text,
    text that is not JSON or that gives a key twice, and two parts that differ are all None. So no one part
    of a mixed result is ever read alone.

    Structured content may wrap the answer as `{"result": answer}` and nothing else. Beside text it must be
    the text's answer, bare or wrapped so. An object that holds `result` beside any other key is no envelope
    and no answer, since it could be read either way, and is None wherever it appears.
    """
    blocks, structured = reply.content, reply.structured_content
    if len(blocks) > 1 or not (structured is None or isinstance(structured, dict)):
        return None
    if not blocks:
        wrapped = structured is not None and structured.keys() == {"result"}
        answer = structured["result"] if wrapped else structured
    elif getattr(blocks[0], "type", None) != "text":
        return None
    else:
        try:
            answer = json.loads(blocks[0].text, object_pairs_hook=unique_keys)
        except (ValueError, RecursionError):  # not JSON, or nested too deep to read
            return None
        if structured is not None:
            same = written(answer)
            if same is None or written(structured) not in (same, written({"result": answer})):
                return None
    return None if isinstance(answer, dict) and "result" in answer else answer


def plain_error(reply: Any) -> bool:
    """Whether a reply is an error in plain words, as one flagged text block with nothing beside it.

    JSON, whole or cut short, is no plain words. The MCP SDK answers in words when it refuses arguments, and
    also when a tool fails partway. So they are no evidence of whether anything was stored. They can quote
    the arguments, so they are never given to a caller to print.
    """
    blocks = reply.content
    alone = reply.is_error and reply.structured_content is None and len(blocks) == 1
    if not alone or getattr(blocks[0], "type", None) != "text":
        return False
    text = blocks[0].text.strip()
    if not text or text[0] in '{["':
        return False
    try:
        json.loads(text)
    except ValueError:
        return True
    return False


def send_digest(alias_id: str, arguments: dict[str, Any]) -> str:
    """The digest the host keeps in `message_requests` for this guest post, from the same fields.

    `resolution_seen` is a condition, so it is kept whenever it was supplied, whatever its value. Only None is
    the same as leaving it out. The host stores a conditional step only under a real message ID, so an empty
    or malformed condition has a digest no stored post can have. A host from before the argument drops it and
    stores an unconditional step, and that step's digest is then never the one saved here.
    """
    attention = arguments.get("attention")
    if isinstance(attention, list) and all(isinstance(role, str) for role in attention):
        attention = list(dict.fromkeys(attention))
    optional = {name: arguments.get(name) for name in ("relayed", "reply_to", "references", "resolution")}
    optional["attention"] = attention
    seen = arguments.get("resolution_seen")
    body = {
        "sender": "guest",
        "conversation_id": arguments.get("conversation_id"),
        "text": arguments.get("text"),
        "alias_id": alias_id,
        "job_id": arguments.get("job_id"),
        **{name: value for name, value in optional.items() if value},
        **({"needs_decision": True} if arguments.get("needs_decision") else {}),
        **({} if seen is None else {"resolution_seen": seen}),
    }
    return events.request_digest("send", body)


def verdict(
    answer: Any,
    is_error: bool,
    sent: dict[str, Any],
    *,
    direct: bool = False,
    refusals: frozenset[str] = SEND_REFUSALS,
) -> dict[str, str]:
    """What the host's answer to one send proves. Only a whole, matching answer is evidence either way.

    A stored post is the host's receipt for this send and nothing else (`_receipt`). A refusal is one of the
    listed codes in the host's fixed shape (`_refusal`). Everything else is `unknown`: the post may or may
    not be on the board.

    A seat's bridge uses the defaults. The remote CLI also sends direct messages, whose receipt has a shape of
    its own (`_direct_receipt`), and names its own `refusals`, since a role can get one a guest cannot.
    `SEND_REFUSALS` is also what a saved record may hold, so it is not widened for the CLI.
    """
    if not isinstance(answer, dict):
        return {"status": "unknown"}
    if "error" in answer:
        refusal = _refusal(answer, refusals)
        return {"status": "refused", "refusal": refusal} if refusal else {"status": "unknown"}
    if is_error or not (_direct_receipt if direct else _receipt)(answer, sent):
        return {"status": "unknown"}
    return {"status": "confirmed" if answer["created"] else "replayed", "message_id": answer["message_id"]}


def exact_read(answer: Any, is_error: bool, sent: dict[str, Any]) -> dict[str, Any] | None:
    """What the host's answer to one `get_message` by ID returned, as a record saves it. None unless it is that post.

    The call must name the post by its ID alone. The answer must be that post, with a place and its text, and
    hold no `error`, whatever the result's own flag says. Only the post's ID, that place and a digest of the
    text are returned. No text, conversation or argument is kept.
    """
    whole = isinstance(answer, dict) and not is_error and "error" not in answer
    post = answer if whole and sent.get("conversation_id") is None and sent.get("seq") is None else {}
    message_id, text = post.get("message_id"), post.get("text")
    asked = _matches(MESSAGE_ID)(message_id) and message_id == sent.get("message_id")
    if not (asked and isinstance(text, str) and FIELDS["seq"](post.get("seq"))):
        return None
    content = hashlib.sha256(text.encode(errors="surrogatepass")).hexdigest()
    return {"message_id": message_id, "seq": post["seq"], "content": content}


def inspection(answer: Any, is_error: bool, sent: dict[str, Any]) -> dict[str, str] | None:
    """The host's receipt for one `inspect_open_post` call, as a record saves it. None unless it is exactly that.

    The receipt holds the observation's ID, the post and the opening that were asked for, and the post as the
    host shows it. An answer with any other key, an ID of another shape or another post is no receipt. So an
    answer from a host that served an ordinary read in place of a recorded inspection is never taken for one.

    The post shown must be the question itself: its ID, a conversation, the one asked for when one was, a place
    on the board, its text, and a state of `open` at the opening asked for. That opening is `by.message_id`, or
    the post's own ID while nothing has moved it. Only the three IDs are returned. Nothing else is kept.
    """
    if is_error or not isinstance(answer, dict):
        return None
    if answer.keys() != {"observation_id", "message_id", "resolution_seen", "post"}:
        return None
    observation, post = answer["observation_id"], answer["post"]
    message_id, seen, thread = (sent.get(name) for name in ("message_id", "resolution_seen", "conversation_id"))
    if not (isinstance(observation, str) and isinstance(message_id, str) and isinstance(seen, str)):
        return None
    if not (OBSERVATION.fullmatch(observation) and MESSAGE_ID.fullmatch(message_id) and MESSAGE_ID.fullmatch(seen)):
        return None
    if (answer["message_id"], answer["resolution_seen"]) != (message_id, seen) or not isinstance(post, dict):
        return None
    state, held = post.get("resolution"), post.get("conversation_id")
    if not isinstance(state, dict) or state.get("state") != "open":
        return None
    moved = state.get("by")
    opening = moved.get("message_id") if isinstance(moved, dict) else None if "by" in state else message_id
    placed = _matches(CONVERSATION_ID)(held) and thread in (None, held) and _whole(1, 2**63 - 1)(post.get("seq"))
    if not placed or post.get("message_id") != message_id or not isinstance(post.get("text"), str) or opening != seen:
        return None
    return {"observation": observation, "message_id": message_id, "opening": seen}


def unrecorded(answer: Any, is_error: bool, sent: dict[str, Any]) -> tuple[str, str] | None:
    """The requested effect an otherwise whole conversation receipt fails to prove, and the stored post's ID.

    The effect is `resolution`, which covers its target and its condition, or `references`. None when the
    receipt is no proof of the post itself, or when nothing was requested that it could have missed.
    """
    if not isinstance(answer, dict):
        return None

    def found(*left_out: str) -> str | None:
        bare, asked = ({k: v for k, v in part.items() if k not in left_out} for part in (answer, sent))
        return verdict(bare, is_error, asked).get("message_id")

    stored = found("resolution", "resolution_seen", "references")
    if stored is None:
        return None
    effect = "resolution" if found("references") is None else "references"
    return None if sent.get(effect) is None else (effect, stored)


def _request_key(answer: dict[str, Any], sent: dict[str, Any]) -> str | None:
    """The request ID a receipt must hold. With none sent it is the host's own, in the format the host makes."""
    key = sent.get("request_id") or answer.get("request_id")
    made = bool(sent.get("request_id")) or _matches(REQUEST_ID)(key)
    return key if made and isinstance(key, str) else None


def _direct_receipt(answer: dict[str, Any], sent: dict[str, Any]) -> bool:
    """Whether an answer is exactly the host's receipt for this direct message.

    It holds the message, its whole-number place in the mailbox, the request ID and `created`. It does not
    name the recipient, so it cannot prove one. The host refuses what only a conversation send carries. A
    receipt for a direct message that asked for any of it comes from a host that dropped it, and is no proof.
    """
    only_in_threads = ("reply_to", "attention", "resolution", "references", "resolution_seen")
    if sent.get("needs_decision") or any(sent.get(name) is not None for name in only_in_threads):
        return False
    if answer.keys() != DIRECT_RECEIPT or type(answer["created"]) is not bool:
        return False
    key = _request_key(answer, sent)
    placed = _matches(MESSAGE_ID)(answer["message_id"]) and _whole(1, 2**63 - 1)(answer["seq"])
    return placed and key is not None and answer["request_id"] == key


def _receipt(answer: dict[str, Any], sent: dict[str, Any]) -> bool:
    """Whether a success-shaped answer is exactly the host's receipt for this send.

    The receipt holds `message_id`, `created`, `request_id` and `conversation_id`, and may hold `seqs`, each
    mailbox recipient's whole-number seq. Any other key, such as a status or an error's detail, makes it no
    receipt. The conversation is the one sent. The request ID is the one sent, or with none sent it is one in
    the format the host makes. `references` is there only if a list was sent, and is that list. `resolution`
    is there only if one was sent, and names that action and its target: the new post for `open`, the post
    replied to for `resolve` and `reopen`.

    A `resolution_seen` that was sent, whatever its value, must come back as the resolution's `seen`, and a
    `seen` comes back only then. The host takes a condition only on a resolve or reopen and only when it is
    the message ID of the post's latest step. So a condition of any other kind or shape, or one beside `open`
    or no action, has no receipt. Neither has an answer without `seen`: a host from before the argument
    drops it and takes the step whatever the post's latest step is.
    """
    message_id, seqs = answer.get("message_id"), answer.get("seqs", {})
    if not answer.keys() <= RECEIPT or type(answer.get("created")) is not bool:
        return False
    if not _matches(MESSAGE_ID)(message_id):
        return False
    if not isinstance(seqs, dict) or not all(type(seq) is int and seq >= 0 for seq in seqs.values()):
        return False
    key = _request_key(answer, sent)
    if key is None or not isinstance(sent.get("conversation_id"), str):
        return False
    resolution, seen, step = sent.get("resolution"), sent.get("resolution_seen"), None
    if resolution or seen is not None:
        target = message_id if resolution == "open" else sent.get("reply_to")
        if not (isinstance(resolution, str) and resolution in RESOLUTIONS and isinstance(target, str)):
            return False
        step = {"action": resolution, "message_id": target}
        if seen is not None:
            if resolution == "open" or not _matches(MESSAGE_ID)(seen):
                return False
            step["seen"] = seen
    expected: dict[str, Any] = {"conversation_id": sent["conversation_id"], "request_id": key}
    expected |= {"references": sent.get("references") or None, "resolution": step}
    present = all((name in answer) == (value is not None) for name, value in expected.items())
    return present and all(answer.get(name) == value for name, value in expected.items())


def _refusal(answer: dict[str, Any], refusals: frozenset[str]) -> str | None:
    """The listed code of a refusal in the host's fixed shape. `limit_exceeded` names one of the post limits.

    The shape is `error` and at most a `detail` of text. A detail that is anything else, such as an object
    that could be a receipt, makes it no refusal.
    """
    error = answer["error"]
    if not isinstance(error, str) or error not in refusals or not isinstance(answer.get("detail", ""), str):
        return None
    beside = {name: value for name, value in answer.items() if name not in ("error", "detail")}
    if error == "limit_exceeded":
        return error if beside.keys() == {"limit"} and beside["limit"] in POST_LIMITS else None
    return None if beside else error


def _sealed(records: list[dict]) -> bool:
    """Whether a log's first line is an opening line that holds `saves` as the JSON value true and nothing else."""
    return bool(records) and records[0]["event"] == "opened" and records[0].get("saves") is True


def _schema(records: list[dict]) -> int:
    """The schema a log's opening line marks it with. A log with no such mark is of the first."""
    return records[0].get("schema", SCHEMA) if _sealed(records) else SCHEMA


def _ordered(records: list[dict]) -> bool:
    """Whether a log's opening line marks it as one whose submissions are ordered as attempts."""
    return _schema(records) in ORDERED


def _strict(records: list[dict]) -> list[dict]:
    """A log's lines as its strict account reads them: without the `OPTIONAL` lines of an `EVIDENCE` log.

    The closing line's counts and its digest are of these lines alone. A log of any other schema is returned
    as it is, so an optional line in it stays where `_scan` finds it out of place.
    """
    if _schema(records) != EVIDENCE:
        return records
    return [record for record in records if record["event"] not in OPTIONAL]


Spare = list[tuple[int, dict]]


def _spares(run: str, seat: int, records: list[dict], event: str) -> Spare:
    """This seat's lines of one `OPTIONAL` event with the place of each, in order. `_scan` never reads them.

    Only an `EVIDENCE` log has any, after its opening line and before the first closing line. One anywhere
    else, for another run or under another seat's number is left out, and what it held is unknown.
    """
    found: Spare = []
    for place, record in enumerate(records if _schema(records) == EVIDENCE else ()):
        if record["event"] == "closed":
            break
        if place and record["event"] == event and record["run"] == run and record.get("seat") == seat:
            found.append((place, record))
    return found


def _binding(
    run: str, seat: int, records: list[dict], conclusion: Any, message_id: Any, opening: Any = None
) -> dict[str, Any] | None:
    """A conclusion as a line keeps it, bound to what these lines prove of this seat, or None when they prove none.

    The post must be one the lines hold this seat's own receipt for: an inspection the host answered, or an
    exact assigned read. An inspected post is bound to its opening. `opening` must then be one the seat
    inspected, and left out it is the one opening the seat inspected. Two inspected openings with none named
    bind nothing, so no conclusion is ever put on a round the seat did not name. A post that was only read
    has no opening. Nothing else of a call is kept, and a word that is not one of `CONCLUSIONS` binds nothing.
    """
    if not (FIELDS["conclusion"](conclusion) and FIELDS["message_id"](message_id)):
        return None
    looked = [one["opening"] for one in _inspected(run, seat, records) if one["message_id"] == message_id]
    looked = list(dict.fromkeys(looked))
    read = any(one["message_id"] == message_id for one in _exact_reads(run, seat, records))
    row = {"conclusion": conclusion, "message_id": message_id}
    if opening is not None:
        return row | {"opening": opening} if opening in looked else None
    if len(looked) == 1:
        return row | {"opening": looked[0]}
    return row if read and not looked else None


def _concluded(
    run: str, seat: int, records: list[dict], sealed: str | None = None
) -> tuple[list[dict[str, Any]], list[bool], int]:
    """Each distinct conclusion this seat's log keeps, whether each is bound, and how many more were refused.

    A conclusion is bound when the lines before it prove what `_binding` asks of it, so an inspection made
    afterwards changes nothing, and when its `assignment` is `sealed`: `binding_digest` of the binding the
    run's record proves for this seat as it is read now. With no such binding, or with another, as after a
    plan and its `bound` line were replaced by another revision's, no conclusion is bound. A bridge saves only
    a bound one, and only one, so a second or an unbound one is a hand's work and a reader trusts none of them.
    """
    names = ("conclusion", "message_id", "opening")
    kept: list[dict[str, Any]] = []
    bound: list[bool] = []
    refused = 0
    for place, line in _spares(run, seat, records, "concluded"):
        row = {name: line[name] for name in (*names, "assignment") if name in line}
        if not row:
            refused += 1
        elif row not in kept:
            kept.append(row)
            proven = _binding(run, seat, records[:place], *(row.get(name) for name in names))
            ours = sealed is not None and row.get("assignment") == sealed
            bound.append(ours and proven is not None and proven | {"assignment": sealed} == row)
    return kept, bound, refused


def _witnessed(run: str, seat: int, records: list[dict], sealed: str | None = None) -> dict[str, Any]:
    """What an `EVIDENCE` log holds beside its strict account, as `inspect` shows it. Nothing for any other log.

    Each list is what the lines hold and no more: an empty one is no finding that nothing happened. `sealed`
    is the digest of the binding the run's record proves for the seat now, which a conclusion must name.
    """
    if _schema(records) != EVIDENCE:
        return {}
    kept, bound, refused = _concluded(run, seat, records, sealed)
    kept = [{name: value for name, value in row.items() if name != "assignment"} for row in kept]

    def listed(event: str, *names: str) -> list[dict[str, Any]]:
        lines = [line for _, line in _spares(run, seat, records, event)]
        return [{name: line[name] for name in names if name in line} for line in lines]

    return {
        "evidence": {
            "conclusions": [row | {"bound": proven} for row, proven in zip(kept, bound, strict=True)],
            "refused_conclusions": refused,
            "observed": listed("observed", "source", "action", "requested", "failed", "returned"),
            "marks": listed("mark", "phase", "clock", "ticks"),
            "spans": listed("span", "phase", "seconds"),
        }
    }


def _row(event: str, row: dict[str, Any]) -> bool:
    """Whether `row` would be a whole line of `event` for some seat."""
    return _valid({"at": "00000000T000000Z", "run": "00000000", "event": event, "seat": 1, **row})


def _observations(given: Any) -> list[dict[str, Any]]:
    """An adapter's counts as `observed` rows: each a whole entry in fixed words, once for a source and an action.

    An entry is `action` and `requested`, with `failed` and `returned` only where the adapter can prove them
    and `source` when it is not the adapter's own. A None is the same as leaving the key out. Anything else is
    left out entry by entry, and so is an action one source gives twice, since neither count can be told from
    the other. What is left out stays unknown.
    """
    names = {"source", "action", "requested", "failed", "returned"}
    kept: dict[tuple[str, str], dict[str, Any] | None] = {}
    for entry in given[:64] if isinstance(given, list) else ():
        if not isinstance(entry, dict) or not entry.keys() <= names:
            continue
        row = {"source": SOURCES[0]} | {name: value for name, value in entry.items() if value is not None}
        if _row("observed", row):
            key = (row["source"], row["action"])
            kept[key] = None if key in kept else row
    return [row for row in kept.values() if row is not None]


def _durations(given: Any) -> list[dict[str, Any]]:
    """An adapter's own durations as `span` rows: seconds for each of `SPANS` it measured. Any other is left out."""
    spans = given if isinstance(given, dict) and len(given) <= len(SPANS) else {}
    rows = [{"phase": phase, "seconds": seconds} for phase, seconds in spans.items()]
    return [row for row in rows if _row("span", row)]


def _cut(tries: list[dict[str, Any]] | None) -> bool:
    """Whether any attempt has no line that ends it, so its submission was cut short at an unknown point."""
    return any(one["outcome"] == "interrupted" for one in tries or ())


def _in_turn(tries: dict[int, dict[str, Any]], ordered: bool, record: dict) -> bool:
    """Whether a line keeps to the order of attempts, and a new attempt's place among them when it does.

    An `attempt` line belongs only in an ordered log, under the next number. A `rejected` line and the intent
    of a result name an attempt in an ordered log, and a `blocked` line may. The one named must be there with
    no line that ended it. In any other log no line names one.
    """
    event, number = record["event"], record.get("attempt")
    if event == "attempt":
        fresh = ordered and number == len(tries) + 1
        if fresh:
            tries[number] = {"attempt": number, "at": record["at"], "outcome": "interrupted"}
        return fresh
    if number is None:
        return not (ordered and (event == "rejected" or "payload" in record))
    return tries.get(number, {}).get("outcome") == "interrupted"


def _end(tries: dict[int, dict[str, Any]], record: dict) -> None:
    """Take a line that is in place as the one end of the attempt it names, if it names one."""
    if "attempt" in record:
        ended = {name: record[name] for name in ("problem", "send", *DETAIL) if name in record}
        tries[record["attempt"]] |= {"outcome": ATTEMPT_ENDS[record["event"]], **ended}


def _closes(records: list[dict], position: int, closing: tuple[int, int, int], ordered: bool) -> bool:
    """Whether the closing line at `position` counts and, in an ordered log, seals the lines before it."""
    record = records[position]
    counts = (record["sends"], record.get("notes", 0), record.get("attempts", 0))
    sealed = record.get("log") == (log_digest(records[:position]) if ordered else None)
    return counts == closing and ("attempts" in record) == ordered and sealed


Scan = tuple[list[dict[str, Any]], int, bool, list[dict[str, Any]] | None]


def _scan(run: str, seat: int, records: list[dict]) -> Scan:
    """One seat's sends in order, how many lines of its log are out of place, whether it is closed, and its attempts.

    A line belongs only if it is a send log's event for this run and this seat, after the launcher's opening
    line and before its closing one. A send is `answered` once its one result follows its intent.

    In a log opened with `saves`, a result that settles a send is only held until its `saved` line follows.
    The bridge writes that line once the result is written and synced, so a result whose save failed has
    none, whatever reached the file. Its send stays unanswered and `unknown`, with the stage
    `result_unsaved`. A log from before `saves` has no such lines, and its results count as they always did.

    The attempts are None for a log that is not ordered, and such a log holds no `attempt` or `read` line and
    no line that names an attempt. In an ordered log the attempts are numbered from 1 with none left out. Every
    `rejected` line and every intent of a result names one attempt that no earlier line ended, and a `blocked`
    line may. A repeat, a second ending, a number out of turn and a result with no attempt are all out of
    place. An attempt that no line ends is `interrupted`.

    Only a log of a `DETAILED` schema holds a line with any of `DETAIL`, and in any other such a line is out
    of place. There an attempt keeps what the line that ended it says of its field, reason or cause.

    The `OPTIONAL` lines of an `EVIDENCE` log are set aside before any of this (`_strict`), so none is counted,
    sealed or out of place. In a log of any other schema one is out of place like any other stray line.
    """
    listed: dict[str, dict[str, Any]] = {}
    tries: dict[int, dict[str, Any]] = {}
    closed, rejections, counted = False, 0, 0
    damaged = int(not records)
    records = _strict(records)  # the optional lines of an `EVIDENCE` log are no part of this account
    sealed, ordered, detailed = _sealed(records), _ordered(records), _schema(records) in DETAILED
    for position, record in enumerate(records):
        event, key = record["event"], str(record.get("send"))
        ours = event in SEND_EVENTS and record["run"] == run and record.get("seat") == seat
        placed = ours and not closed and (event == "opened") == (position == 0)
        entry = listed.get(key) if placed else None
        # With an inspection or a refused write in the log, the close counts every note, rejections too.
        closing = (len(listed), rejections + counted if counted or ordered else 0, len(tries))
        if placed and not (_in_turn(tries, ordered, record) and (detailed or not record.keys() & set(DETAIL))):
            damaged += 1
        elif placed and event == "intent" and key not in listed:
            saved = ("at", "request_id", "request", "digest", "payload")
            kept = {name: record[name] for name in saved if name in record}
            listed[key] = {"send": key, "status": "unknown", **kept, "answered": False}
            _end(tries, record)
        elif entry and event == "result" and not (entry["answered"] or "held" in entry):
            shown = ("status", "message_id", "refusal", "limit", "stage")
            found = {name: record[name] for name in shown if name in record}
            if sealed and record["status"] != "unknown":
                entry["held"] = found
            else:
                entry |= {**found, "answered": True}
        elif entry and event == "saved" and ("held" in entry or not sealed):
            entry |= {**entry.pop("held", {}), "answered": sealed or entry["answered"]}
        elif placed and event == "closed":
            closed = _closes(records, position, closing, ordered)
            damaged += int(not closed)
        elif placed and event in NOTES and (ordered or event != "read"):  # `_noted` reads the notes
            counted += event in COUNTED
            rejections += event == "rejected"
            _end(tries, record)
        elif not (placed and event in ("opened", "attempt")):
            damaged += 1
    damaged += int(counted > 0 and not sealed)  # no log from before `saves` holds an inspection or a refused write
    for entry in listed.values():
        if entry.pop("held", None):
            entry["stage"] = "result_unsaved"
    return list(listed.values()), damaged, closed, list(tries.values()) if ordered else None


def _noted(run: str, seat: int, records: list[dict], event: str) -> list[dict]:
    """This seat's lines of one event of its send log, in order. `_scan` says whether each is in place."""
    ours = [record for record in records if record["run"] == run and record.get("seat") == seat]
    return [record for record in ours if record["event"] == event]


def _rejected(run: str, seat: int, records: list[dict]) -> list[str]:
    """Why each result this seat's bridge turned away was, in order."""
    return [record["problem"] for record in _noted(run, seat, records, "rejected")]


def _inspected(run: str, seat: int, records: list[dict]) -> list[dict[str, str]]:
    """Each distinct inspection receipt this seat's bridge saved, in order. Only an exact repeat is one receipt.

    Two receipts that share an observation and differ in anything else are both kept, so a reader sees that
    they disagree and trusts neither.

    A receipt holds `reply_path` only when every line of it gives the same one. A repeat that gives another, or
    none, as a line from before the field does, leaves it unknown.
    """
    names = ("observation", "message_id", "opening", "inspector")
    kept: dict[tuple, set[str | None]] = {}
    for record in _noted(run, seat, records, "inspected"):
        kept.setdefault(tuple(record[name] for name in names), set()).add(record.get("reply_path"))
    listed = []
    for values, paths in kept.items():
        [path] = paths if len(paths) == 1 else [None]
        listed.append(dict(zip(names, values, strict=True)) | ({} if path is None else {"reply_path": path}))
    return listed


def _exact_reads(run: str, seat: int, records: list[dict]) -> list[dict[str, Any]]:
    """Each distinct receipt this seat's bridge saved for an exact assigned read, in order.

    Two receipts that give one post another place or another text are both kept, so a reader sees they differ.
    """
    names = ("message_id", "seq", "content")
    kept = dict.fromkeys(tuple(record[name] for name in names) for record in _noted(run, seat, records, "read"))
    return [dict(zip(names, values, strict=True)) for values in kept]


def _early_sends(records: list[dict], targets: list[str]) -> list[str]:
    """Which sends preceded an assigned read. A form is submitted at attempt time, before validation."""
    missing = set(targets)
    premature = set()
    sends = []
    for line in records:
        if line["event"] == "read":
            missing.discard(line["message_id"])
        elif line["event"] == "attempt" and missing:
            premature.add(line["attempt"])
        elif line["event"] == "intent" and (missing or line.get("attempt") in premature):
            sends.append(line["send"])
    return sends


def _settled(run: str, seat: int, records: list[dict]) -> dict[str, Any] | None:
    """The clock reading the launcher kept as it closed this seat's log, or None when the line holds none."""
    names = ("clock", "ticks")
    kept = [record for record in _noted(run, seat, records, "closed") if all(name in record for name in names)]
    return {name: kept[0][name] for name in names} if len(kept) == 1 else None


def inspector_digest(alias_id: str) -> str:
    """What a record saves as `inspector` for the alias a seat is bound to. The alias ID itself is never saved."""
    return hashlib.sha256(b"baton-swarm-inspector-v1\x00" + alias_id.encode()).hexdigest()


class SendLog(_Log):
    """The bridge's side: one seat's `send_message` calls, each saved before it is forwarded."""

    pipeline = False  # set from the ordered plan when the bridge verifies its limits

    def __init__(self, record: dict[str, Any], limits: dict[str, Any] | None = None) -> None:
        self.seat, self.alias_id = int(record["seat"]), str(record["alias_id"])
        self.schema = record.get("schema", SCHEMA)  # the launcher's choice, which the log itself must repeat
        self.ordered = self.schema in ORDERED
        self.detailed = self.schema in DETAILED  # only then is any of `DETAIL` saved
        self.evident = self.schema == EVIDENCE  # only then is any line of `OPTIONAL` saved
        self._read: set[str] = set()  # the steps of `BRIDGE_MARKS` this process has read, each once
        self._began = False  # whether this process's own `bridge_started` reading is in the log
        self.limits = limits or {}  # the `policy` and `form` of the seat's private file, which `bound` checks
        # A form that names its kinds is written with `restriction`, and leaves a correction only after a
        # refusal before any send. `bound` holds the file to the plan's digest, so the key cannot be dropped.
        held = self.limits.get("form")
        self.strict = isinstance(held, dict) and "restriction" in held
        # The form's own definition in that sealed file, which `rejected` holds a field and a reason to.
        form = held.get("form") if isinstance(held, dict) else None
        self._form: dict[str, Any] = form if isinstance(form, dict) else {}
        self._first_bound: dict[str, Any] | None = None  # the first binding `bound` read, which each later one must be
        super().__init__(Path(record["path"]), f"sends-{self.seat}.jsonl", str(record["run"]))

    def failed(self) -> None:
        """Remove the seat's `intact` marker, which needs no room on the disk. Nothing else is ever touched.

        Only that name in the run's own directory is removed, and only while it is the empty private file the
        launcher made. The launcher then does not close the log as clean and the reader calls it `failed`.
        """
        try:
            if self._directory is not None:
                self._unmark(self._directory)
            else:  # the log was never opened, or was closed. The directory may still be reached
                with datadir.opened(self.path, create=False) as directory:
                    self._unmark(directory)
        except (OSError, datadir.UnsafeDataDir):
            pass  # a send left without an answer in the log is then what tells the launcher

    def _unmark(self, directory: int) -> None:
        if _marked(directory, self.seat):
            os.unlink(f"intact-{self.seat}", dir_fd=directory)

    def _open(self, fd: int) -> dict[str, Any] | None:
        """Read under the log's lock. Only the undamaged, unfailed log the launcher opened for this seat takes a line.

        None means the launcher has closed it, so the turn is over and nothing more is sent or saved.

        The opening line must hold `saves`. A log an older launcher opened has none, and a result written
        into it would count with no `saved` line, whether or not its save succeeded. So this bridge writes
        nothing into such a log and sends nothing for it. It stays readable as the older format it is.
        """
        records, torn = _parsed(fd)
        _, damaged, closed, _ = _scan(self.run, self.seat, records)
        if torn or damaged or not _sealed(records) or not _marked(self._directory, self.seat):
            raise OSError("the send log is not the one the launcher opened for this seat")
        if _schema(records) != self.schema:  # a bridge and a launcher that do not agree on the schema save nothing
            raise OSError("the send log is not in the schema this seat's bridge was told")
        return None if closed else {}

    def _standing(self, fd: int, current: int | None = None) -> tuple[int, bool]:
        """How many results of this seat came to nothing, and whether one was posted or may have been.

        A result the bridge turned away and a send the host refused both came to nothing. In an ordered log
        only the attempts before the `current` one are counted, and one of those with no end came to nothing
        too. So an attempt that arrived later and still waits takes nothing from the one under way.

        Under a form that names its kinds (`strict`), only a result the bridge turned away and saved leaves a
        correction. An earlier attempt whose send the host refused, one with no end and one the bridge
        blocked each count as `NO_MORE`, which is over any allowance. So no second send follows one that was
        dispatched, a restarted bridge grants nothing after a submission that was cut short, and a submitted
        result that was blocked, as when the record did not assign it, is the last. A blocked call that was
        no submitted result names no attempt and is not counted.
        """
        records, _ = _parsed(fd)
        sends, _, _, tries = _scan(self.run, self.seat, records)
        refused = [send["send"] for send in sends if send["status"] == "refused"]
        if tries is None:
            return len(refused) + len(_rejected(self.run, self.seat, records)), len(refused) < len(sends)
        earlier = [one for one in tries if current is None or one["attempt"] < current]
        ended = sum(one["outcome"] == "interrupted" or one.get("send") in refused for one in earlier)
        spent = sum(one["outcome"] == "rejected" for one in earlier) + ended * (NO_MORE if self.strict else 1)
        if self.strict and any(one["outcome"] == "blocked" for one in earlier):
            spent += NO_MORE
        return spent, len(refused) < len(sends)

    def _only(self, fd: int) -> dict[str, Any] | None:
        """`_open` for a seat's one result: with a post that is or may be on the board, no other is taken."""
        return None if self._standing(fd)[1] else self._open(fd)

    def _due(self, fd: int, payload: str | None, attempt: int | None, allowed: int) -> dict[str, Any] | None:
        """`_open` for one intent of an ordered log, judged under the same lock as its append.

        The run's record must bind this seat to its private limits. A seat that record gives a result form
        saves an intent only for a result and only under an attempt, and any other seat saves neither. The
        attempt must still be in the log with no line that ended it, with no post that is or may be on the
        board, and with no more than `allowed` earlier attempts that came to nothing. Anything else ends this
        writer, so no such intent is saved and nothing is sent.
        """
        opened, bound = self._open(fd), self.bound()
        if bound is None or not (("result_type" in bound) == (attempt is not None) == (payload is not None)):
            raise OSError("the run's record does not let this seat save this intent")
        if attempt is not None:
            tries = _scan(self.run, self.seat, _parsed(fd)[0])[3] or ()
            spent, posted = self._standing(fd, attempt)
            live = any(one["attempt"] == attempt and one["outcome"] == "interrupted" for one in tries)
            if not live or posted or spent > allowed:
                raise OSError("the attempt is not an unfinished one of this log with a correction left")
        return opened

    def standing(self, current: int | None = None) -> tuple[int, bool] | None:
        """`_standing` as the log has it now, so a restarted bridge counts on. None when the log takes no more."""
        found: list[tuple[int, bool]] = []

        def read(fd: int) -> None:  # None, so nothing is written
            if self._open(fd) is not None:
                found.append(self._standing(fd, current))

        self._save("rejected", {}, read)
        return found[0] if found else None

    def attempt(self) -> int | None:
        """Save that a result was submitted, before anything of it is read, and give its place in this seat's order.

        The number is the next one in the log, taken under the same lock as the line. None means it was not
        saved, and the caller then validates and sends nothing. Nothing of the submission is kept.
        """
        made: list[int] = []

        def numbered(fd: int) -> dict[str, Any] | None:
            if self._open(fd) is None:
                return None
            made.append(len(_scan(self.run, self.seat, _parsed(fd)[0])[3] or ()) + 1)
            return {"attempt": made[0]}

        return made[0] if self.ordered and self._save("attempt", {"seat": self.seat}, numbered) else None

    def bound(self) -> dict[str, Any] | None:
        """What the run's own record binds this seat to: its sound `bound` line and the plan's workspace.

        Read from `run.jsonl` as `inspect` reads it, for a plan of this run in this log's own schema. A seat of a
        plan with no assignments is bound to the workspace alone. None when the plan is any other, when an
        assigned plan gives this seat no sound line, and when that line's `limits` is not the digest of the
        policy and form this bridge was given. A line without `limits` stands for a seat with neither.

        The first binding this bridge reads is the one it keeps to. A record that later says anything else of
        the seat, its workspace included, binds nothing, so every check and the locked intent agree on one.
        """
        records = self._run()
        if records is None:
            return None
        plan = records[0]
        kept = _bound(plan, records[1:])[0].get(self.seat, None if "bindings" in plan else {})
        if kept is None or kept.get("limits", limits_digest({})) != limits_digest(self.limits):
            return None
        self.pipeline = "pipeline" in plan
        found = {**kept, "workspace": plan["workspace"]}
        self._first_bound = self._first_bound or found
        return found if found == self._first_bound else None

    def _run(self) -> list[dict] | None:
        """`run.jsonl` as `inspect` reads it, only under a plan of this run in this log's ordered schema."""
        try:
            if self._directory is None:
                return None
            records, _ = _read(self._directory, RUN_LOG, self.path)
        except (OSError, datadir.UnsafeDataDir, Unavailable):
            return None
        plan = records[0] if records else {"event": None}
        sound = plan["event"] == "plan" and plan["run"] == self.run and plan["schema"] == self.schema
        return records if sound and self.ordered else None

    def seated(self, me: Any) -> bool:
        """Whether the host's `whoami` for the credentials a bridge was handed is the seat the run's record saved.

        It must show an ephemeral guest on the plan's workspace, under this run's own alias for this seat and
        with the code of the seat's one `identity` line. So another seat's binding, another workspace's and a
        role's login are not this seat, and nothing of the credentials is saved to say so.
        """
        bound, records = self.bound(), self._run()
        if not records:
            return False
        identities = [one for one in records if one["event"] == "identity" and one["seat"] == self.seat]
        if bound is None or not isinstance(me, dict) or len(identities) != 1 or identities[0]["code"] is None:
            return False
        if "scope" in records[0] and identities[0].get("inspector") != inspector_digest(self.alias_id):
            return False
        own = {"alias": f"swarm-{self.run}-{self.seat}", "code": identities[0]["code"], "workspace": bound["workspace"]}
        own |= {"credential_role": "guest", "effective_role": "guest", "agent_kind": "ephemeral"}
        return all(me.get(name) == value for name, value in own.items())

    def _ended(self, attempt: int | None) -> dict[str, Any]:
        return {"seat": self.seat, **({} if attempt is None else {"attempt": attempt})}

    def rejected(
        self, problem: str, attempt: int | None = None, field: str | None = None, reason: str | None = None
    ) -> bool:
        """Save that a submitted result was turned away, by a word from `PROBLEMS`, and the `attempt` that ends.

        `field` is where the form refused it, as `FIELD` spells it, and `reason` the word its check gave. Only
        a log of schema `DIAGNOSTICS` keeps them, beside the attempt, and only what the seat's sealed form has:
        a field within the number it defines, and beside it a reason it declares for a failed check. Anything
        else is left out and the line is saved without it, so the attempt's detail is unknown.
        """
        detail: dict[str, str] = {}
        place = FIELD.fullmatch(field) if self.detailed and attempt is not None and isinstance(field, str) else None
        if place and int(place[1] or 0) <= len(self._form.get("fields") or ()):
            detail["field"] = place[0]
            declared = self._form.get("reasons") or ()
            if problem == "failed_check" and isinstance(reason, str) and reason in REASONS and reason in declared:
                detail["check_reason"] = reason
        return self._save("rejected", {**self._ended(attempt), "problem": problem, **detail}, self._open)

    def blocked(self, attempt: int | None = None, cause: str | None = None) -> bool:
        """Save that a call to a tool that writes was refused, or is not known to have been made.

        The bridge refused it before anything reached the host, or the host refused it, or its answer was lost
        or proves nothing. Nothing of the call is kept. The line only says that this seat tried to write and
        is not known to have, so its turn is never read as one that chose to say nothing. `attempt` is the
        submitted result it ends, when it is one, and `cause` the word from `BLOCKS` for why, which only a log
        of schema `DIAGNOSTICS` keeps.
        """
        known = {"cause": cause} if self.detailed and attempt is not None and cause is not None else {}
        return self._save("blocked", {**self._ended(attempt), **known}, self._open)

    def read_exact(self, receipt: dict[str, Any]) -> bool:
        """Save `exact_read` of the host's answer to a `get_message`, only for a target the run's record assigns.

        The targets are read from the record's own binding of this seat, so a post that a policy pins and the
        assignment does not name leaves no line.
        """
        if not self.ordered or receipt["message_id"] not in (self.bound() or {}).get("targets", ()):
            return False
        return self._save("read", {"seat": self.seat, **receipt}, self._open)

    def _spared(self, fd: int) -> dict[str, Any] | None:
        """`_open` for an `OPTIONAL` line: a log that keeps none, takes no more or is not whole is left as it is."""
        try:
            return self._open(fd) if self.evident else None
        except OSError:
            return None

    def mark(self, phase: str) -> bool:
        """Save one reading of `baton.monotonic` at a step of this bridge's start, once for this process.

        Only an `EVIDENCE` log keeps it, and no more than `MAX_MARKS` for one seat however often a client
        starts its bridge. A machine with no such clock keeps none. False means nothing was written, and
        nothing may depend on the answer: a bridge serves the same with or without it.
        """
        if not self.evident or phase not in BRIDGE_MARKS or phase in self._read:
            return False
        self._read.add(phase)
        # A process whose own `bridge_started` is not in the log saves no later step. So a log with one
        # `bridge_started` holds the steps of one process, and a reader never joins two starts into one span.
        first = phase == BRIDGE_MARKS[0]
        read = monotonic.now() if first or self._began else None
        if read is None:
            return False

        def room(fd: int) -> dict[str, Any] | None:
            if self._spared(fd) is None:
                return None
            return {} if len(_spares(self.run, self.seat, _parsed(fd)[0], "mark")) < MAX_MARKS else None

        kept = self.spare("mark", [{"seat": self.seat, "phase": phase, "clock": read[0], "ticks": read[1]}], room)
        self._began = self._began or (first and kept)
        return kept

    def conclude(self, conclusion: Any, message_id: Any, opening: Any = None) -> str:
        """Save this seat's one private conclusion about a post its own log shows it read or inspected.

        The answer is one of `CONCLUDED`. `recorded` means the line is saved: the word, the post and, for an
        inspected post, its opening (`_binding`), in this run's log for this seat, whose assignment the run's
        record seals. `repeated` means the same conclusion is already saved, and nothing is written. `conflict`
        means another is saved, which stays as it is. `unbound` means the log holds no receipt of this seat for
        that post, or for that opening, or the word is not one of `CONCLUSIONS`. Either leaves one bare line,
        up to `MAX_REFUSED` of them, that holds nothing of the call. `unavailable` means this log keeps none,
        takes no more, is not bound by the run's record or could not be written.

        All of it is judged under the same lock as the line. Nothing is forwarded, no attempt is made and no
        send is settled. A failure here stops no later send and unsettles no earlier one.
        """
        told: list[str] = []

        def judged(fd: int) -> dict[str, Any] | None:
            bound = None if self._spared(fd) is None else self.bound()
            if bound is None or "assignment_id" not in bound:  # no assignment the run's record seals for the seat
                return None
            sealed = binding_digest(bound)
            records = _parsed(fd)[0]
            kept, _, refused = _concluded(self.run, self.seat, records, sealed)
            row = _binding(self.run, self.seat, records, conclusion, message_id, opening)
            row = None if row is None else row | {"assignment": sealed}
            if row is not None and kept in ([], [row]):
                told.append(CONCLUDED[1] if kept else CONCLUDED[0])
                return None if kept else row
            told.append(CONCLUDED[3] if row is None else CONCLUDED[2])
            return {} if refused < MAX_REFUSED else None

        saved = self.spare("concluded", [{"seat": self.seat}], judged)
        word = told[0] if told else CONCLUDED[4]
        return word if saved or word != CONCLUDED[0] else CONCLUDED[4]

    def inspected(self, receipt: dict[str, str], reply_path: str | None = None) -> bool:
        """Save the host's receipt for one inspection: the observation's ID, the post and the opening.

        The receipt is `inspection` of the host's whole answer, so each value has its checked shape. This
        line is what ties the host's observation to this run and seat. Beside it goes a digest of the alias ID
        the launcher gave this seat's bridge, which a report holds against the host's own inspector. Nothing
        the model sent is read for either. `reply_path` is the bridge's own word from `REPLY_PATHS` for this
        question, in the same line, and None leaves it unknown.
        """
        own = {"seat": self.seat, "inspector": inspector_digest(self.alias_id)}
        known = {} if reply_path is None else {"reply_path": reply_path}
        return self._save("inspected", {**receipt, **own, **known}, self._open)

    def intent(
        self, arguments: dict[str, Any], payload: str | None = None, attempt: int | None = None, allowed: int = 0
    ) -> tuple[dict[str, Any], str | None]:
        """The arguments to forward, with a request ID, and this send's key. No key means it was not saved.

        `payload` is the digest of the text of a seat's one accepted result. It is saved with the intent, and
        under the same lock no second such send is taken once one was posted or may have been. `attempt` is
        the saved attempt that this intent ends, so the send is bound to it before anything leaves, and
        `allowed` is the form's corrections. An ordered log judges all of it under that lock (`_due`).

        A request ID the model chose is forwarded unchanged, so its retry still replays on the host. It is
        saved only as a digest. Otherwise the bridge makes one in the host's own format and saves it whole.
        `references` goes on as the host reads it (`as_sent`), so the digest, the call and the later
        comparison with the answer all use one value.
        """
        given = arguments.get("request_id")
        explicit = isinstance(given, str) and bool(given)
        request_id = given if explicit else new_request_id()
        forwarded = {**as_sent(arguments), "request_id": request_id}
        send = secrets.token_hex(8)
        fields = {
            "seat": self.seat,
            "send": send,
            "request": request_hash(request_id),
            "request_id": None if explicit else request_id,
            "digest": send_digest(self.alias_id, forwarded),
            **({} if payload is None else {"payload": payload}),
            **({} if attempt is None else {"attempt": attempt}),
        }
        judged: Any = self._open if payload is None else self._only
        if self.ordered:
            judged = functools.partial(self._due, payload=payload, attempt=attempt, allowed=allowed)
        return forwarded, send if self._save("intent", fields, judged) else None

    def result(self, send: str, reply: Any, sent: dict[str, Any]) -> str | None:
        """Save what the host's reply to one send proves, and give that status. None means it was not saved.

        `reply` is the MCP result as it came, or None when none came. The whole result is read before it
        counts for anything. An `unknown` send keeps how far it is known to have come as its `stage`.

        A result that settles the send takes two lines. The result is written and synced first. Only then is
        its `saved` line written, and a reader counts the result only with that line after it. So a result
        whose own save failed, here None, is never read as settled, even when its bytes reached the file and
        the seat's marker could not be removed. If the `saved` line fails instead, the result is already
        kept and is still returned. The record then reads the send as settled or as `unknown`, by whether
        that line reached the file, and both are true to what the host answered.
        """
        if reply is None:
            found = {"status": "unknown", "stage": "no_reply"}
        else:
            answer = answer_of(reply)
            found = verdict(answer, bool(reply.is_error), sent)
            if self.evident and found.get("refusal") == "limit_exceeded":
                records = self._run()
                if records and "scope" in records[0]:
                    found["limit"] = answer["limit"]  # the exact post limit checked by verdict
            if found["status"] == "unknown":
                found["stage"] = "unusable_reply"
        if not self._save("result", {"seat": self.seat, "send": send, **found}, self._open):
            return None
        if found["status"] != "unknown":
            self._save("saved", {"seat": self.seat, "send": send}, self._open)
        return found["status"]


def _read(directory: int, name: str, path: Path, *, strict: bool = False) -> tuple[list[dict], int]:
    """A log's well-formed records in order, and how many of its lines are damaged."""
    fd = datadir.open_file(directory, name, os.O_RDONLY | os.O_NONBLOCK, directory=path)
    try:
        if os.fstat(fd).st_nlink != 1:
            raise Unavailable("the run's record holds a file with more than one name")
        # Offline inspection may read past a stuck writer. A decision to start work needs a locked read.
        if not _lock(fd, fcntl.LOCK_SH, LOCK_WAIT if strict else 1.0) and strict:
            raise Unavailable("another writer holds the seat's send log")
        return _parsed(fd)
    finally:
        os.close(fd)


def inspect(value: str | Path) -> dict[str, Any]:
    """Read a saved run. A seat counts as untouched or finished only on intact, consistent evidence."""
    return _snapshot(Path(value))[2]


def fingerprint(record: dict[str, Any]) -> str:
    """The complete inspected receipt, including optional evidence."""
    data = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return prompt_digest(data)


def _snapshot(path: Path) -> tuple[set[str], list[dict], dict[str, Any]]:
    """Keep the inventory and the lines behind the report for a supervisor reopening this record."""
    if not path.is_absolute():
        raise Unavailable("name the run's record by its absolute directory")
    try:
        with datadir.opened(path, create=False) as directory:
            names = set(os.listdir(directory))
            private = stat.S_IMODE(os.fstat(directory).st_mode) == 0o700
            known = all(name == RUN_LOG or SEND_LOG.fullmatch(name) or MARKER.fullmatch(name) for name in names)
            if not (private and known and RUN_LOG in names):
                raise Unavailable("this directory is not one swarm run's record")
            records, damaged = _read(directory, RUN_LOG, path)
            if not records or records[0]["event"] != "plan":
                raise Unavailable("the run's record has no readable plan, so nothing in it can be placed")
            seats = [int(name[6:-6]) for name in names if SEND_LOG.fullmatch(name)]
            logs = {seat: (*_read(directory, f"sends-{seat}.jsonl", path), _marked(directory, seat)) for seat in seats}
    except (OSError, datadir.UnsafeDataDir):
        raise Unavailable("a run's record is an existing private directory of private files") from None
    return names, records, _report(records[0], records[1:], damaged, logs)


def _bound(plan: dict, records: list[dict]) -> tuple[dict[int, dict], int]:
    """Each seat's binding on an assigned run, and how many problems the bindings have.

    Only a plan with `bindings` makes a run an assigned one. A seat keeps a binding only from a line of this
    run, saved straight after the plan, whose seat, ID, version and targets have the digest the plan holds
    for that seat. Every other `bound` line is a problem and is evidence of nothing, for its seat or any
    other. So is each seat of an assigned plan left with no binding. The other lines are read as they are.
    """
    seals = plan.get("bindings", ())
    kept: dict[int, dict] = {}
    lines, placed = 0, True
    for record in records:
        if record["event"] != "bound":
            placed = False
            continue
        lines += 1
        seat = record["seat"]
        ours = placed and record["run"] == plan["run"] and seat <= len(seals) and seat not in kept
        if ours and binding_digest(record) == seals[seat - 1]:
            kept[seat] = record
    return kept, lines + len(seals) - 2 * len(kept)


def _assigned(plan: dict, record: dict) -> bool:
    # Even on a shared goal, B can add a brief. Check the same draw and every seat's full prompt digest.
    expected = plan["agents"] if "rollout" in plan else len(plan.get("bindings", ()))
    return len(record.get("assignments", ())) == expected and record.get("rollout_digest") == plan.get(
        "rollout", {}
    ).get("digest")


def _replay(plan: dict, records: list[dict]) -> tuple[dict[str, dict], dict[int, dict[str, dict]], int]:
    """The launcher's lines that follow from the ones before them, for the run and each seat, and how many do not."""
    run: dict[str, dict] = {}
    seats: dict[int, dict[str, dict]] = {number: {} for number in range(1, plan["agents"] + 1)}
    damaged = 0
    records = [record for record in records if record["event"] != "bound"]  # read apart, by `_bound`
    for record in records:
        event, seat = record["event"], record.get("seat")
        known = run if seat is None else seats.get(seat)
        follows = (
            record["run"] == plan["run"]
            and event in RUN_EVENTS
            and event != "plan"
            and known is not None
            and event not in known
            and not run.keys() & {"finished", "aborted"}
        )
        if follows and seat is not None:
            follows = "assigned" in run and "outcome" not in seats[seat] and _next(plan, run, seats[seat], record)
        if follows and event == "assigned":
            follows = _assigned(plan, record)
        if follows and event == "finished":
            follows = all("outcome" in each for each in seats.values())
        if follows and known is not None:
            known[event] = record
        else:
            damaged += 1
    return run, seats, damaged


def _next(plan: dict, run: dict[str, dict], known: dict[str, dict], record: dict) -> bool:
    """Whether a seat's line is the launcher's next step for it, about this run's own alias and assignment.

    With assignments or a rollout each seat starts on a prompt of its own. Its marker must carry the digest
    the run saved for that seat beforehand. Otherwise every seat shares the same prompt and digest.
    """
    event = record["event"]
    own = run["assigned"].get("assignments")
    expected = own[record["seat"] - 1] if own else run["assigned"]["assignment"]
    stage = sum(name in known for name in STAGES)
    if event == "outcome":
        if record.get("reason") == "insufficient_scope" and "scope" not in plan:
            return False
        # The one-shot private pipeline uses the same admission guard without a generic resume scope.
        private = "pipeline" in plan and plan["schema"] == EVIDENCE and "rollout" not in plan
        one_shot = private and plan["agents"] == 1
        if record["outcome"] == "not_started" and stage == 1 and ("scope" in plan or one_shot):
            return True  # cancelled at admission, before binding
        if record["outcome"] == "failed":
            return stage == 3 if record["reason"] != "local_setup" else stage < 3
        return stage in ENDS[record["outcome"]]
    if event == "identity":
        alias = f"swarm-{plan['run']}-{record['seat']}"
        if record["alias"] != alias or ("inspector" in record) != ("scope" in plan):
            return False
    if event == "starting" and (record["assignment"] != expected or ("marker" in record) != ("scope" in plan)):
        return False
    return STAGES[event] == stage + 1


Read = tuple[list[dict], int, bool]


def _sends(
    run: str,
    seat: int,
    log: Read | None,
    schema: int = SCHEMA,
    *,
    recoverable: bool = False,
    outcome: str | None = None,
) -> tuple[list[dict], str | None, bool, list[dict[str, Any]] | None]:
    """One seat's sends in order, how far its log can be trusted, whether it shows more than the launcher's hand,
    and its attempts, which are None for a log that orders none.

    An intent with no saved answer stays `unknown`. The log is `complete` only when the launcher opened it,
    every send in it has its answer, the launcher closed it with the right count and nothing is out of place.
    `schema` is the one the run's plan asked for. A log that is marked with any other is `damaged`, and an
    attempt that no line ends leaves an ordered log `incomplete`.

    Each send's `stage` is how far the record shows it came. A settled send is `answered`. An `unknown` one
    keeps the stage its bridge saved. With no saved answer it is `result_unsaved` where the bridge is known
    to have failed to keep its log. Otherwise, as in a record from before stages, it is `unestablished`.
    """
    if log is None:
        return [], None, False, None
    records, torn, marked = log
    if not recoverable and any("limit" in record for record in records):
        records = [record for record in records if "limit" not in record]
        torn += 1
    sends, damaged, closed, tries = _scan(run, seat, records)
    answered = [send.pop("answered") for send in sends]
    ended = all(answered) and not _cut(tries)
    # On a recoverable run a durable outcome follows a verified close, even after killing a process.
    unfinished = not ended and outcome not in ("interrupted", "timed_out")
    invalid_end = recoverable and outcome is not None and (not closed or unfinished)
    if torn or damaged or _schema(records) != schema or invalid_end:
        coverage = "damaged"
    elif not marked:  # the seat's bridge removed the marker when it could not keep the log
        coverage = "failed"
    else:
        coverage = "complete" if closed and ended else "incomplete"
    for send, saved in zip(sends, answered, strict=True):
        if send["status"] != "unknown":
            send["stage"] = "answered"
        elif not saved:  # a result with no `saved` line already has its stage
            send.setdefault("stage", "result_unsaved" if coverage == "failed" else "unestablished")
        else:
            send.setdefault("stage", "unestablished")
    noted = any(_noted(run, seat, records, event) for event in (*NOTES, "attempt"))
    return sends, coverage, coverage == "damaged" or bool(sends) or noted, tries


def _ran(known: dict[str, dict]) -> bool:
    """Whether the launcher saved both a start marker and an outcome that a client can have produced."""
    outcome = known.get("outcome")
    if "starting" not in known or outcome is None:
        return False
    return (outcome["outcome"], outcome.get("reason")) not in NEVER_RAN


def _allocation(plan: dict, bound: dict[int, dict]) -> dict[str, Any] | None:
    draw = plan.get("rollout")
    if draw is None:
        return None
    keys = None
    if "bindings" in plan:
        keys = [(row["assignment_id"], row["assignment_version"]) for _, row in sorted(bound.items())]
    if not allocation.matches(draw, plan["workspace"], keys, plan["agents"]):
        raise Unavailable("the saved rollout does not match the run's seats")
    return draw


def _report(plan: dict, records: list[dict], damaged: int, logs: dict[int, Read]) -> dict[str, Any]:
    bound, unbound = _bound(plan, records)
    draw = _allocation(plan, bound)
    run, seats, broken = _replay(plan, records)
    damaged += unbound
    turned = {number: _rejected(plan["run"], number, log[0]) for number, log in logs.items()}
    looked = {number: _inspected(plan["run"], number, log[0]) for number, log in logs.items()}
    stopped = {number: len(_noted(plan["run"], number, log[0], "blocked")) for number, log in logs.items()}
    settled = {number: _settled(plan["run"], number, log[0]) for number, log in logs.items()}
    reads = {number: _exact_reads(plan["run"], number, log[0]) for number, log in logs.items()}
    # Only an `EVIDENCE` plan's logs hold optional lines. They are shown apart and change nothing else here.
    spare = plan["schema"] == EVIDENCE
    seals = {number: binding_digest(line) for number, line in bound.items()}  # only of a binding the plan seals
    witnessed = {
        number: _witnessed(plan["run"], number, log[0], seals.get(number)) for number, log in logs.items() if spare
    }
    if "pipeline" in plan:
        for number, line in bound.items():
            if number in logs:
                witnessed[number]["early_sends"] = _early_sends(logs[number][0], line["targets"])
    ordered = plan["schema"] in ORDERED
    read = {
        number: _sends(
            plan["run"],
            number,
            logs.pop(number, None),
            plan["schema"],
            recoverable="scope" in plan,
            outcome=known.get("outcome", {}).get("outcome"),
        )
        for number, known in seats.items()
    }
    # Sends where the launcher's lines say no client ran, and files for seats the plan lacks, are damage too.
    written = [known for number, known in seats.items() if read[number][2]]
    contradicted = sum("outcome" in known and not _ran(known) for known in written)
    unstarted = sum("starting" not in known for known in written)
    damaged += broken + contradicted + unstarted + len(logs)
    listed = []
    for number, known in seats.items():
        sends, coverage, wrote, tries = read[number]
        outcome, marker, identity = known.get("outcome"), known.get("starting"), known.get("identity", {})
        if _ran(known):
            state = "returned"
        elif wrote or (outcome is None and (marker or damaged)):
            state = "may_have_started"  # a marker, a send, or a lost line that could have been this seat's marker
        else:
            state = "admitted" if "admitted" in known else "untouched"
        listed.append(
            {
                "seat": number,
                "run": plan["run"],
                "assignment": marker["assignment"] if marker else None,
                **(allocation.selected(draw, number) if draw else {}),
                **{name: bound[number][name] for name in (*WORK, *POLICY, SELECTION) if name in bound.get(number, ())},
                "state": state,
                "alias": identity.get("alias"),
                "code": identity.get("code"),
                "outcome": outcome["outcome"] if outcome else None,
                **({name: outcome[name] for name in ("reason", "seconds") if name in outcome} if outcome else {}),
                "send_log": coverage or ("missing" if marker else None),
                "sends": sends,
                **({"rejected": turned.get(number, [])} if "result_type" in bound.get(number, ()) else {}),
                # Only a seat that has either holds these, so a record from before them reads as it did.
                **({"inspections": looked[number]} if looked.get(number) else {}),
                **({"blocked_writes": stopped[number]} if stopped.get(number) else {}),
                **({"settled": settled[number]} if settled.get(number) else {}),
                # Only a seat whose log orders them has its attempts, each with how it ended, and its exact reads.
                **({} if tries is None else {"attempts": tries, "reads": reads.get(number, [])}),
                # Only a seat with a log of an `EVIDENCE` record has `evidence`, the optional lines it holds.
                **witnessed.get(number, {}),
            }
        )
    ended = "finished" if "finished" in run else "aborted" if "aborted" in run else "unfinished"
    return {
        "schema": SCHEMA,
        "run": {
            "id": plan["run"],
            "state": "damaged" if damaged else ended,
            "damaged_records": damaged,
            **({"record_schema": plan["schema"]} if ordered else {}),  # absent for schema 1, which reads as it did
            **{name: plan[name] for name in ("workspace", "provider", "model", "agents")},
            **({"rollout": draw} if draw else {}),
            **({"pipeline": plan["pipeline"]} if "pipeline" in plan else {}),
            "assignment": run["assigned"]["assignment"] if "assigned" in run else None,
            "planned_at": plan["at"],
            "ended_at": run[ended]["at"] if ended in run else None,
        },
        "states": {
            name: sum(seat["state"] == name for seat in listed)
            for name in ("untouched", "admitted", "may_have_started", "returned")
        },
        "seats": listed,
        **({"arm_counts": allocation.counts(listed)} if draw else {}),
    }


def _counts(sends: list[dict]) -> dict[str, int]:
    return {status: sum(send["status"] == status for send in sends) for status in SEND_STATUSES}


def summary(value: str | Path) -> dict[str, Any]:
    """The compact account of a saved run that `swarm status` prints, from the same reading as `inspect`.

    Each seat keeps how far it came, how it ended and how far its send log can be trusted. Its sends are
    counted by status and not listed, so the account is bounded by the run's seat count. Nothing here says
    whether a client is alive, whether work is done or accepted, or whether anything is safe to run again.
    """
    saved = inspect(value)
    shown = ("seat", *WORK[:2], *POLICY, SELECTION, "state", "alias", "code", "outcome", "reason", "send_log")
    shown += ("arm", "provider", "model")
    seats = []
    for seat in saved["seats"]:
        counted: dict[str, Any] = {"sends": _counts(seat["sends"])}
        if "rejected" in seat:
            counted["rejected"] = len(seat["rejected"])
        seats.append({name: seat[name] for name in shown if name in seat} | counted)
    run = {name: saved["run"][name] for name in ("id", "state", "damaged_records", "workspace", "agents")}
    counts = {"arm_counts": saved["arm_counts"]} if "arm_counts" in saved else {}
    return {"run": run, "states": saved["states"], "seats": seats, **counts}
