"""Attribute the visible posts of one fixed stretch of a thread to the seats of a saved run. It only reads.

Other guests write to the thread a swarm posts in, so the change in its sequence number overstates what a run
produced. `collect` takes a saved run, its workspace, a conversation the caller may read, an earlier anchor
post and a fixed end position. It reads one bounded `read_history` page of the posts after the anchor and
credits each visible post to the seat whose saved alias and code wrote it.

A credited post says how far its evidence goes. `committed_id` means the seat's own log holds the host's
answer with that exact message ID. `identity` means only that the post carries the seat's alias and code.
An identity match never proves which request made the post, so it settles none of the sends the run left
`unknown`. `swarm reconcile` is the stronger check for those.

The anchor is checked by one exact `get_message` lookup at its seq, after the page is read. It proves that
one post is still where it was. It says nothing about the history before it, which is never read. The end
is a fixed seq, so posts appended after it are never asked for.

Every call goes through `call(tool, arguments)`, which reaches the host's ordinary MCP tools as the caller's
role. Nothing here opens host storage, keeps posts, returns post text, edits the record, releases a seat or
changes a hold. `total` folds the pages of one interval into a bounded account and contacts nothing.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from baton.config import ConfigError
from baton.errors import BatonError, InvalidRequest
from baton.messages.limits import MAX_PAGE_MESSAGES
from baton.remote import RemoteRefusal
from baton.swarm import receipts
from baton.swarm.recovery import CONVERSATION_ID

Call = Callable[[str, dict[str, Any]], Any]

PAGE = MAX_PAGE_MESSAGES  # the most posts one call reads and credits
MAX_SEQ = 2**63 - 1
COMMITTED = ("confirmed", "replayed")  # the saved statuses that carry the host's message ID
# The only words a report gives for a host call that failed. Any other code is `host_error`.
HOST_FAILURES = frozenset(
    {"host_unreachable", "unauthorized", "unsupported_by_host", "insufficient_scope", "rate_limited"}
)
# The host's refusals that mean the caller may not read this thread now.
PERMISSION = frozenset({"forbidden", "not_a_participant", "unknown_conversation", "conversations_disabled"})


class _Stop(Exception):
    """A check failed, so this page credits nothing. `reason` is one of the report's fixed words."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _seq(value: Any, low: int = 0) -> bool:
    return type(value) is int and low <= value <= MAX_SEQ


def _ask(call: Call, calls: list[str], tool: str, arguments: dict[str, Any], refused: dict[str, str]) -> Any:
    """One host call, counted. A refusal becomes this page's reason, and the host's own text is never kept.

    A client that fails on an answer it cannot read, or in any other way, ends the page too. Only the
    caller's own local refusals pass through, such as a token that cannot be read.
    """
    calls.append(tool)
    try:
        return call(tool, arguments)
    except RemoteRefusal as refusal:
        code = refusal.code
        if code in PERMISSION:
            raise _Stop("permission") from None
        raise _Stop(refused.get(code) or (code if code in HOST_FAILURES else "host_error")) from None
    except (BatonError, ConfigError):
        raise
    except (ValueError, TypeError, LookupError):  # the client could not read what the host sent
        raise _Stop("malformed_answer") from None
    except Exception:
        raise _Stop("host_error") from None


def _page(answer: Any, asked: dict[str, Any]) -> tuple[list[dict], int, list[dict]]:
    """The posts, the position reached and the gaps of one `read_history` answer, or a stop if it is not whole.

    Posts must be of this conversation, in rising order, after `after_seq` and no later than the fixed end,
    and no more of them than were asked for. So a host that ignores `through_seq` or `limit` is refused, not
    counted.
    """
    conversation_id, after_seq, through_seq = asked["conversation_id"], asked["after_seq"], asked["through_seq"]
    malformed = _Stop("malformed_answer")
    if not isinstance(answer, dict):
        raise malformed
    posts, reached, gaps = answer.get("messages"), answer.get("next_seq"), answer.get("retention_gaps")
    if not isinstance(posts, list) or not isinstance(gaps, list) or not _seq(reached) or len(posts) > asked["limit"]:
        raise malformed
    last = after_seq
    for post in posts:
        whole = isinstance(post, dict) and _seq(post.get("seq"), last + 1) and post["seq"] <= through_seq
        if not whole or post.get("conversation_id") != conversation_id:
            raise malformed
        if not isinstance(post.get("message_id"), str) or not receipts.MESSAGE_ID.fullmatch(post["message_id"]):
            raise malformed
        if any(not isinstance(post.get(name), str | None) for name in ("sender", "alias", "code")):
            raise malformed
        last = post["seq"]
    if len({post["message_id"] for post in posts}) != len(posts):
        raise malformed
    # A page with posts ends at its last one. An empty page says how far the thread goes, up to the fixed end.
    if (reached != last) if posts else not (after_seq <= reached <= through_seq):
        raise malformed
    return posts, reached, _gaps(gaps, posts, after_seq, through_seq)


def _gaps(gaps: list, posts: list[dict], after_seq: int, through_seq: int) -> list[dict[str, int]]:
    """The host's retention gaps, held to the stretch that was asked for. A range that is not whole is a stop."""
    malformed = _Stop("malformed_answer")
    kept = []
    for gap in gaps:
        if not isinstance(gap, dict) or not _seq(gap.get("from_seq"), 1) or not _seq(gap.get("to_seq"), 1):
            raise malformed
        if gap["from_seq"] > gap["to_seq"]:
            raise malformed  # a range that runs backwards names nothing, and is never read as no gap
        first, final = max(gap["from_seq"], after_seq + 1), min(gap["to_seq"], through_seq)
        if any(first <= post["seq"] <= final for post in posts):
            raise malformed  # a post cannot be both shown and no longer kept
        if first <= final:
            kept.append({"from_seq": first, "to_seq": final})
    return kept


UNTRUSTED_LOGS = ("damaged", "failed", "missing")  # a started seat's send log that cannot vouch for its sends


def _digest(run: dict[str, Any], seats: list[dict[str, Any]]) -> str:
    """One digest of everything the record says that credit rests on, each seat's exact committed IDs included.

    Two pages with the same digest read the same record. The IDs themselves are never printed.
    """
    body = [run, [{**seat, "committed_ids": sorted(seat["committed_ids"]), "posts": None} for seat in seats]]
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def record_digest(saved: dict[str, Any]) -> str:
    """The `run.record_digest` a page holds for a record that `receipts.inspect` reads as `saved`."""
    run = {name: saved["run"][name] for name in ("id", "state", "damaged_records", "workspace")}
    return _digest(run, _seats(saved))


def _seats(saved: dict[str, Any]) -> list[dict[str, Any]]:
    """Each seat of the record as a page lists it, with its sends counted and its committed IDs kept aside."""
    shown = ("seat", *receipts.WORK, "alias", "code", "state", "outcome", "reason", "send_log")
    listed = []
    for seat in saved["seats"]:
        sends = seat["sends"]
        counts = {status: sum(send["status"] == status for send in sends) for status in receipts.SEND_STATUSES}
        ids = {send["message_id"] for send in sends if send["status"] in COMMITTED and "message_id" in send}
        listed.append(
            {**{name: seat[name] for name in shown if name in seat}, "sends": counts, "committed_ids": ids, "posts": []}
        )
    return listed


def _credit(posts: list[dict], seats: list[dict[str, Any]]) -> dict[str, Any]:
    """Add each post to the seat that wrote it, and return what was left uncredited.

    A post belongs to a seat only when it is a guest post under that seat's saved alias and code. A post under
    a seat's alias with another code, and a post whose ID one seat's log holds while the board shows another
    author, are listed as `mismatched_seat` and credited to nobody. So is a post under an alias that two
    seats of the record share, and a post whose ID two seats' logs hold. Every other post is another writer's.
    """
    named: dict[str, list[dict]] = {}
    logged: dict[str, list[dict]] = {}
    for seat in seats:
        if seat["alias"] and seat["code"]:
            named.setdefault(seat["alias"], []).append(seat)
        for message_id in seat["committed_ids"]:
            logged.setdefault(message_id, []).append(seat)
    others, mismatched = 0, []
    for post in posts:
        place = {"seq": post["seq"], "message_id": post["message_id"]}
        authors = named.get(post.get("alias"), []) if post.get("sender") == "guest" else []
        holders = logged.get(post["message_id"], [])
        # One seat at most may hold the alias, and one at most the ID, and they must be the same seat.
        clear = len(authors) == 1 and post.get("code") == authors[0]["code"]
        if clear and (not holders or (len(holders) == 1 and holders[0] is authors[0])):
            authors[0]["posts"].append({**place, "evidence": "committed_id" if holders else "identity"})
        elif authors or holders:
            mismatched.append(place)
        else:
            others += 1
    return {"other_writers": others, "mismatched_seat": mismatched}


def _read(
    call: Call, calls: list[str], workspace: str, asked: dict[str, Any], anchor: dict[str, Any]
) -> tuple[list[dict], int, list[dict]]:
    """The host's side of one page: who is asking, the page itself, then the anchor. Any failed check stops it."""
    conversation_id, through_seq = asked["conversation_id"], asked["through_seq"]
    me = _ask(call, calls, "whoami", {}, {})
    if not isinstance(me, dict) or me.get("workspace") != workspace:
        raise _Stop("workspace_mismatch")
    if me.get("agent_kind") != "persistent":
        raise _Stop("not_persistent")
    # Every argument was checked here, so the host's one remaining refusal of them is an end past its head.
    answer = _ask(call, calls, "read_history", asked, {"invalid_request": "end_unavailable"})
    posts, reached, gaps = _page(answer, asked)
    # After the page, so the anchor is known to have been in place when the page was read.
    exact = {"conversation_id": conversation_id, "seq": anchor["seq"]}
    found = _ask(call, calls, "get_message", exact, {"unknown_message": "anchor_unavailable"})
    if not isinstance(found, dict) or found.get("conversation_id") != conversation_id:
        raise _Stop("malformed_answer")
    if type(found.get("seq")) is not int or found["seq"] != anchor["seq"]:  # `true` is not seq 1
        raise _Stop("malformed_answer")
    if found.get("message_id") != anchor["message_id"]:
        raise _Stop("anchor_changed")
    if not posts and reached < through_seq:
        raise _Stop("end_unavailable")  # the thread ends before the fixed end, so the end is not a real position
    return posts, reached, gaps


def collect(
    value: str | Path,
    call: Call,
    *,
    workspace: str,
    conversation_id: str,
    anchor_seq: int,
    anchor_id: str,
    through_seq: int,
    after_seq: int | None = None,
    limit: int = PAGE,
) -> dict[str, Any]:
    """Read one page of the interval after the anchor and credit its visible posts to the run's seats.

    The interval is the posts after `anchor_seq` up to and including `through_seq`. The first call starts at
    the anchor. Each later call passes the `page.next_after_seq` of the one before as `after_seq`, with the
    same anchor and end. A call makes at most three host calls: `whoami`, one `read_history` page of at most
    `limit` posts, and one `get_message` for the anchor.

    `coverage.status` is `complete` when this page reached the end, `incomplete` when more pages follow, and
    `failed` with a `reason` when a check failed. A failed page credits nothing and names where to ask again.
    `coverage.gaps` lists the stretches the host says are no longer kept. A seat with no posts is known to be
    quiet only when every page was read, the last is `complete` and no gap or mismatch is reported.

    The reasons are `workspace_mismatch`, `not_persistent`, `permission`, `anchor_unavailable`,
    `anchor_changed`, `end_unavailable`, `malformed_answer` and the host failures. A host gives the same
    refusal for a missing post and one the caller may not read, so both are `anchor_unavailable`.

    A record that cannot be read raises `receipts.Unavailable` before any host call. A damaged one is read
    as `swarm inspect` reads it, and `run.state` and each seat's `send_log` say how far it can be trusted.
    """
    if not isinstance(workspace, str) or not isinstance(conversation_id, str):
        raise InvalidRequest("name the workspace and the conversation")
    if not CONVERSATION_ID.fullmatch(conversation_id):
        raise InvalidRequest("the conversation is named by its conv_ ID")
    if not isinstance(anchor_id, str) or not receipts.MESSAGE_ID.fullmatch(anchor_id):
        raise InvalidRequest("the anchor is named by its seq and its msg_ ID")
    start = anchor_seq if after_seq is None else after_seq
    if not _seq(anchor_seq, 1) or not _seq(through_seq) or not _seq(start) or not anchor_seq <= start <= through_seq:
        raise InvalidRequest("the anchor comes first, then the page's start, then the fixed end")
    if type(limit) is not int or not 1 <= limit <= PAGE:
        raise InvalidRequest(f"a page reads 1 to {PAGE} posts")
    saved = receipts.inspect(value)
    run = {name: saved["run"][name] for name in ("id", "state", "damaged_records", "workspace")}
    seats = _seats(saved)
    run["record_digest"] = _digest(run, seats)
    calls: list[str] = []
    reached, gaps = start, []
    uncredited: dict[str, Any] = {"other_writers": 0, "mismatched_seat": []}
    reason = None
    try:
        if workspace != run["workspace"]:
            raise _Stop("workspace_mismatch")  # the record is another workspace's, so no host is asked
        asked = {"conversation_id": conversation_id, "after_seq": start, "through_seq": through_seq, "limit": limit}
        posts, reached, gaps = _read(call, calls, workspace, asked, {"seq": anchor_seq, "message_id": anchor_id})
        uncredited = _credit(posts, seats)
    except _Stop as stop:
        reason, reached, gaps = stop.reason, start, []
    done = reason is None and reached == through_seq
    for seat in seats:
        seat["committed_ids"] = len(seat["committed_ids"])
    return {
        "schema": receipts.SCHEMA,
        "run": run,
        "conversation_id": conversation_id,
        "interval": {"anchor_seq": anchor_seq, "anchor_id": anchor_id, "through_seq": through_seq},
        "page": {
            "after_seq": start,
            "limit": limit,
            "read_through_seq": reached,
            "next_after_seq": None if done else reached,
        },
        "coverage": {
            "status": "failed" if reason else "complete" if done else "incomplete",
            "reason": reason,
            "gaps": gaps,
            "before_anchor": "not_read",
        },
        "host": {"calls": len(calls)},
        "seats": seats,
        "uncredited": uncredited,
        "released": 0,
    }


def total(pages: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Fold the pages of one interval, in order, into one bounded account. It contacts nothing.

    Each message ID counts once. `coverage.status` is `verified` only when the pages are of one run and one
    interval, each starts where the one before ended, the last reached the end and none reports a failure, a
    gap, a mismatched seat or a damaged record. Every page must also have read the same record: a run or a
    seat that reads differently on a later page is `record_changed`, and a record damaged on any page is
    damaged for the whole account. Otherwise it is `unverified` and `reasons` says why, so a seat with no
    posts is never taken for a quiet one on partial evidence. `not_seen` counts a seat's committed IDs that
    no page showed: they are outside the interval, in another thread or not visible to the reader.

    The pages are read one at a time and never held together, so a generator of them works. Reading stops
    at the first page that fails, is out of order or is not a page `collect` returned (`malformed_page`).
    A first page of that kind, or no page at all, is refused as an invalid request.
    """
    account: _Account | None = None
    for page in pages:  # one at a time: nothing of a page is kept but its counts and its credited IDs
        try:
            held = _held(page)
        except (LookupError, TypeError, ValueError, AttributeError):
            if account is None:
                raise InvalidRequest("the first page is not one that `collect` returned") from None
            account.note("malformed_page")
            break
        account = account or _Account(held)
        if not account.add(held):
            break
    else:
        if account is not None and not account.ended:
            account.note("incomplete_pages")
    if account is None:
        raise InvalidRequest("give at least one page")
    return account.report()


class _Account:
    """The running account `total` keeps: counts, the credited IDs and why it is not verified, if it is not."""

    def __init__(self, first: dict[str, Any]) -> None:
        self.first = first
        self.reasons: list[str] = []
        self.seen: set[str] = set()
        self.gaps: list[dict[str, int]] = []
        self.credited: dict[int, dict[str, int]] = {}
        self.others = self.mismatched = 0
        self.expected = first["interval"]["anchor_seq"]  # where the next page must start
        self.ended = False  # whether the last page reached the fixed end

    def note(self, reason: str) -> None:
        if reason not in self.reasons:
            self.reasons.append(reason)

    def add(self, held: dict[str, Any]) -> bool:
        """Count one page. False means the reading ends here and no later page is asked for."""
        first = self.first
        ours = all(held[name] == first[name] for name in ("run_id", "conversation_id", "interval"))
        if not ours or held["after_seq"] != self.expected:
            self.note("pages_out_of_order")
            return False
        # Every page must have read the same record. One that was damaged on any page is damaged for all.
        if held["record"] != first["record"]:
            self.note("record_changed")
        if held["damaged"]:
            self.note("damaged_record")
        # A started seat whose send log is damaged, failed or gone has no trusted list of what it sent.
        if any(seat.get("send_log") in UNTRUSTED_LOGS for seat in held["record"][1]):
            self.note("send_log_unverified")
        if held["status"] == "failed":
            self.note(held["reason"])
            return False
        self.expected, self.ended = held["read_through_seq"], held["status"] == "complete"
        self.gaps += [gap for gap in held["gaps"] if gap not in self.gaps]
        self.others += held["other_writers"]
        self.mismatched += held["mismatched"]
        for seat, message_id, evidence in held["posts"]:
            counts = self.credited.setdefault(seat, {"committed_id": 0, "identity": 0})
            if message_id in self.seen:
                self.note("duplicate_id")  # the same post credited twice, on one page or two. It counts once
            else:
                self.seen.add(message_id)
                counts[evidence] += 1
        return True

    def report(self) -> dict[str, Any]:
        for reason, found in (("retention_gap", self.gaps), ("mismatched_seat", self.mismatched)):
            if found:
                self.note(reason)
        seats = []
        for seat in self.first["record"][1]:  # the record as the first page read it
            counts = self.credited.get(seat["seat"], {"committed_id": 0, "identity": 0})
            if counts["committed_id"] > seat["committed_ids"]:
                self.note("inconsistent_total")  # more posts proved by ID than the seat's log holds IDs
            seats.append(
                {
                    **seat,
                    "posts": sum(counts.values()),
                    "evidence": counts,
                    "not_seen": max(seat["committed_ids"] - counts["committed_id"], 0),
                }
            )
        return {
            "schema": receipts.SCHEMA,
            "run": self.first["record"][0],
            "conversation_id": self.first["conversation_id"],
            "interval": self.first["interval"],
            "coverage": {
                "status": "unverified" if self.reasons else "verified",
                "reasons": self.reasons,
                "gaps": self.gaps,
                "read_through_seq": self.expected,
                "before_anchor": "not_read",
            },
            "seats": seats,
            "uncredited": {"other_writers": self.others, "mismatched_seat": self.mismatched},
            "released": 0,
        }


def _held(page: Any) -> dict[str, Any]:
    """What `total` takes from one page. Anything that is not the shape `collect` returns raises here.

    A lookup, type or value error from this function is how a page that is not whole is told apart.
    """
    run, interval, coverage = page["run"], page["interval"], page["coverage"]
    status, reason = coverage["status"], coverage["reason"]
    after, reached = _bounds(interval, page["page"], status)
    others, damaged = page["uncredited"]["other_writers"], run["damaged_records"]
    named = (run["id"], page["conversation_id"], interval["anchor_id"], run["record_digest"])
    if not all(isinstance(name, str) for name in named) or not _seq(others) or not _seq(damaged):
        raise ValueError
    if (status == "failed") != isinstance(reason, str) or (status != "failed" and reason is not None):
        raise ValueError
    seats, posts, seqs = _listed(page["seats"], after, reached)
    mismatched = [_placed(post, after, reached) for post in page["uncredited"]["mismatched_seat"]]
    seqs += mismatched
    # No seq twice, and no more posts than the page asked for or than its stretch has room for.
    if len(set(seqs)) != len(seqs) or len(seqs) + others > min(page["page"]["limit"], reached - after):
        raise ValueError
    gaps = []
    for gap in coverage["gaps"]:
        first, final = gap["from_seq"], gap["to_seq"]
        if not _seq(first) or not _seq(final) or not after < first <= final <= interval["through_seq"]:
            raise ValueError
        if status == "failed" or any(first <= seq <= final for seq in seqs):
            raise ValueError
        gaps.append({"from_seq": first, "to_seq": final})
    return {
        "run_id": run["id"],
        "conversation_id": page["conversation_id"],
        "interval": dict(interval),
        "record": (dict(run), seats),
        "damaged": damaged != 0 or run["state"] == "damaged",
        "after_seq": after,
        "read_through_seq": reached,
        "status": status,
        "reason": reason,
        "gaps": gaps,
        "other_writers": others,
        "mismatched": len(mismatched),
        "posts": posts,
    }


def _bounds(interval: dict[str, Any], place: dict[str, Any], status: Any) -> tuple[int, int]:
    """Where a page started and how far it read, once its cursor is known to agree with its status.

    A complete page reached the fixed end and names no next page. An incomplete one moved forward, stopped
    short of the end and names where it stopped. A failed one read nothing and names where it started.
    """
    anchor, through = interval["anchor_seq"], interval["through_seq"]
    after, reached, following, limit = (
        place[name] for name in ("after_seq", "read_through_seq", "next_after_seq", "limit")
    )
    whole = _seq(anchor, 1) and _seq(through) and _seq(after) and _seq(reached) and _seq(limit, 1)
    if not whole or limit > PAGE or not anchor <= after <= reached <= through:
        raise ValueError
    if following is not None and (type(following) is not int or following != reached):
        raise ValueError
    agrees = {
        "complete": reached == through and following is None,
        "incomplete": after < reached < through and following is not None,
        "failed": reached == after and following is not None,
    }
    if not agrees[status]:
        raise ValueError
    return after, reached


def _listed(listed: Any, after: int, reached: int) -> tuple[list[dict], list[tuple[int, str, str]], list[int]]:
    """A page's seats without their posts, its credited posts by seat, and the seqs of those posts."""
    seats, posts, seqs = [], [], []
    for seat in listed:
        if type(seat["seat"]) is not int or not _seq(seat["committed_ids"]):
            raise ValueError
        seats.append({name: value for name, value in seat.items() if name != "posts"})
        for post in seat["posts"]:
            if post["evidence"] not in ("committed_id", "identity"):
                raise ValueError
            seqs.append(_placed(post, after, reached))
            posts.append((seat["seat"], post["message_id"], post["evidence"]))
    if len({seat["seat"] for seat in seats}) != len(seats):
        raise ValueError
    return seats, posts, seqs


def _placed(post: Any, after: int, reached: int) -> int:
    """The seq of one listed post, which must lie in the stretch its page read and carry an ID."""
    if not _seq(post["seq"]) or not after < post["seq"] <= reached or not isinstance(post["message_id"], str):
        raise ValueError
    return post["seq"]
