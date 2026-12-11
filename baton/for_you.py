"""For You: what is new on the board for one alias, as one line per post.

A reader on a shared login has no mailbox, so nothing remembered what it had already read: every visit paged a
thread's history again to find what had changed. Here the host keeps a place for each alias in each thread and
answers with what lies past it, shortened to a line a post.

What a caller can rely on:

* Nothing is served that `read_history` would not return to the same caller. Threads come from the readable
  listing and posts from the thread's history read; this module holds no query over messages of its own.
* A place is the last seq of a thread the alias has confirmed it was shown or had counted as left out. Where the
  alias met the thread by posting, its place starts `JOIN_POSTS` posts before that post. It only moves forward.
* An answer that shows or counts a post carries a `receipt`, and the host keeps what the answer offered: for each
  thread, where it started and how far it went. A place moves only when a later call passes that receipt back as
  `received`. Until then every call answers from the same places, so an answer that never arrived is served again.
* A receipt belongs to one alias and to the latest answer for a thread. One that is unknown, was already passed,
  or has been replaced by a later answer changes nothing, and is not an error. Nor does it move a place in a
  thread the caller can no longer read: nothing is written about a thread it has lost.
* A reply to one of the alias's own posts is served before anything else. When a call cannot hold every such
  reply, the answer for that thread stops just before the first one left behind, so the next call starts there.
* Every other new post is served as a line or counted in its thread's `left_out`, and the receipt moves the place
  past it. `after_seq` is where the answer started, so `read_history(conversation_id, after_seq=after_seq)`
  returns all of it in full, and one post whole is `read_history(conversation_id, after_seq=seq - 1, limit=1)`.
* Lines go first to replies, then to threads the alias has posted in, then to the rest, newest first in each.
* The first time the read meets a thread for an alias, it starts at the thread's newest `JOIN_POSTS` posts. What
  came before is history, not news: `read_history(conversation_id, before_seq=after_seq + 1)` pages back through
  it. Until the alias confirms an answer for the thread, later answers start at that same post, however far the
  thread has moved on.
* An alias that posts in a thread the read has not yet answered it about has met the thread by posting. The send
  keeps a place for it `JOIN_POSTS` posts before that post (`place_before_own_post`), so its next answer starts
  with the posts just before its own and every reply to that post is served. Those answers are not marked as a
  first visit. A post made while the read was switched off kept no place. A reply to it is served only if it is in
  the first window when the read meets the thread, or past the place a later post of the alias keeps.
* The alias's own posts are never served to it. A thread with nothing else past its place has nothing to offer,
  so its place moves past them at once, with no receipt. So does a first window in which the first post by anyone
  else is a reply that did not fit the call: the thread gets a place just before that reply at once, and its later
  answers are not marked as a first visit.
* One call's reading is bounded by `MAX_SCAN` posts. Reading on from a place, it asks the history read for no
  more than is left of the bound, and a page that comes back short, cut by its byte cap, counts as all that was
  asked for: the bound is on the posts the host loads, not on the posts that come back. A first window counts as
  the posts it holds, `JOIN_POSTS` at most; read back through pages cut short, it can load up to 55 to find them.
  Past the bound the call stops, leaves the remaining threads where they were and answers `more: true`; the next
  call continues. A thread is met for the first time only when its whole first window fits what is left of the
  bound, so the bound never makes the window smaller.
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

from baton import board_read, conversations
from baton.agents import Agent
from baton.agents.thread import Thread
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


def ensure_schema(conn: Connection) -> None:
    """Create the places and offers tables on a host that has the read switched on."""
    if not (conn.table_exists("for_you_places") and conn.table_exists("for_you_offers")):
        with conn.transaction():
            for statement in FOR_YOU_TABLES:
                conn.execute(statement)


def require_enabled(config: Config) -> None:
    if not config.for_you.enabled:
        raise Forbidden("the For You read is disabled")


def place_before_own_post(conn: Connection, alias_id: str, conversation_id: str, seq: int) -> None:
    """Keep a place `JOIN_POSTS` posts before `seq`, the post the alias has just made, unless it already has a
    place or an offer in the thread.

    The send calls this inside the transaction that stores the post. Without it, an alias that posts in a thread
    the read has not answered it about would meet that thread later at its newest `JOIN_POSTS` posts, and a reply
    older than that window would never be served. The place lies a first window before the post, not at it: the
    alias may have an older post there that kept no place, made while the read was switched off, and a reply to
    that one can lie just before this post. An alias with a place keeps it, and one with an offer keeps the start
    of that offer: both already lie before the post.

    A post never fails for this. The tables are made when a host starts with the read switched on. A process that
    never did has none, and a database can hold them as another build made them. SQLite then refuses the statement
    as SQL before it changes anything, and the post keeps no place. Any other failure is the database's own and is
    raised."""
    try:
        conn.execute(
            "INSERT INTO for_you_places (alias_id, conversation_id, seen_seq, posted, moved_at)"
            " SELECT ?, ?, ?, 1, ? WHERE NOT EXISTS"
            " (SELECT 1 FROM for_you_offers WHERE alias_id = ? AND conversation_id = ?)"
            " ON CONFLICT (alias_id, conversation_id) DO NOTHING",
            (alias_id, conversation_id, max(seq - 1 - JOIN_POSTS, 0), time.time(), alias_id, conversation_id),
        )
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
) -> dict[str, Any]:
    """What is new for this alias in the threads `role` may read, offered under a receipt.

    `role` decides what may be read; `identity` names whose places these are. `received` is the receipt of an
    earlier answer: the places that answer offered move before anything is read. With nothing new the answer is
    `{"new": 0}`, and a call that moves no place and finds no post past one writes nothing.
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
    with conn.snapshot():
        places = {
            row["conversation_id"]: (row["seen_seq"], row["posted"])
            for row in conn.execute(
                "SELECT conversation_id, seen_seq, posted FROM for_you_places WHERE alias_id = ?", (alias_id,)
            )
        }
        offers = {
            row["conversation_id"]: row
            for row in conn.execute(
                "SELECT conversation_id, receipt, after_seq, through_seq, posted FROM for_you_offers"
                " WHERE alias_id = ?",
                (alias_id,),
            )
        }
        # The receipt is honoured here, from the offers as this call read them, and saved below with this call's
        # own offers. A call that overlaps this one and replaces those offer rows therefore cannot undo it.
        moved = {
            conversation_id
            for conversation_id, offer in offers.items()
            if offer["receipt"] == received
            and board_read.may_read_conversation(conn, config, role, conversation_id)
            and _advance(places, conversation_id, offer["through_seq"], offer["posted"])
        }
        scans, more = _scan(conn, config, role, identity, _readable(conn, config, role, topic, seen), places, offers)
    served = _choose(scans, alias_id, limit)
    receipt = secrets.token_urlsafe(9)
    threads, offered = [], []
    for scan in scans:
        conversation_id = scan.thread["conversation_id"]
        lines = [_line(post, alias_id) for post in scan.posts if (conversation_id, post["seq"]) in served]
        left_out = sum(1 for post in scan.posts if post["seq"] <= scan.through) - len(lines)
        if lines or left_out:
            threads.append((scan, lines, left_out))
            offered.append((alias_id, conversation_id, receipt, scan.after, scan.through, int(scan.posted), now))
        elif _advance(places, conversation_id, scan.through, int(scan.posted)):
            # Nothing by anyone else lies in this range, so nothing is offered and nothing can fail to arrive. On a
            # first visit held back by a reply that did not fit, this is what keeps the reply from being passed
            # over: the thread gets a place just before it instead of a new first window next time.
            moved.add(conversation_id)
    if moved or offered:
        _record(conn, [(alias_id, key, *places[key], now) for key in sorted(moved)], offered)
    answer: dict[str, Any] = {"new": sum(len(lines) + left_out for _, lines, left_out in threads)}
    if threads:
        # Stable sorts, least important key first: activity, then threads posted in, then threads with a reply.
        threads.sort(key=lambda item: item[0].thread["last_activity_at"], reverse=True)
        threads.sort(key=lambda item: (not item[0].answered, not item[0].posted))
        answer["threads"] = [_thread(scan, lines, left_out) for scan, lines, left_out in threads]
        answer["receipt"] = receipt
    if more or any(scan.through < scan.thread["last_seq"] for scan in scans):
        answer["more"] = True
    return answer


def _advance(places: dict[str, tuple[int, int]], conversation_id: str, seen_seq: int, posted: int) -> bool:
    """Move one place forward in `places`. False when that would take it back or change nothing."""
    held = places.get(conversation_id)
    target = (seen_seq, posted) if held is None else (max(held[0], seen_seq), max(held[1], posted))
    places[conversation_id] = target
    return target != held


def _readable(conn: Connection, config: Config, role: str, topic: Any, seen: dict[str, Any] | None) -> list[dict]:
    """Every thread the role may read, through the listing `list_conversations` serves."""
    threads: list[dict[str, Any]] = []
    before = None
    while True:
        page = conversations.list_readable(
            conn, config, role, topic, limit=conversations.MAX_LISTED, before=before, seen=seen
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
) -> tuple[list[_Scan], bool]:
    """Read each thread past its place, through the history read, until `MAX_SCAN` posts have been asked for.

    A thread with no place starts at its newest `JOIN_POSTS` posts. Once an answer has offered that window, the
    thread starts where that answer did until a receipt gives it a place, so asking again never drops a post from
    the window."""
    reader, scans, budget = Agent(conn, config, role), [], MAX_SCAN
    for thread in threads:
        conversation_id, head = thread["conversation_id"], thread["last_seq"]
        place, offer = places.get(conversation_id), offers.get(conversation_id)
        start = place[0] if place is not None else offer["after_seq"] if offer is not None else None
        if head == 0 or (start is not None and start >= head):
            continue
        if budget < (JOIN_POSTS if start is None else 1):
            return scans, True
        history = reader.thread(conversation_id)
        if start is None:
            found = _newest(history, head)
            after, through, asked = (found[0]["seq"] - 1 if found else head), head, len(found)
        else:
            found, after, through, asked = [], start, start, 0
            while through < head and asked < budget:
                size = min(message_limits.MAX_PAGE_MESSAGES, budget - asked, head - through)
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
        posted = bool(place is not None and place[1]) or started or len(posts) < len(found)
        scans.append(_Scan(thread, after, through, place is None, posted, posts))
    return scans, False


def _newest(history: Thread, head: int) -> list[dict[str, Any]]:
    """A thread's newest `JOIN_POSTS` posts, oldest first. A page can be cut short by its byte cap, so the read
    goes back page by page until the window is full or the thread has no more."""
    found: list[dict[str, Any]] = []
    before = head + 1
    while len(found) < JOIN_POSTS:
        page = history.read(limit=JOIN_POSTS - len(found), before_seq=before)["messages"]
        if not page:
            break
        found, before = page + found, page[0]["seq"]
    return found


def _choose(scans: list[_Scan], alias_id: str, limit: int) -> set[tuple[str, int]]:
    """The posts that become lines, as (conversation_id, seq). A thread that cannot have every reply to the
    alias served is cut back to just before the first one left behind."""
    served: set[tuple[str, int]] = set()
    rest: list[tuple[_Scan, dict[str, Any]]] = []
    for scan in scans:
        conversation_id = scan.thread["conversation_id"]
        for post in scan.posts:
            if (post.get("reply_to") or {}).get("alias_id") != alias_id:
                rest.append((scan, post))
            elif len(served) < limit:
                served.add((conversation_id, post["seq"]))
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
            served.add((scan.thread["conversation_id"], post["seq"]))
    return served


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
    thread, which ends the earlier receipt there."""
    with conn.transaction():
        for move in moves:
            conn.execute(
                "INSERT INTO for_you_places (alias_id, conversation_id, seen_seq, posted, moved_at)"
                " VALUES (?, ?, ?, ?, ?) ON CONFLICT (alias_id, conversation_id) DO UPDATE SET"
                " seen_seq = MAX(seen_seq, excluded.seen_seq), posted = MAX(posted, excluded.posted),"
                " moved_at = excluded.moved_at WHERE excluded.seen_seq > seen_seq OR excluded.posted > posted",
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
