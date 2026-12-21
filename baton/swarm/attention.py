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
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

from baton import aliases
from baton.database import Connection
from baton.errors import InvalidRequest
from baton.messages import inspections
from baton.swarm import receipts, results
from baton.swarm.recovery import CONVERSATION_ID

SCHEMA = 1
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
) -> dict[str, Any]:
    """One page of the report for a conversation, or for every round of one question in it.

    `records` are saved swarm runs by their absolute directories, each named once, as many as there are. A record
    that cannot be read is listed as a gap and proves nothing. `cursor` is the `next_cursor` of the page before.

    Every call is given the whole set. Counts from calls given parts of it do not add up: each would count the
    same inspectors again, and none would see a receipt that seats of two parts both hold.
    """
    if not isinstance(conversation_id, str) or not CONVERSATION_ID.fullmatch(conversation_id):
        raise InvalidRequest("the conversation is named by its conv_ ID")
    if message_id is not None and not receipts.FIELDS["message_id"](message_id):
        raise InvalidRequest("--message-id names one tracked post by its msg_ ID")
    if type(limit) is not int or not 1 <= limit <= inspections.MAX_ROUNDS:
        raise InvalidRequest(f"a page holds 1 to {inspections.MAX_ROUNDS} rounds")
    if len(set(records)) != len(records):
        raise InvalidRequest("give each record once")
    workspace = config.workspace.name if config.workspace else None
    # Every record is read before the snapshot and again after it, one at a time. Only a digest and a short
    # account of each stay, and the two readings must agree.
    seal = hashlib.sha256(json.dumps([conversation_id, message_id, workspace]).encode())
    runs, read = _records(records, workspace, seal)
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
    held = _held(records, runs, read, {one["id"] for each in found for one in each["observations"]})
    with conn.snapshot():
        since = inspections.since(conn)
        judge = _Judge(conn, conversation_id, workspace, through_seq, runs, held)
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
    }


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


def _saved(path: Any) -> tuple[dict[str, Any] | None, bytes]:
    """One record as it reads now, or None when it cannot be read, and the digest of that reading."""
    try:
        saved = receipts.inspect(Path(path))
    except receipts.Unavailable:
        saved = None
    return saved, hashlib.sha256(json.dumps(saved, sort_keys=True).encode()).digest()


def _records(paths: Any, workspace: str | None, seal: Any) -> tuple[list[dict[str, Any]], list[bytes]]:
    """A short account of each record, and the digest of each as read, readable or not.

    The records are read one at a time and none is kept. `seal` takes the digest of each as read, in the order
    given, so a cursor made from it covers every record however many there are. What stays of a record is its
    run's own line, its counts, its gap and its digest.

    A record is told apart by its place in the list given, and its path is never printed. One that cannot be
    read, is damaged or is another workspace's is a gap. It is still listed, and no seat of it proves anything.
    """
    runs: list[dict[str, Any]] = []
    read: list[bytes] = []
    for number, path in enumerate(paths, 1):
        saved, digest = _saved(path)
        seal.update(digest)
        read.append(digest)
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
    return runs, read


def _held(paths: Any, runs: list[dict[str, Any]], read: list[bytes], wanted: set[str]) -> dict[str, list[tuple]]:
    """The seats that hold a receipt for each observation of one page, from a second read of every record.

    Every record is read again after the snapshot, one at a time, whatever it held and whatever the page
    holds. Each must read exactly as it did before the snapshot, or the report is refused whole. So a record
    that gained its first receipt, one that became readable and one that stopped being so are all refused,
    and the account of each record is of the one reading the page is judged by. A record that could not be
    read either time keeps its gap. Of a record only the seats whose receipts name an observation of this page
    are kept, and at most two for one observation: two already tie it to neither. A claim that disagrees with
    its own seat's other receipts takes the second place, so it is never dropped.

    The host keeps one observation for one alias in one round. So two receipts of one seat that share an
    observation or a round and are not the same receipt disagree, and each is marked so.
    """
    held: dict[str, list[tuple]] = {}
    for path, run, digest in zip(paths, runs, read, strict=True):
        saved, now = _saved(path)
        if now != digest:
            raise InvalidRequest(CHANGED)
        for seat in saved["seats"] if saved else ():
            looked = seat.get("inspections", ())
            ids = Counter(receipt["observation"] for receipt in looked)
            rounds = Counter((receipt["message_id"], receipt["opening"]) for receipt in looked)
            for receipt in looked:
                if receipt["observation"] not in wanted:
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
        self, conn: Connection, conversation_id: str, workspace: str | None, head: int, runs: list, held: dict
    ) -> None:
        self.conn, self.conversation_id, self.workspace, self.head = conn, conversation_id, workspace, head
        self.runs, self.held = runs, held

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
            "model": run["model"] if run else None,
            "verified": seat is not None,
            "pass": None,
            "eligible": False,
        }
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
    }
