"""The host owner's report of which open questions drew a deliberate inspection, and what followed. It only reads.

    baton index open-post-attention --conversation C [--message-id M] [--record DIR]...

A row is one question and one opening of it. Its inspectors are the distinct aliases and roles whose
`inspect_open_post` the host served in that opening (`baton.messages.inspections`). Each inspector lands in
exactly one of three groups, by these rules in order.

1. A linked responder later replied to the exact question, or named it in `references` as a review or a
   correction. Later means after the board position its inspection saw, through the reply that closed the
   round, or through the report's head while the round is open. The board alone shows this, so it needs no
   record and holds for a guest whose client died after posting. It proves no answer correct and settles nothing.
2. A turn completed without a linked follow-up when a saved run proves it. One seat of the records given holds
   the host's receipt for that observation, the run is of this workspace and undamaged, the seat's client
   returned and completed, its send log is complete with every send stored, no write of its was refused or
   left uncertain and every post it stored is on the board at or before the report's head. Such a turn is
   `silent`. It is `abstained` or `contested` only when the seat's one checked result says so, the post is the
   one its bridge saved, it was posted in this round after the inspection, and this question is the seat's
   only inspection and its assignment's only target.
3. Everyone else is other or unknown, with the reason. An uncertain or refused send, a timeout, a turn that was
   interrupted or is still running, a missing or damaged record, a receipt two seats hold and a checked result
   that cannot be proven or tied to one question are all here. None of them is evidence that anyone passed,
   and a proof that fails never reads as silence.

`possible_passes` counts only silent turns of seats whose supervisor declared `choice`, and only those that
could have answered this question and ended while the round was still open. It is a candidate for a reader to
weigh. Baton records no decline, no failed investigation and no difficulty.

Every silent turn of a `choice` seat is counted under exactly one of `PASSES`, by `_chance`, so the five add up
to those turns and none of them changes a group. The first test is the route. The seat's bridge saved
`reply_path` on the inspection's receipt from the tools, targets and result form it really held: `allowed` when
a post linked to this question was open to the seat, `unavailable` when none was. `unavailable` is
`reply_route_unavailable`. A receipt without the key, as every earlier record has, is `reply_route_unproven`.
Such a turn stays a completed, silent turn, and its silence is no pass. Nothing is inferred from a policy's
name, a model's words or the tools a seat is supposed to have. Only a turn with a proven route goes on to the
order below.

`eligible_choice_turns` is what `possible_passes` is out of. It counts the inspectors tied to a `choice` seat
whose turn completed with whole evidence (`quiet`), whose receipt says `allowed` and whose turn ended while
the round was open, whatever they then did: a linked response, an explicit result or silence. So it is never
less than `possible_passes`. A linked responder with no such record is still a linked responder, and is only
not in this count. `by_model` gives both numbers for each model a record proves, and they add up to the
round's.

A round that is open at the snapshot was open when every such turn ended. For a closed round the order is
proven or it is unknown (`_order`). The host kept a reading of one clock in the transaction that resolved the
round, and the launcher kept one in the seat's closing line after its client returned. Both name their clock
(`baton.monotonic`). With the same clock, a turn read before the close is a possible pass and a turn read after
it is `closed_before_completion`: the question was settled before the launcher saw the turn end, so its
silence says nothing. With no reading on either side, two clocks or equal readings it is `pass_order_unknown`.
No wall clock, post time or file time ever orders them.

A seat's selection, model and outcome come only from the run's record, tied to an inspection by the
observation ID the seat's bridge saved from the host's answer. Beside it the bridge saved a digest of the alias
ID the launcher gave it, and that must be the host's own inspector. Nothing a model wrote and no alias name
decides them. The alias's name and code are checked only to refuse a record that disagrees with the host. Two
receipts of one seat that disagree, and a receipt in a damaged log, tie nothing to anyone.

`by_model` holds only models a record proves. Inspectors with no such proof are counted in `model_unverified`.

The report is read at a stated snapshot: a board position and a last inspection. A cursor carries both and the
place of the last round shown, sealed with a digest of the question, the workspace and every record as read. A
later page counts as the first did. A cursor that is not exactly one this report gave for the same question,
workspace, records, snapshot and place is refused in fixed words, and the caller starts again.

Any number of records may be given. Each is read by itself before the snapshot and only its digest, its run's
line and its counts are kept. After the snapshot every one is read once more, for the observations of the page.
One that no longer reads as it did, readable or not, refuses the report (`CHANGED`).

`report(submission=...)` adds the stricter count `ELIGIBILITY` beside all of the above and changes none of it
(`_Judge.strict`). It places every inspector once more: under one of `CLEAN`, or under `excluded` with the reason.
`eligible` is the three of `CLEAN` together and `clean_silent` is the only one a consumer may read as a pass.
`rate` is one over the other and null with nothing eligible. Each needs a `choice` seat tied to this inspector,
whose turn completed with whole evidence (`quiet`), in a record that orders attempts (`receipts.ATTEMPTS`), with
`reply_path` `allowed` on its receipt. This question must be the seat's one inspection in its record and the
alias's one inspection on the host at the report's snapshot, so an inspection whose receipt was lost counts.
The host's counts are one grouped read a page (`_Judge.inspected`), made only for a turn that has an entry.
Each then ends at one place (`_Judge.ended`):

- `responded` at the first post the seat's own log stored that links to the question in this round after the
  inspection. The board proves the round was open at that send, so the reply that closes a round keeps its
  place. Every post the seat stored must be such a link. A link no such send explains is `link_unrecorded`.
- `explicit` at the seat's one checked `none` or `contested` result, as `said` proves it.
- `clean_silent` at the launcher's reading of the turn's end, with no send and no attempt at all and a round
  proven open at that reading (`_order`). With no reading it is `settlement_unread` in an open round and
  `pass_order_unknown` in a closed one.

None of that shows what the client did before a call reached the bridge. So each also needs the caller's one
`EVIDENCE` entry for that workspace, run and seat, and it must repeat exactly what this report found: the
observation, question and opening, the `route` the seat would answer by, `until` as the place above, and
`writes` as the number of posts the record stored. With it go the words of `POSITIVE`. A stored reply
proves that send and nothing about an approval that failed before it, so a response needs the entry too.
Without one it is `evidence_missing`, and with one that differs in anything `evidence_unmatched`. Either way it
keeps its group in the report above. Nothing else stands in for an entry: no record, model statement, tool
annotation, order of a client's output, trial post or absence of an error. Baton cannot check an entry's words.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any

from baton import aliases
from baton.database import Connection
from baton.errors import InvalidRequest, UnknownMessage
from baton.messages import inspections
from baton.swarm import evidence, policy, receipts, results
from baton.swarm.readings import Readings
from baton.swarm.recovery import CONVERSATION_ID

SCHEMA = 1
# What `host_evidence` returns for `evidence.offers`. Raise the version when a key changes meaning.
HOST_EVIDENCE = evidence.HOST
GROUPS = ("linked_responders", "completed_without_follow_up", "other_or_unknown")
SELECTIONS = (*receipts.SELECTIONS, "unknown")
EXPLICIT = {"none": "abstained", "contested": "contested"}  # a checked result's kind, as the report names it
QUIET = ("silent", *EXPLICIT.values())  # how a completed turn without a linked follow-up is named
# Where a silent turn of a `choice` seat is counted (`_chance`): the first three by whether it ended while its
# round was open (`_order`), the last two when its bridge did not prove it a way to answer, or proved it none.
PASSES = (
    "possible_passes",
    "closed_before_completion",
    "pass_order_unknown",
    "reply_route_unproven",
    "reply_route_unavailable",
)
ELIGIBLE = "eligible_choice_turns"  # what `possible_passes` is out of
# The stricter count a caller asks for with `submission`. Raise the version when a key or a rule changes meaning.
ELIGIBILITY = "pass-eligibility/v1"
CLEAN = ("clean_silent", "responded", "explicit")  # what `ELIGIBILITY` counts as eligible. Only the first is a pass
# One entry of a caller's evidence: whose turn it is about, what this report must find the same, and the facts
# of that turn no host or record can rebuild, each in the one word that counts. Any other word counts against.
WHO = ("workspace", "run", "seat")
BOUND = ("observation", "message_id", "opening", "route", "until", "writes")
POSITIVE = {
    "client": "permitted",
    "approvals": "none_failed",
    "checker": "viable",
    "allowance": "held",
    "path": "working",
}
EVIDENCE = frozenset({*WHO, *BOUND, *POSITIVE})
GIVEN = "submission is {} or {'evidence': [entries]}, each entry with exactly the keys of EVIDENCE and one a seat"
# Two whole numbers of a size a database holds, the last round shown as a post or a step, and the seal.
CURSOR = re.compile(r"([0-9]{1,19})\.([0-9]{1,19})\.(msg_[a-f0-9]{16}|[1-9][0-9]{0,9})\.[a-f0-9]{64}")
CHANGED = "a record changed while this report was being read, so nothing is reported. Start again without --cursor"
RESTART = (
    "the question, the workspace or a record has changed since this cursor was made, or the cursor is not one "
    "this report gave. Start again without --cursor"
)
ZERO = "no recorded inspections in scope"


def report(
    conn: Connection,
    config: Any,
    conversation_id: str,
    *,
    message_id: str | None = None,
    records: list[str] | tuple[str, ...] = (),
    limit: int = 20,
    cursor: str | None = None,
    submission: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """One page of the report for a conversation, or for every round of one question in it.

    `records` are saved swarm runs by their absolute directories, each named once, as many as there are. A record
    that cannot be read is listed as a gap and proves nothing. `cursor` is the `next_cursor` of the page before.

    Every call is given the whole set. Counts from calls given parts of it do not add up: each would count the
    same inspectors again, and none would see a receipt that seats of two parts both hold.

    `submission` asks for `ELIGIBILITY` as well. Left out, the report is exactly what it was. Given, the page
    gains `eligibility` and so does each round, and nothing else changes. It is `{}` from a caller with no
    evidence, for whom nothing is eligible, or `{"evidence": [entry, ...]}` from the trusted program that ran
    the seats. An entry is one seat's turn and has exactly the keys of `EVIDENCE`:

    - `workspace`, `run` and `seat` name the turn. Two entries for one turn are refused.
    - `observation`, `message_id` and `opening` are the one inspection it is about, as the seat's receipt has it.
    - `route` is the tool the seat would answer by, `send_message` or `submit_result`.
    - `until` is where the entry's window ends, from the inspection on. For a turn that posted it is
      `{"send": key}`, the record's key of its first linked post or its explicit result. For a silent turn it
      is the record's `settled` reading, `{"clock": ..., "ticks": ...}`.
    - `writes` is how many calls to any tool that writes the client made in the whole turn, recorded or not.
    - `client` is `permitted` when the client's configuration let that route's tool be called.
    - `approvals` is `none_failed` when the client's whole account of the window holds no approval that failed
      or was refused.
    - `checker` is `viable` when the route would have accepted a valid linked answer about this exact question
      throughout the window, or has no check. That a check ran, or may be executed, does not show it.
    - `allowance` is `held` when the host would have stored a linked post of this seat throughout the window:
      its binding lived and a slot was left, up to just before an actual send, which may spend the last one,
      or up to a silence's settlement. No later read of the host can show that.
    - `path` is `working` when the client, the seat's bridge and the host were seen to work together through
      that same window, with no failure of any of them. A bridge that died after the inspection is not one.

    Each word is given only from what the caller saw at the time, and anything it did not see is `unknown`.
    Any other word, and an entry that differs from what this report finds in a value or in its kind, counts
    against the turn. Baton cannot check the words. Anything of another shape is refused (`GIVEN`). Every
    page of a walk is given the same `submission`, which the cursor seals.
    """
    _validate(conversation_id, () if message_id is None else (message_id,))
    if type(limit) is not int or not 1 <= limit <= inspections.MAX_ROUNDS:
        raise InvalidRequest(f"a page holds 1 to {inspections.MAX_ROUNDS} rounds")
    if len(set(records)) != len(records):
        raise InvalidRequest("give each record once")
    workspace = config.workspace.name if config.workspace else None
    # Every record is read before the snapshot and again after it, one at a time. Only a digest and a short
    # account of each stay, and the two readings must agree.
    seal = hashlib.sha256(json.dumps([conversation_id, message_id, workspace]).encode())
    read: list[bytes] = []
    runs = _coverage(_before(records, seal, read), workspace)
    told: dict | None = None
    strict: dict[str, Any] = {}
    if submission is not None:
        told, strict = _submitted(submission, seal)
    inputs = seal.hexdigest()
    with conn.snapshot():
        through_seq, observations_through = inspections.head(conn, conversation_id)
        after: str | int | None = None
        if cursor is not None:
            through_seq, observations_through, after = _resume(
                conn, cursor, inputs, conversation_id, message_id, through_seq, observations_through
            )
        # The place is the last step listed, or the last tracked post this page looked at, listed or not.
        found, place = inspections.page(
            conn,
            config,
            conversation_id,
            through_seq=through_seq,
            observations_through=observations_through,
            message_id=message_id,
            after=after,
            limit=limit,
        )
    # No read of the database is held open over the records. The page is fixed by its snapshot, and what the
    # judge reads next is posts and aliases by their IDs.
    wanted = {one["id"] for each in found for one in each["observations"]}
    held = _holders(runs, _after(records, read), wanted)
    with conn.snapshot():
        since = inspections.since(conn)
        judge = _Judge(conn, conversation_id, workspace, through_seq, runs, held, told, observations_through)
        listed = [_round(one, judge, since) for one in found]
    following = None
    if place is not None:
        following = _cursor(inputs, through_seq, observations_through, place)
    return {
        "schema": SCHEMA,
        "workspace": workspace,
        "conversation_id": conversation_id,
        "message_id": message_id,
        "snapshot": {"through_seq": through_seq, "observations_through": observations_through},
        "observation_window": {"since": since, "through_seq": through_seq},
        "scope": {
            "rounds": "every_round_of_one_question" if message_id is not None else "open_questions",
            "counted": "distinct inspectors of one question and opening in this workspace",
            "zero": ZERO,
        },
        "run_coverage": {"records": [run["shown"] for run in runs]},
        "page": {"limit": limit, "next_cursor": following},
        "rounds": listed,
        **strict,
    }


def _validate(conversation_id: str, questions: Sequence[str]) -> None:
    if not isinstance(conversation_id, str) or not CONVERSATION_ID.fullmatch(conversation_id):
        raise InvalidRequest("the conversation is named by its conv_ ID")
    if any(not receipts.FIELDS["message_id"](mid) for mid in questions):
        raise InvalidRequest("--message-id names one tracked post by its msg_ ID")


def rounds(
    conn: Connection,
    config: Any,
    conversation_id: str,
    questions: Sequence[str],
    *,
    records: Sequence[str | Path] = (),
    readings: Readings | None = None,
    submission: dict[str, list[dict[str, Any]]] | None = None,
    verify_snapshot: Callable[[dict[str, int]], None] | None = None,
) -> dict[str, Any]:
    """Judge all rounds of several tracked posts for a trusted caller at one board snapshot.

    The same records serve every question. Use the operation's own `readings` when other reads must
    agree with this one. As in `report`, the optional `submission` adds a separate eligibility count.
    Unknown questions are omitted. Coverage is absent (None) if all supplied IDs are unknown. With no
    questions, check the ordinary first page for coverage and return no rounds. A caller with a
    pinned snapshot can reject it by raising in `verify_snapshot`. This runs once on the first
    recognized page, before scoring or further paging, and never for an all-unknown batch.
    """
    _validate(conversation_id, questions)
    paths = tuple(map(Path, records))
    if len(set(paths)) != len(paths):
        raise InvalidRequest("give each record once")
    workspace = config.workspace.name if config.workspace else None
    if readings is None:
        readings = Readings()
    try:
        saved = [_inspect(path, readings) for path in paths]
    except OSError:
        raise InvalidRequest(CHANGED) from None
    runs = _coverage(saved, workspace)
    held = _holders(runs, saved)
    told, strict = _submitted(submission) if submission is not None else (None, {})
    found = {}
    with conn.snapshot():
        through, kept = inspections.head(conn, conversation_id)
        since = inspections.since(conn)
        judge = _Judge(conn, conversation_id, workspace, through, runs, held, told, kept)
        if not questions:
            _walk(judge, config, None, since, verify_snapshot)
        for mid in dict.fromkeys(questions):
            listed = _walk(judge, config, mid, since, None if found else verify_snapshot)
            if listed is not None:
                found[mid] = listed
    if not readings.steady(paths):
        raise InvalidRequest(CHANGED)
    return {
        "snapshot": {"through_seq": through, "observations_through": kept},
        "run_coverage": {"records": [run["shown"] for run in runs]} if found or not questions else None,
        "rounds": found,
        **strict,
    }


def _walk(
    judge: _Judge,
    config: Any,
    mid: str | None,
    since: str | None,
    verify_snapshot: Callable[[dict[str, int]], None] | None,
) -> list[dict[str, Any]] | None:
    """One question's entire history, or the unfiltered first page when checking coverage alone."""
    listed = []
    after = None
    while True:
        try:
            page, after = inspections.page(
                judge.conn,
                config,
                judge.conversation_id,
                through_seq=judge.head,
                observations_through=judge.kept,
                message_id=mid,
                after=after,
            )
        except UnknownMessage:
            if mid is None:
                raise
            return None
        if verify_snapshot is not None:
            verify_snapshot({"through_seq": judge.head, "observations_through": judge.kept})
            verify_snapshot = None
        listed.extend(_round(one, judge, since) for one in page)
        if mid is None or after is None:
            return listed


def host_evidence(
    conn: Connection,
    config: Any,
    value: str | Path,
    *,
    reconciled: Any = (),
    collected: Any = (),
) -> dict[str, Any]:
    """What this host alone can show of a saved run's seats, for `evidence.offers(host=...)`. It only reads.

    The record at `value` is read as `evidence.view` reads it, with the same `reconciled` and `collected`. A
    seat is on this host when the record is of this host's workspace and the alias the launcher saved for it
    exists here under that name with that code. For each such seat, at one snapshot:

    - `inspections` is every inspection the host kept for that alias in this workspace, in the order kept, as
      `observation`, `message_id` and `opening`. So one whose reply never reached the seat's bridge is here.
      An ordinary read leaves no row and is never one.
    - `linked` has, for each target of the seat's sealed assignment that it followed up, the posts of that
      alias that reply to the target or name it in `references`, oldest first. So a post whose receipt was
      lost is here once the host stored it. A target with none is left out, and that is a finding: every
      target of the seat was looked up.

    Each entry also has `identity`, which is `evidence.seat_identity` of the seat and so names the alias and
    code it was looked up under, the `assignment` and `revision` it was taken for, `state`, which is
    `evidence.seat_state` of the seat as the record read here, and `stored`, each post the record proves for
    the seat that this host holds under that alias. The whole answer has a `seal` over everything else in it.
    `offers` proves an absence only from an entry that is still whole and still about the seat as it reads then,
    so an answer taken before a turn settled or before a recovery is taken again afterwards.

    A seat whose alias is not found, or whose code differs, is left out, and `offers` then treats it as it does
    with no host at all. Nothing is written, no inspection is recorded, and no post, step, quota or count on
    the host changes. This is evidence for a caller to weigh. It releases, schedules and scores nothing, and
    it is no part of `report`, whose counts it does not touch. The answer holds IDs and nothing else.
    """
    seen = evidence.view(value, reconciled=reconciled, collected=collected)
    workspace = inspections.workspace_of(config)
    ours = bool(workspace) and seen["run"]["workspace"] == workspace
    seats = []
    with conn.snapshot():
        through = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM post_inspections").one()[0]
        for seat in seen["seats"] if ours else ():
            named = conn.execute("SELECT id FROM aliases WHERE name = ?", (seat["alias"],)).fetchone()
            if named is not None and aliases.alias_code(named["id"]) == seat["code"]:
                seats.append(_on_host(conn, workspace, seat, named["id"]))
    found = {
        "evidence": HOST_EVIDENCE,
        "workspace": workspace or None,
        "run": seen["run"]["id"],
        "observations_through": through,
        "seats": seats,
    }
    # The seal covers all of it, so `offers` uses none of an answer that lost or gained anything since.
    return found | {"seal": evidence.host_seal(found)}


def _on_host(conn: Connection, workspace: str, seat: dict[str, Any], alias_id: str) -> dict[str, Any]:
    """One seat's entry of `host_evidence`: its alias's inspections, and its follow-ups to each of its targets.

    Both are found by index: the inspections of one post and opening, and the replies and references of one
    target, as `inspections._followed` finds them. No other post of any thread is read.
    """
    kept = conn.execute(
        "SELECT id, post_id, opening FROM post_inspections"
        " WHERE workspace = ? AND kind = 'alias' AND inspector = ? ORDER BY seq",
        (workspace, alias_id),
    ).fetchall()
    linked: dict[str, list[str]] = {}
    for target in seat["targets"] or ():
        rows = conn.execute(
            "SELECT m.id, m.conversation_seq AS seq FROM posts m"
            " WHERE m.reply_to = :target AND m.sender = 'guest' AND m.alias_id = :alias"
            " UNION SELECT m.id, r.source_seq FROM post_references r JOIN posts m ON m.id = r.source_post_id"
            " WHERE r.target_post_id = :target AND m.sender = 'guest' AND m.alias_id = :alias ORDER BY 2",
            {"target": target, "alias": alias_id},
        ).fetchall()
        if rows:
            linked[target] = list(dict.fromkeys(row["id"] for row in rows))
    looked = [{"observation": row["id"], "message_id": row["post_id"], "opening": row["opening"]} for row in kept]
    # Each post the record proves for the seat that this host holds under the seat's own alias, by its ID.
    held = "SELECT 1 FROM posts WHERE id = ? AND sender = 'guest' AND alias_id = ?"
    proven = [post["message_id"] for post in seat["posts"]]
    stored = [post for post in proven if conn.execute(held, (post, alias_id)).fetchone() is not None]
    # What the answer is bound to: the seat's assignment and revision, and the seat as the record read just now.
    # `identity` is of the alias and code this host was just found to hold under that name, as the record saved them.
    bound = {"identity": evidence.seat_identity(seat)}
    bound |= {"assignment": seat["assignment_id"], "revision": seat["assignment_version"]}
    bound |= {"state": evidence.seat_state(seat)}
    return {"seat": seat["seat"], **bound, "inspections": looked, "linked": linked, "stored": stored}


def _submitted(submission: Any, seal: Any = None) -> tuple[dict, dict[str, Any]]:
    """The caller's evidence by workspace, run and seat, as a judge meets them, and what the page says of it.

    Anything but the stated shape is the refusal `GIVEN`, and so are two entries for one turn. Only the keys are
    checked here. Each entry is kept as `_spelled` writes it: who it is about, and the rest. A judge spells what
    it finds the same way, so a value of another kind, a truth value or a fraction for a whole number included,
    is never what it finds and only counts against its turn. `seal` takes the version and every entry, so a
    cursor of this count is none of the plain report's and none of a walk that was given other evidence. The
    page says how many entries were given.
    """
    plain = isinstance(submission, dict) and submission.keys() <= {"evidence"}
    entries = submission.get("evidence", []) if plain else None
    spelled = receipts.written(entries)
    listed = entries if isinstance(entries, list) and spelled is not None else ()
    told: dict[str | None, str | None] = {}
    if all(isinstance(entry, dict) and entry.keys() == EVIDENCE for entry in listed):
        told = {_spelled(entry, WHO): _spelled(entry, (*BOUND, *POSITIVE)) for entry in listed}
    if not isinstance(entries, list) or len(told) != len(entries):
        raise InvalidRequest(GIVEN)
    if seal is not None:
        seal.update(json.dumps([ELIGIBILITY, spelled]).encode())
    return told, {"eligibility": {"version": ELIGIBILITY, "evidence": len(entries)}}


def _spelled(entry: dict[str, Any], names: tuple[str, ...]) -> str | None:
    """The one spelling of these keys of an evidence entry, in which each value keeps its own kind."""
    return receipts.written({name: entry[name] for name in names})


def _cursor(inputs: str, through_seq: int, observations_through: int, place: str | int) -> str:
    """The cursor after `place` at one snapshot. Its seal covers the inputs, both ends of the snapshot and the place."""
    at = f"{through_seq}.{observations_through}.{place}"
    return f"{at}.{hashlib.sha256(f'{inputs}.{at}'.encode()).hexdigest()}"


def _resume(
    conn: Connection, cursor: Any, inputs: str, conversation_id: str, message_id: str | None, head: int, kept: int
) -> tuple[int, int, str | int]:
    """The snapshot and place a cursor carries, or the refusal that tells the caller to start again.

    Only the exact text this report would make now for those numbers and that place is taken. So a number that
    is too long to read, one spelled another way, a place of the other kind of report and a seal over anything
    else are all refused before a number reaches the database. A snapshot ahead of this database and a place
    that is no round it holds at that snapshot are refused too.
    """
    found = CURSOR.fullmatch(cursor) if isinstance(cursor, str) else None
    if found is None:
        raise InvalidRequest(RESTART)
    through_seq, observations_through = int(found[1]), int(found[2])
    place: str | int = found[3] if found[3].startswith("msg_") else int(found[3])
    by_step = message_id is not None
    if isinstance(place, int) != by_step or cursor != _cursor(inputs, through_seq, observations_through, place):
        raise InvalidRequest(RESTART)
    if through_seq > head or observations_through > kept:
        raise InvalidRequest(RESTART)
    shown = conn.execute(
        "SELECT 1 FROM post_resolutions r JOIN posts b ON b.id = r.by_post_id WHERE r.post_id = ? AND r.step = ?"
        " AND r.action != 'resolve' AND b.conversation_id = ? AND b.conversation_seq <= ?",
        (message_id or place, place if by_step else 1, conversation_id, through_seq),
    ).fetchone()
    if shown is None:
        raise InvalidRequest(RESTART)
    return through_seq, observations_through, place


def _inspect(path: Path, readings: Readings | None = None) -> dict[str, Any] | None:
    try:
        return receipts.inspect(path) if readings is None else readings.inspect(path)
    except receipts.Unavailable:
        return None


def _saved(path: str) -> tuple[dict[str, Any] | None, bytes]:
    """One record as it reads now, or None when it cannot be read, and the digest of that reading."""
    saved = _inspect(Path(path))
    return saved, hashlib.sha256(json.dumps(saved, sort_keys=True).encode()).digest()


def _before(paths: Sequence[str], seal: Any, read: list[bytes]) -> Iterator[dict[str, Any] | None]:
    """Seal the cursor over each independent inspection in order, retaining only the digests."""
    for path in paths:
        saved, digest = _saved(path)
        seal.update(digest)
        read.append(digest)
        yield saved


def _after(paths: Sequence[str], read: list[bytes]) -> Iterator[dict[str, Any] | None]:
    """Read every record afresh after the snapshot, even if that page had no observations.

    A record becoming readable or unreadable, or gaining its first receipt, invalidates the whole page.
    """
    for path, digest in zip(paths, read, strict=True):
        saved, now = _saved(path)
        if now != digest:
            raise InvalidRequest(CHANGED)
        yield saved


def _coverage(records: Iterable[dict[str, Any] | None], workspace: str | None) -> list[dict[str, Any]]:
    """A run counts by position alone. Unreadable, damaged and foreign records are gaps, never proof."""
    runs: list[dict[str, Any]] = []
    for number, saved in enumerate(records, 1):
        if saved is None:
            runs.append({"shown": {"record": number, "state": "unreadable", "gap": "unreadable_record"}})
            continue
        run = saved["run"]
        ours = workspace is not None and run["workspace"] == workspace
        gap = "damaged_record" if run["state"] == "damaged" else None if ours else "another_workspace"
        inspecting = sum(bool(seat.get("inspections")) for seat in saved["seats"])
        shown = {"record": number, "run": run["id"], "state": run["state"], "seats": len(saved["seats"])}
        runs.append({"shown": shown | {"inspecting_seats": inspecting, "gap": gap}, "run": run, "gap": gap})
    # Two records of one run cannot both be the launcher's own, so neither proves anything.
    named = Counter((one["run"]["workspace"], one["run"]["id"]) for one in runs if "run" in one)
    for one in runs:
        if one.get("gap", "") is None and named[one["run"]["workspace"], one["run"]["id"]] > 1:
            one["gap"] = one["shown"]["gap"] = "duplicate_run"
    return runs


def _holders(
    runs: list[dict[str, Any]], records: Iterable[dict[str, Any] | None], wanted: set[str] | None = None
) -> dict[str, list[tuple]]:
    """Index the claims for one page's observations or, for a batch, every observation.

    At most two seats are needed for one observation: two already tie it to neither. A claim that
    disagrees with its own seat's other receipts takes the second place, so it is never dropped.

    The host keeps one observation for one alias in one round. So two receipts of one seat that share an
    observation or a round and are not the same receipt disagree, and each is marked so.
    """
    held: dict[str, list[tuple]] = {}
    for run, saved in zip(runs, records, strict=True):
        for seat in saved["seats"] if saved else ():
            looked = seat.get("inspections", ())
            ids = Counter(receipt["observation"] for receipt in looked)
            rounds = Counter((receipt["message_id"], receipt["opening"]) for receipt in looked)
            for receipt in looked:
                if wanted is not None and receipt["observation"] not in wanted:
                    continue
                clash = ids[receipt["observation"]] > 1 or rounds[receipt["message_id"], receipt["opening"]] > 1
                claims = held.setdefault(receipt["observation"], [])
                if len(claims) < 2:
                    claims.append((run, seat, receipt, clash))
                elif clash and not any(one[3] for one in claims):
                    claims[1] = (run, seat, receipt, clash)
    return held


class _Judge:
    """Places one inspector of one round in its group, from the board and the records given."""

    def __init__(
        self,
        conn: Connection,
        conversation_id: str,
        workspace: str | None,
        head: int,
        runs: list,
        held: dict,
        told: dict | None = None,
        kept: int = 0,
    ) -> None:
        self.conn, self.conversation_id, self.workspace, self.head = conn, conversation_id, workspace, head
        self.runs, self.held, self.told, self.kept = runs, held, told, kept  # `kept` is the last inspection read
        self.looked: dict[tuple, int] | None = None  # each inspector's inspections on the host, once `inspected` asks

    def seat(self, found: dict[str, Any], one: dict[str, Any]) -> tuple[dict | None, dict | None, str | None]:
        """The one run and seat whose record is tied to this observation, or why none is.

        The tie is the receipt and, beside it, the digest of the alias ID the launcher gave that seat's bridge,
        which must be the host's inspector. The name and code the launcher saved must be that alias's too.
        """
        holders = self.held.get(one["id"], [])
        if not holders:
            return None, None, "no_run_record" if not self.runs else "no_inspection_receipt"
        if any(clash for _, _, _, clash in holders):
            return None, None, "conflicting_record"
        if len(holders) > 1:
            return None, None, "ambiguous_record"
        record, seat, receipt, _ = holders[0]
        if record["gap"] is not None:
            return None, None, record["gap"]
        if seat["send_log"] == "damaged":  # the receipt is a line of a log that cannot be trusted
            return None, None, "damaged_record"
        named = self.conn.execute("SELECT name FROM aliases WHERE id = ?", (one["inspector"],)).fetchone()
        same = (receipt["message_id"], receipt["opening"]) == (found["message_id"], found["round"])
        ours = one["kind"] == "alias" and receipt["inspector"] == receipts.inspector_digest(one["inspector"])
        if not (same and ours) or seat["code"] != aliases.alias_code(one["inspector"]):
            return None, None, "conflicting_record"
        if named is None or named["name"] != seat["alias"]:
            return None, None, "conflicting_record"
        return record["run"], seat, None

    def quiet(self, seat: dict[str, Any], one: dict[str, Any]) -> str | None:
        """Why this seat's turn is no proof that it completed and stored nothing more, or None when it is."""
        if seat["state"] != "returned" or seat["outcome"] is None:
            return "turn_not_finished"
        if seat["outcome"] != "completed":
            return seat["outcome"] if seat["outcome"] in ("timed_out", "interrupted") else "turn_failed"
        if seat["send_log"] != "complete":
            return "send_evidence_incomplete"
        statuses = {send["status"] for send in seat["sends"]}
        if "unknown" in statuses:
            return "send_unknown"
        if "refused" in statuses or seat.get("blocked_writes"):
            return "write_refused"
        if seat.get("rejected"):  # whatever it sent afterwards, a result it tried to give was turned away
            return "result_rejected"
        for send in seat["sends"]:
            post = self.conn.execute(
                "SELECT conversation_id, conversation_seq, sender, alias_id FROM posts WHERE id = ?",
                (send["message_id"],),
            ).fetchone()
            if post is None:
                return "send_not_on_board"
            if (post["sender"], post["alias_id"]) != ("guest", one["inspector"]):
                return "conflicting_record"
            if post["conversation_id"] == self.conversation_id and post["conversation_seq"] > self.head:
                return "after_snapshot"
        return None

    def said(self, seat: dict[str, Any], found: dict[str, Any], one: dict[str, Any]) -> str:
        """What a quiet seat's turn said of this question: one of `QUIET`, or why its checked result proves nothing.

        A seat with no result form and no result among its sends is `silent`. So is a seat with a form that sent
        nothing, and one whose proven result is a finding or a lead, which names its own subject. Anything
        else must be the one post the seat's bridge formed: the only send, with the digest of its text and of
        the whole send as this alias saved before it went, under the record's own form and assignment. One
        that is not is `result_unproven`, never silence.

        `none` and `contested` name no subject. One is about this question only when the seat inspected this
        question alone, once, it is the assignment's one target, and the post is in this round after the
        inspection. Otherwise it is `result_ambiguous`.
        """
        results_sent = [send for send in seat["sends"] if "payload" in send]
        if "result_type" not in seat and not results_sent:
            return "silent"
        if "result_type" not in seat or len(results_sent) != len(seat["sends"]) or len(results_sent) > 1:
            return "result_unproven"
        if not results_sent:
            return "silent"
        [send] = results_sent
        post = self.conn.execute(
            "SELECT conversation_id, conversation_seq, reply_to, text FROM posts WHERE id = ?", (send["message_id"],)
        ).fetchone()
        if post is None or receipts.prompt_digest(post["text"]) != send["payload"]:
            return "result_unproven"
        sent = {name: post[name] for name in ("conversation_id", "text", "reply_to")}
        if receipts.send_digest(one["inspector"], sent) != send["digest"]:
            return "result_unproven"
        try:
            value = json.loads(post["text"], object_pairs_hook=receipts.unique_keys)
        except (ValueError, RecursionError):
            return "result_unproven"
        names = ("assignment_id", "assignment_version", "result_type", "result_version")
        about = {"baton_result": results.FORMAT, **{name: seat.get(name) for name in names}}
        kind = value.get("kind") if isinstance(value, dict) else None
        if not isinstance(kind, str) or kind not in results.KINDS:
            return "result_unproven"
        if value.keys() != {*about, "kind", *results.KINDS[kind]} or any(value[name] != about[name] for name in about):
            return "result_unproven"
        if kind not in EXPLICIT:
            return "silent"
        within = one["through_seq"] < post["conversation_seq"] <= (found["closed_seq"] or self.head)
        alone = [receipt["message_id"] for receipt in seat["inspections"]] == [found["message_id"]]
        if not (within and alone and post["conversation_id"] == self.conversation_id):
            return "result_ambiguous"
        return EXPLICIT[kind] if seat.get("targets") == [found["message_id"]] else "result_ambiguous"

    def place(self, found: dict[str, Any], one: dict[str, Any]) -> dict[str, Any]:
        """One inspector's group, with its reason or kind, and its selection and model where a record proves them.

        `pass` is the one of `PASSES` a silent turn of a `choice` seat is counted under, and None for every
        other inspector. `eligible` says the inspector is one of `ELIGIBLE`. A link on the board is credited
        whatever a record holds or lacks.
        """
        run, seat, missing = self.seat(found, one)
        placed: dict[str, Any] = {
            "selection": seat.get(receipts.SELECTION, "unknown") if seat else "unknown",
            "model": seat.get("model", run["model"]) if run and seat else None,
            "verified": seat is not None,
            "pass": None,
            "eligible": False,
        }
        if self.told is not None:  # asked for beside the groups, and read apart from them
            placed["strict"] = self.strict(found, one, self.told)
        if seat is None:
            return placed | ({"group": GROUPS[0]} if one["linked"] else {"group": GROUPS[2], "reason": missing})
        lacking = self.quiet(seat, one)
        chance = None
        if lacking is None and placed["selection"] == "choice":
            chance = _chance(found, seat, one["id"])
        if one["linked"]:
            return placed | {"group": GROUPS[0], "eligible": chance == PASSES[0]}
        said = lacking or self.said(seat, found, one)
        if said not in QUIET:
            return placed | {"group": GROUPS[2], "reason": said}
        counted = {"pass": chance if said == "silent" else None, "eligible": chance == PASSES[0]}
        return placed | {"group": GROUPS[1], "kind": said} | counted

    def strict(self, found: dict[str, Any], one: dict[str, Any], told: dict) -> str:
        """Where `ELIGIBILITY` counts one inspector: one of `CLEAN`, or the reason it is left out.

        The reasons of the groups are kept, with `not_choice`, `attempts_unrecorded`, `multiple_inspections`,
        `link_unrecorded`, `other_write`, `settlement_unread`, `evidence_missing` and `evidence_unmatched`
        beside them and the last four of `PASSES` for a route or an order.

        The caller's entry is found by the workspace of the record that was tied, its run and its seat, so one
        for another workspace's run of the same ID and seat is never found. It must spell exactly what is found
        here, with every word positive. A turn with an entry is also held to the host's own count of this
        inspector's inspections at the report's snapshot, in any conversation (`inspected`). More than this one
        is `multiple_inspections`, whatever receipts the seat's log holds.
        """
        run, seat, missing = self.seat(found, one)
        if run is None or seat is None:
            return missing or "no_run_record"
        chance = _chance(found, seat, one["id"])
        given = told.get(_spelled({"workspace": run["workspace"], "run": run["id"], "seat": seat["seat"]}, WHO))
        looked = 1 if given is None else self.inspected(one)
        needed = (
            (seat.get(receipts.SELECTION) != "choice", "not_choice"),
            ("attempts" not in seat, "attempts_unrecorded"),
            (len(seat["inspections"]) != 1 or looked != 1, "multiple_inspections"),
            (chance in PASSES[3:], chance),
        )
        lacking = self.quiet(seat, one) or next((reason for failed, reason in needed if failed), None)
        kind, until = (lacking, None) if lacking else self.ended(found, one, seat, chance)
        if kind not in CLEAN or given is None:
            return kind if kind not in CLEAN else "evidence_missing"
        route = results.TOOL if "result_type" in seat else policy.SEND
        bound = {"observation": one["id"], "message_id": found["message_id"], "opening": found["round"]}
        bound |= {"route": route, "until": until, "writes": len(seat["sends"]), **POSITIVE}
        return kind if given == _spelled(bound, (*BOUND, *POSITIVE)) else "evidence_unmatched"

    def inspected(self, one: dict[str, Any]) -> int:
        """How many inspections the host kept for this inspector by the report's snapshot.

        Every inspector's count comes from one grouped read, made once for a page and only when a turn of that
        page has an entry. So a caller with no evidence asks the host nothing more.
        """
        if self.looked is None:
            rows = self.conn.execute(
                "SELECT kind, inspector, COUNT(*) FROM post_inspections WHERE workspace = ? AND seq <= ?"
                " GROUP BY kind, inspector",
                (self.workspace or "", self.kept),
            ).fetchall()
            self.looked = {(row[0], row[1]): row[2] for row in rows}
        return self.looked.get((one["kind"], one["inspector"]), 0)

    def ended(self, found: dict[str, Any], one: dict[str, Any], seat: dict[str, Any], chance: str) -> tuple[str, Any]:
        """One of `CLEAN` for a turn with whole evidence and where its window ends, or the reason it is none.

        A response ends at its first linked post, and every post the seat stored must be such a link. An
        explicit result ends at its one post. A silence wrote nothing at all, so a post elsewhere, one that
        came after the round and a result of another kind are each `other_write`. It ends at the launcher's
        reading, in a round proven open then. With no such reading it is `settlement_unread` in an open round
        and `pass_order_unknown` in a closed one.
        """
        if one["linked"]:
            links = self.answered(found, one, seat)
            if links and len(links) == len(seat["sends"]):
                return CLEAN[1], {"send": links[0]}
            return "other_write" if links else "link_unrecorded", None
        said = self.said(seat, found, one)
        if said in EXPLICIT.values():
            return CLEAN[2], {"send": seat["sends"][0]["send"]}
        if said != "silent" or seat["sends"] or seat["attempts"]:
            return said if said != "silent" else "other_write", None
        if chance != PASSES[0] or seat.get("settled") is None:
            return chance if chance != PASSES[0] else "settlement_unread", None
        return CLEAN[0], seat["settled"]

    def answered(self, found: dict[str, Any], one: dict[str, Any], seat: dict[str, Any]) -> list[str]:
        """The keys of the posts this seat's own log stored that link to the question in this round, in order."""
        asked, end = found["message_id"], found["closed_seq"] or self.head
        link = (
            "SELECT COUNT(*) FROM posts m WHERE m.id = ? AND m.conversation_id = ? AND m.conversation_seq > ?"
            " AND m.conversation_seq <= ? AND (m.reply_to = ? OR EXISTS (SELECT 1 FROM post_references r"
            " WHERE r.target_post_id = ? AND r.source_seq = m.conversation_seq AND r.source_post_id = m.id))"
        )
        within = (self.conversation_id, one["through_seq"], end, asked, asked)
        stored = [send for send in seat["sends"] if self.conn.execute(link, (send["message_id"], *within)).one()[0]]
        return [send["send"] for send in stored]


def _chance(found: dict[str, Any], seat: dict[str, Any], observation: str) -> str:
    """Which of `PASSES` a completed turn of a `choice` seat is counted under, were it silent.

    The route comes first, and only from `reply_path` on the seat's one receipt for this observation, which its
    bridge saved from what the seat really held. A receipt without it, as every earlier record has, proves no
    route. Only a turn with a proven route is then ordered against the round's close.
    """
    routes = [receipt.get("reply_path") for receipt in seat["inspections"] if receipt["observation"] == observation]
    if routes == ["unavailable"]:
        return PASSES[4]
    return _order(found, seat) if routes == ["allowed"] else PASSES[3]


def _order(found: dict[str, Any], seat: dict[str, Any]) -> str:
    """Which of the first three `PASSES` a completed turn with a proven route is counted under.

    A round open at the snapshot was open when the turn ended, because `report` reads every record before it
    takes the snapshot and a cursor is sealed over the records as they were read. For a closed one, only two
    readings of the same clock give an order: the host's, taken before the resolving reply was committed, and
    the launcher's, taken after the seat's client returned. So a turn read first did end while the round was
    open. A missing reading, another clock and a tie prove no order.
    """
    if found["closed_seq"] is None:
        return PASSES[0]
    closed, settled = found["closed_clock"], seat.get("settled")
    if closed is None or settled is None or closed[0] != settled["clock"] or closed[1] == settled["ticks"]:
        return PASSES[2]
    return PASSES[0] if settled["ticks"] < closed[1] else PASSES[1]


def _round(found: dict[str, Any], judge: _Judge, since: str | None) -> dict[str, Any]:
    """One round as the report shows it: counts and times, and nothing that names an inspector."""
    placed = [judge.place(found, one) for one in found["observations"]]
    times = [one["at"] for one in found["observations"]]
    quiet = [one for one in placed if one["group"] == GROUPS[1]]
    reasons: dict[str, int] = {}
    for one in placed:
        if one["group"] == GROUPS[2]:
            reasons[one["reason"]] = reasons.get(one["reason"], 0) + 1

    def counted(some: list[dict[str, Any]]) -> dict[str, int]:
        return {"inspectors": len(some), **{group: sum(one["group"] == group for one in some) for group in GROUPS}}

    def weighed(some: list[dict[str, Any]]) -> dict[str, int]:
        """The groups, then how many of these inspectors are possible passes, and out of how many."""
        passed = sum(one["pass"] == PASSES[0] for one in some)
        return counted(some) | {PASSES[0]: passed, ELIGIBLE: sum(one["eligible"] for one in some)}

    def split(name: str, values: tuple[str, ...] | list[str]) -> dict[str, dict[str, int]]:
        return {value: counted([one for one in placed if one[name] == value]) for value in values}

    def strictly(some: list[dict[str, Any]]) -> dict[str, Any]:
        """What `ELIGIBILITY` counts of these inspectors: the eligible, the clean silences among them, the rate."""
        clean = sum(one["strict"] == CLEAN[0] for one in some)
        eligible = sum(one["strict"] in CLEAN for one in some)
        return {"eligible": eligible, CLEAN[0]: clean, "rate": clean / eligible if eligible else None}

    strict: dict[str, Any] = {}
    if judge.told is not None:  # `eligible` and everyone under `excluded` add up to `inspectors`
        left = Counter(one["strict"] for one in placed if one["strict"] not in CLEAN)
        models = sorted({one["model"] for one in placed if one["verified"]})
        strict["eligibility"] = {
            **strictly(placed),
            **{name: sum(one["strict"] == name for one in placed) for name in CLEAN[1:]},
            "excluded": dict(sorted(left.items())),
            "by_model": {model: strictly([one for one in placed if one["model"] == model]) for model in models},
        }
    shown = ("message_id", "seq", "round", "step", "state", "opened_seq", "opened_at", "closed_seq")
    return {
        **{name: found[name] for name in shown},
        # Opened before this host kept inspections, so a count here covers only part of the round.
        "opened_before_window": since is None or found["opened_at"] < since,
        "inspectors": len(placed),
        "first_inspected_at": min(times, default=None),
        "latest_inspected_at": max(times, default=None),
        GROUPS[0]: sum(one["group"] == GROUPS[0] for one in placed),
        GROUPS[1]: {
            "total": len(quiet),
            **{kind: sum(one["kind"] == kind for one in quiet) for kind in QUIET},
        },
        GROUPS[2]: {"total": sum(reasons.values()), "reasons": dict(sorted(reasons.items()))},
        **{name: sum(one["pass"] == name for one in placed) for name in PASSES},
        ELIGIBLE: sum(one["eligible"] for one in placed),
        "run_coverage": {
            "verified": sum(one["verified"] for one in placed),
            "unverified": sum(not one["verified"] for one in placed),
        },
        "by_selection": split("selection", SELECTIONS),
        # Only models a record proves are named. A model called anything at all is never mistaken for no proof.
        # Each model also has its possible passes and what they are out of. With no proof both are zero.
        "by_model": {
            model: weighed([one for one in placed if one["model"] == model])
            for model in sorted({one["model"] for one in placed if one["verified"]})
        },
        "model_unverified": weighed([one for one in placed if not one["verified"]]),
        **strict,
    }
