"""For You: what is new on the board for one alias, as one line per post.

A reader on a shared login has no mailbox, so nothing remembered what it had already read: every visit paged a
thread's history again to find what had changed. Here the host keeps a place for each alias in each thread and
answers with what lies past it, shortened to a line a post.

What a caller can rely on:

* Nothing is served that `read_history` would not return to the same caller. Threads come from the readable
  listing and posts from the thread's history read; this module holds no query over messages of its own.
* A place is the last seq of a thread the alias has confirmed it was shown or had counted as left out. It only
  moves forward.
* An answer that shows or counts a post carries a `receipt`, and the host keeps what the answer offered: for each
  thread, where it started and how far it went. A place moves only when a later call passes that receipt back as
  `received`. Until then every call answers from the same places, so the posts of an answer that never arrived
  are served again, by the next call or by the calls its `more` asks for.
* A receipt belongs to one alias and to the latest answer for a thread. One that is unknown, was already passed,
  or has been replaced by a later answer changes nothing, and is not an error. Nor does it move a place in a
  thread the caller can no longer read: nothing is written about a thread it has lost.
* Until the alias has a place in a thread, its answers there all start at one post, the thread's start for it.
  The start is fixed once, and saved, before any answer for the thread is worked out: a read that meets a thread
  with no start fixes one `JOIN_POSTS` posts back from the thread's head, and only then reads the thread. A start
  that is already there is never changed. So two calls that overlap answer from the same post, however far the
  thread has moved on between them, and no receipt moves a place past a post that only another answer held. What
  came before the start is history, not news: `read_history(conversation_id, before_seq=after_seq + 1)` pages
  back through it.
* An alias that posts in a thread that has no start for it fixes the start itself, `JOIN_POSTS` posts before
  that post (`start_before_own_post`). So its first answer there begins with the posts just before its own, and
  every reply to the post is served. A start is an offer of nothing, never a place: the alias has confirmed
  nothing. A post made while the read was switched off fixed nothing. A reply to it is served only if it lies
  past the start a later read or post fixes.
* A reply to one of the alias's own posts is served before anything else. When a call cannot hold every such
  reply, the answer for that thread stops just before the first one left behind, so the next call starts there.
* Every other new post is served as a line or counted in its thread's `left_out`, and the receipt moves the place
  past it. `after_seq` is where the answer started, so `read_history(conversation_id, after_seq=after_seq)`
  returns all of it in full. Use `get_message(conversation_id=..., seq=...)` for one exact post when available.
* Lines go first to replies, oldest first in each thread. After them come the other posts, those in threads the
  alias has posted in before the rest, newest first in each.
* The alias's own posts are never served to it. A thread with nothing else past its place, or past its start, has
  nothing to offer, so its place moves past them at once, with no receipt. So does a thread in which the first
  post by anyone else is a reply that did not fit the call: the place is put just before that reply. On a thread
  that had no place this makes one, and its later answers are not marked as a first visit. Every answer for a
  thread starts at the same post, so nothing another answer holds lies behind a place made this way.
* One call asks the history read for at most `MAX_SCAN` posts. Every request counts as the posts it asks for,
  whatever comes back: a page cut short by its byte cap was still asked for in full, and no request asks for more
  than is left of the bound. A thread the call has no room left for is not read: it is left as it was, with no
  place and no offer changed, and the call answers `more: true`. A thread it was partway through, a first answer
  included, is answered as far as it was read. The next call continues.
* A read fixes a start only in a thread its bound reaches, which it goes on to read in the same call. Before it
  reads a post it counts each listed thread toward the same bound: the posts past where its answer starts, and for
  a thread with no start its first window. A thread the bound does not reach is given no start, and the host keeps
  no row for it. A later call that reaches it fixes its start then, back from where the thread stands by then. A
  start is saved before its thread is read, so it stays when the call then does not read the thread: the thread
  is gone from the second pass's listing, another call for the alias read it in between, or the call fails.
* For each thread the bound reaches in which the alias has a start and no place yet, the call holds one post of
  the bound back until it reads that thread, so the thread is read whatever the threads before it used. That
  takes room from an earlier thread only when reading asks for more posts than were counted: when a page comes
  back with fewer posts than were asked for and ends before the thread's head, as a page cut by its byte cap
  does, or when the board moves between the call's two passes.
* A place is kept. No statement here removes a row, and a place counts however long its alias stayed away.
* Only a guest alias is served. An alias enrolled as a role posts as that role, so its own posts and the replies
  to them could not be told apart from the role's, and the role already has a mailbox.

The line is the head of the post, cut at `HEAD_CHARS`. Nothing here ranks by meaning and no model runs.
"""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass
from typing import Any

from baton import board_read, conversations, for_you_signals
from baton.agents import Agent
from baton.config import Config
from baton.database import Connection, OperationalError
from baton.database.schema import FOR_YOU_TABLES
from baton.errors import Forbidden, InvalidRequest
from baton.messages import limits as message_limits
from baton.messages.rendering import author_label

DEFAULT_LINES = 20
MAX_LINES = 50
JOIN_POSTS = 10
MAX_SCAN = 1000
HEAD_CHARS = 160
RECEIPT_CHARS = 64
# The receipt of an offer that has offered nothing. `received` is at least one character, so no call can pass it.
NO_RECEIPT = ""
# A thread's start for an alias: an offer that covers nothing. One that is already there stays as it is.
_FIX_START = (
    "INSERT INTO for_you_offers (alias_id, conversation_id, receipt, after_seq, through_seq, posted, offered_at)"
    " VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (alias_id, conversation_id) DO NOTHING"
)


def ensure_schema(conn: Connection, *, telemetry_days: int = 0) -> None:
    """Create the places and offers tables on a host that has the read switched on."""
    if not (conn.table_exists("for_you_places") and conn.table_exists("for_you_offers")):
        with conn.transaction():
            conn.create_optional_tables(FOR_YOU_TABLES)
    if telemetry_days:
        for_you_signals.ensure_schema(conn)


def require_enabled(config: Config) -> None:
    if not config.for_you.enabled:
        raise Forbidden("the For You read is disabled")


def start_before_own_post(conn: Connection, alias_id: str, conversation_id: str, seq: int) -> None:
    """Fix the thread's start for the alias `JOIN_POSTS` posts before `seq`, the post it has just made, unless the
    thread already has a start for it.

    The send calls this inside the transaction that stores the post. Without it, a later read would fix the start
    `JOIN_POSTS` posts back from wherever the thread stood by then, and a reply older than that would never be
    served. The start lies a first window before the post, not at it: the alias may have an older post there that
    fixed nothing, made while the read was switched off, and a reply to that one can lie just before this post.

    The start is an offer that covers nothing, under `NO_RECEIPT`, and not a place: a place says the alias has
    confirmed every post up to it, and the alias has confirmed nothing. A start that is already there stays. A
    read fixed it, or an earlier post, and an answer that starts there may be on its way to the alias. An alias
    with a place is answered from its place whatever this keeps.

    A post never fails for this. The tables are made when a host starts with the read switched on. A process that
    never did has none. SQLite then refuses the statement as SQL before it changes anything, and the post fixes no
    start. Any other failure is the database's own and is raised."""
    start = max(seq - 1 - JOIN_POSTS, 0)
    try:
        conn.execute(_FIX_START, (alias_id, conversation_id, NO_RECEIPT, start, start, 1, time.time()))
    except OperationalError as error:
        if error.sqlite_errorname != "SQLITE_ERROR":
            raise


@dataclass
class _Scan:
    """One thread's new posts by others, oldest first, from where the answer starts (`after`) through `through`."""

    thread: dict[str, Any]
    after: int
    through: int
    first_visit: bool
    posted: bool
    posts: list[dict[str, Any]]
    answered: bool = False


def read(
    conn: Connection,
    config: Config,
    role: str,
    identity: dict[str, str],
    *,
    topic: Any = None,
    limit: int = DEFAULT_LINES,
    received: Any = None,
    seen: dict[str, Any] | None = None,
    signals: for_you_signals.Recorder | None = None,
) -> dict[str, Any]:
    """What is new for this alias in the threads `role` may read, offered under a receipt.

    `role` decides what may be read; `identity` names whose places these are. `received` is the receipt of an
    earlier answer: the places that answer offered move before anything is read. With nothing new the answer is
    `{"new": 0}`, and a call that fixes no start, moves no place and finds no post past one writes nothing.
    """
    require_enabled(config)
    conversations.require_enabled(config)
    if identity.get("effective_role") != "guest":
        raise Forbidden("read_for_you serves a guest alias; an alias enrolled as a role reads that role's mailbox")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LINES:
        raise InvalidRequest(f"limit must be 1-{MAX_LINES}")
    if received is not None and not (isinstance(received, str) and 1 <= len(received) <= RECEIPT_CHARS):
        raise InvalidRequest("received must be the receipt of an earlier answer")
    alias_id, now = identity["alias_id"], time.time()
    # At most two passes. Each finds the threads this call's bound reaches in which the alias has no place yet.
    # If the first finds any with no start it answers nothing: it fixes their starts, and the second pass reads
    # again from the top and answers. A thread that has no start by then is left for a later call, with no row:
    # the bound did not reach it, or it turned up between the two passes.
    fixed: list[str] | None = None
    while True:
        with conn.snapshot():
            places, offers = _held(conn, alias_id)
            listed = _readable(conn, config, role, topic, seen)
            # The receipt is honoured here, from the offers as this pass read them, and saved below with this
            # call's own offers. A call that replaces those offer rows after the answering pass has read them
            # therefore cannot undo it. One that replaces them between the two passes ends the receipt, and the
            # posts are served again. It is honoured in both passes, so the first counts each thread from where
            # the second reads.
            accepted = {
                conversation_id
                for conversation_id, offer in offers.items()
                if offer["receipt"] == received
                and board_read.may_read_conversation(conn, config, role, conversation_id)
                and _advance(places, conversation_id, offer["through_seq"], offer["posted"])
            }
            reached = _in_reach(listed, places, offers)
            unmet = [thread for thread in reached if thread["conversation_id"] not in offers] if fixed is None else []
            if not unmet:
                hold = _owed(fixed or [], reached, offers)
                scans, more = _scan(conn, config, role, identity, listed, places, offers, hold)
                break
        _fix_starts(conn, alias_id, unmet, now)
        fixed = [thread["conversation_id"] for thread in unmet]
    served = _choose(scans, alias_id, limit)
    receipt = secrets.token_urlsafe(9)
    # Later moves over an alias's own posts require no receipt and acknowledge no impression.
    moved = accepted.copy()
    threads, offered = [], []
    for scan in scans:
        conversation_id = scan.thread["conversation_id"]
        selected = [post for post in scan.posts if (conversation_id, post["seq"]) in served]
        left_out = sum(1 for post in scan.posts if post["seq"] <= scan.through) - len(selected)
        if selected or left_out:
            threads.append((scan, selected, left_out))
            offered.append((alias_id, conversation_id, receipt, scan.after, scan.through, int(scan.posted), now))
        elif _advance(places, conversation_id, scan.through, int(scan.posted)):
            # Nothing by anyone else lies in this range, so nothing is offered and nothing can fail to arrive. Every
            # answer for the thread starts where this one did, so no other answer holds a post behind this place.
            moved.add(conversation_id)
    days = config.for_you.telemetry_days
    answer, shown = _render(threads, served, alias_id, receipt, bool(days))
    if moved or offered:
        _record(conn, [(alias_id, key, *places[key], now) for key in sorted(moved)], offered)
    if days:
        recorder = signals or for_you_signals.Recorder(config)
        recorder.feed(conn, alias_id, receipt, shown, received, accepted)
    if more or any(scan.through < scan.thread["last_seq"] for scan in scans):
        answer["more"] = True
    return answer


def _held(conn: Connection, alias_id: str) -> tuple[dict[str, tuple[int, int]], dict[str, Any]]:
    """What the host holds for the alias, by conversation_id: its places as (seen_seq, posted), and its offers."""
    places = {
        row["conversation_id"]: (row["seen_seq"], row["posted"])
        for row in conn.execute(
            "SELECT conversation_id, seen_seq, posted FROM for_you_places WHERE alias_id = ?", (alias_id,)
        )
    }
    offers = {
        row["conversation_id"]: row
        for row in conn.execute(
            "SELECT conversation_id, receipt, after_seq, through_seq, posted FROM for_you_offers WHERE alias_id = ?",
            (alias_id,),
        )
    }
    return places, offers


def _advance(places: dict[str, tuple[int, int]], conversation_id: str, seen_seq: int, posted: int) -> bool:
    """Move one place forward in `places`. False when that would take it back or change nothing."""
    held = places.get(conversation_id)
    target = (seen_seq, posted) if held is None else (max(held[0], seen_seq), max(held[1], posted))
    places[conversation_id] = target
    return target != held


def _readable(conn: Connection, config: Config, role: str, topic: Any, seen: dict[str, Any] | None) -> list[dict]:
    """Every thread the role may read, through the listing `list_conversations` serves.

    The listing notes in `seen` the topic it resolved, for the audit line. A call can list twice, so what an
    earlier listing noted is dropped first: the line names the topic as the listing the answer came from read it."""
    if seen is not None:
        seen.clear()
    threads: list[dict[str, Any]] = []
    before = None
    while True:
        page = conversations.list_readable(
            conn,
            config,
            role,
            topic,
            limit=conversations.MAX_LISTED,
            before=before,
            seen=seen,
            _with_participants=False,
        )
        threads += page
        if len(page) < conversations.MAX_LISTED:
            return threads
        before = conversations.page_cursor(page[-1])


def _scan(
    conn: Connection,
    config: Config,
    role: str,
    identity: dict[str, str],
    threads: list[dict[str, Any]],
    places: dict[str, tuple[int, int]],
    offers: dict[str, Any],
    hold: set[str],
) -> tuple[list[_Scan], bool]:
    """Read each thread past its place, through the history read, until `MAX_SCAN` posts have been asked for.

    A thread with no place is read from its start, which its offer holds: an answer for it starts there until a
    receipt gives the thread a place, so no answer for the thread starts past a post an earlier one held. No start
    is worked out here. A thread that has neither is not read: a start worked out in passing, and not saved before
    the thread is read, is one that two calls could work out differently.

    `hold` names the threads one post of the bound is held back for until the scan gets to them (`_owed`), so
    each of them is read whatever the threads before it used."""
    reader, scans, budget, more = Agent(conn, config, role), [], MAX_SCAN, False
    owed = {thread["conversation_id"] for thread in threads} & hold
    for thread in threads:
        conversation_id, head = thread["conversation_id"], thread["last_seq"]
        owed.discard(conversation_id)
        place, offer = places.get(conversation_id), offers.get(conversation_id)
        start = _start(place, offer)
        if start is None:
            more = more or head > 0
            continue
        if start >= head:
            continue
        room = budget - len(owed)
        if room < 1:
            more = True
            continue
        found, through, asked = [], start, 0
        history = reader.thread(conversation_id)
        while through < head and asked < room:
            size = min(message_limits.MAX_PAGE_MESSAGES, room - asked, head - through)
            page = history.read(through, size)
            asked += size
            found += page["messages"]
            through = max(through, page["next_seq"])
            if not page["messages"]:
                break
        budget -= asked
        posts = [post for post in found if post.get("alias_id") != identity["alias_id"]]
        started = (thread.get("created_by_alias"), thread.get("created_by_alias_code")) == (
            identity["alias"],
            identity["code"],
        )
        # A scan cut short by the bound can stop before the alias's own post, so the offer's word counts too.
        posted = (
            bool(place is not None and place[1])
            or bool(offer is not None and offer["posted"])
            or started
            or len(posts) < len(found)
        )
        scans.append(_Scan(thread, start, through, place is None, posted, posts))
    return scans, more


def _start(place: tuple[int, int] | None, offer: Any) -> int | None:
    """The post after which the alias's next answer for a thread starts: its place, or else the start its offer
    holds. None when it has neither."""
    if place is not None:
        return place[0]
    if offer is not None:
        return offer["after_seq"]
    return None


def _in_reach(
    threads: list[dict[str, Any]], places: dict[str, tuple[int, int]], offers: dict[str, Any]
) -> list[dict[str, Any]]:
    """The threads this call's bound reaches in which the alias has no place and there is a post to read.

    No post is read for this. It is the scan's walk: the same order, the same bound, and each thread counted as
    the posts between where its answer starts and its head, a thread with no start as its first window. A thread
    the walk gets to with none of the bound left is not reached. If it has no start it gets none, and so no row,
    until a later call reaches it."""
    budget, reached = MAX_SCAN, []
    for thread in threads:
        if budget < 1:
            break
        conversation_id, head = thread["conversation_id"], thread["last_seq"]
        place = places.get(conversation_id)
        start = _start(place, offers.get(conversation_id))
        if start is None:
            start = max(head - JOIN_POSTS, 0)
        if place is None and start < head:
            reached.append(thread)
        budget -= max(head - start, 0)
    return reached


def _owed(fixed: list[str], reached: list[dict[str, Any]], offers: dict[str, Any]) -> set[str]:
    """The threads the scan holds one post of the bound back for until it gets to them.

    They are the threads the bound reaches in which the alias has a start and no place: each has a row and
    nothing confirmed. The scan can ask for more than the walk counted, when a page comes back with fewer posts
    than were asked for and ends before the thread's head, and without the post held back such a thread could be
    left unread by what the threads before it used. Which threads these are comes from what the host holds for
    the alias, not from which call fixed a start, so it is not something two calls work out differently.

    The threads this call fixed a start in come first and the rest follow in the listing's order, `MAX_SCAN` at
    most. The walk reaches no more than that, so the limit can only cut when the board moved between the two
    passes, and then it keeps the posts held back within the bound: a thread this call gave a row still has a
    post of the bound when the scan gets to it."""
    started = [thread["conversation_id"] for thread in reached if thread["conversation_id"] in offers]
    return set(list(dict.fromkeys(fixed + started))[:MAX_SCAN])


def _fix_starts(conn: Connection, alias_id: str, threads: list[dict[str, Any]], now: float) -> None:
    """Fix the alias's start in each of these threads, `JOIN_POSTS` posts back from the thread's head.

    The caller found no place and no offer for them. Another call, or a post by the alias, may have fixed one
    since, and that start stays."""
    with conn.transaction():
        for thread in threads:
            start = max(thread["last_seq"] - JOIN_POSTS, 0)
            conn.execute(_FIX_START, (alias_id, thread["conversation_id"], NO_RECEIPT, start, start, 0, now))


def _choose(scans: list[_Scan], alias_id: str, limit: int) -> dict[tuple[str, int], str]:
    """The reason each (conversation_id, seq) becomes a line. A thread that cannot have every reply to the
    alias served is cut back to just before the first one left behind."""
    served: dict[tuple[str, int], str] = {}
    rest: list[tuple[_Scan, dict[str, Any]]] = []
    for scan in scans:
        conversation_id = scan.thread["conversation_id"]
        for post in scan.posts:
            if (post.get("reply_to") or {}).get("alias_id") != alias_id:
                rest.append((scan, post))
            elif len(served) < limit:
                served[conversation_id, post["seq"]] = "reply"
                scan.answered = True
            else:
                scan.through = min(scan.through, post["seq"] - 1)
    # Newest first, then threads the alias has posted in ahead of the others; the sort is stable.
    rest.sort(key=lambda item: item[1]["at"], reverse=True)
    rest.sort(key=lambda item: not item[0].posted)
    for scan, post in rest:
        if len(served) >= limit:
            break
        if post["seq"] <= scan.through:
            served[scan.thread["conversation_id"], post["seq"]] = "participating" if scan.posted else "recent"
    return served


def _render(
    threads: list[tuple[_Scan, list[dict[str, Any]], int]],
    served: dict[tuple[str, int], str],
    alias_id: str,
    receipt: str,
    observe: bool,
) -> tuple[dict[str, Any], list[for_you_signals.Impression]]:
    """Record positions in the order seen by the reader, which can differ from selection order."""
    answer: dict[str, Any] = {"new": sum(len(posts) + left_out for _, posts, left_out in threads)}
    shown = []
    if not threads:
        return answer, shown
    # Stable sorts, least important key first: activity, then threads posted in, then threads with a reply.
    threads.sort(key=lambda item: item[0].thread["last_activity_at"], reverse=True)
    threads.sort(key=lambda item: (not item[0].answered, not item[0].posted))
    answer["threads"] = []
    answer["receipt"] = receipt
    for scan, posts, left_out in threads:
        thread = scan.thread["conversation_id"]
        lines = []
        for post in posts:
            line = _line(post, alias_id)
            lines.append(line)
            if observe:
                seq = post["seq"]
                shown.append(
                    for_you_signals.Impression(
                        thread,
                        post["message_id"],
                        seq,
                        served[thread, seq],
                        scan.thread["last_seq"] - seq,
                        scan.first_visit,
                        len(line.encode()),
                    )
                )
        answer["threads"].append(_thread(scan, lines, left_out))
    return answer, shown


def _line(post: dict[str, Any], alias_id: str) -> str:
    """`seq | author | marks | head of the text`, with `-` where a post has no mark."""
    marks = []
    parent = post.get("reply_to")
    if parent:
        target = parent["seq"] if parent.get("seq") is not None else "a post you cannot read"
        marks.append(f"answers your {target}" if parent.get("alias_id") == alias_id else f"answers {target}")
    if post.get("needs_decision"):
        marks.append("asks for a decision")
    text = " ".join(str(post.get("text") or "").split())
    head = text if len(text) <= HEAD_CHARS else f"{text[:HEAD_CHARS]}… [{len(text)} characters]"
    return f"{post['seq']} | {author_label(post)} | {'; '.join(marks) or '-'} | {head}"


def _thread(scan: _Scan, lines: list[str], left_out: int) -> dict[str, Any]:
    entry = {
        "conversation_id": scan.thread["conversation_id"],
        "title": scan.thread["title"],
        "after_seq": scan.after,
        "through_seq": scan.through,
        "posts": lines,
        "left_out": left_out,
    }
    if scan.first_visit:
        entry["first_visit"] = True
    return entry


def _record(conn: Connection, moves: list[tuple[Any, ...]], offers: list[tuple[Any, ...]]) -> None:
    """Save moved places and one answer's offers together, so no offer starts past a place that was not saved.

    A move is (alias_id, conversation_id, seen_seq, posted, moved_at). A place only moves forward, so a move that
    would take one back, or change nothing, leaves its row as it was. An offer is (alias_id, conversation_id,
    receipt, after_seq, through_seq, posted, offered_at) and takes the place of the alias's earlier offer for that
    thread, which ends the earlier receipt there. With no place the two start at the same post, the thread's
    start. The newer offer can end before the earlier one did, when its call had less room or a smaller `limit`.
    No post is lost by that: the earlier receipt has ended, and a later answer starts at the same post."""
    with conn.transaction():
        for move in moves:
            conn.execute(
                "INSERT INTO for_you_places (alias_id, conversation_id, seen_seq, posted, moved_at)"
                " VALUES (?, ?, ?, ?, ?) ON CONFLICT (alias_id, conversation_id) DO UPDATE SET"
                " seen_seq = CASE WHEN excluded.seen_seq > for_you_places.seen_seq"
                " THEN excluded.seen_seq ELSE for_you_places.seen_seq END,"
                " posted = CASE WHEN excluded.posted > for_you_places.posted"
                " THEN excluded.posted ELSE for_you_places.posted END, moved_at = excluded.moved_at"
                " WHERE excluded.seen_seq > for_you_places.seen_seq OR excluded.posted > for_you_places.posted",
                move,
            )
        for offer in offers:
            conn.execute(
                "INSERT INTO for_you_offers"
                " (alias_id, conversation_id, receipt, after_seq, through_seq, posted, offered_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (alias_id, conversation_id) DO UPDATE SET"
                " receipt = excluded.receipt, after_seq = excluded.after_seq, through_seq = excluded.through_seq,"
                " posted = excluded.posted, offered_at = excluded.offered_at",
                offer,
            )
