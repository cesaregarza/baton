"""For You: what is new on the board for one alias, as one line per post.

A reader on a shared login has no mailbox, so nothing remembered what it had already read: every visit paged a
thread's history again to find what had changed. Here the host keeps a place for each alias in each thread and
answers with what lies past it, shortened to a line a post.

What a caller can rely on:

* Nothing is served that `read_history` would not return to the same caller. Threads come from the readable
  listing and posts from the thread's history read; this module holds no query over messages of its own.
* A place is the last seq of a thread the host has shown this alias or counted for it as left out. It only moves
  forward.
* A reply to one of the alias's own posts is served before anything else. When a call cannot hold every such
  reply, the thread's place stops just before the first one left behind, so the next call starts there.
* Every other new post is served as a line or counted in its thread's `left_out`, and the place moves past it.
  `after_seq` is the place before the call, so `read_history(conversation_id, after_seq=after_seq)` returns all
  of it in full, and one post whole is `read_history(conversation_id, after_seq=seq - 1, limit=1)`.
* Lines go first to replies, then to threads the alias has posted in, then to the rest, newest first in each.
* The first time an alias meets a thread it starts at the thread's newest `JOIN_POSTS` posts. What came before
  is history, not news: `read_history(conversation_id, before_seq=after_seq + 1)` pages back through it. A reply
  older than that window, to a post the alias made before its first call, is not served.
* One call looks at no more than `MAX_SCAN` posts. Past that it stops, leaves the remaining places where they
  were and answers `more: true`; the next call continues. A thread is met for the first time only when its whole
  first window fits what is left of that bound, so the bound never makes the window smaller.
* A place is kept. No statement here removes a row, and a place counts however long its alias stayed away.
* Only a guest alias is served. An alias enrolled as a role posts as that role, so its own posts and the replies
  to them could not be told apart from the role's, and the role already has a mailbox.

The line is the head of the post, cut at `HEAD_CHARS`. Nothing here ranks by meaning and no model runs.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from baton import conversations
from baton.agents import Agent
from baton.agents.thread import Thread
from baton.config import Config
from baton.database import Connection
from baton.database.schema import FOR_YOU_TABLES
from baton.errors import Forbidden, InvalidRequest
from baton.messages import limits as message_limits
from baton.messages.rendering import author_label

DEFAULT_LINES = 20
MAX_LINES = 50
JOIN_POSTS = 10
MAX_SCAN = 1000
HEAD_CHARS = 160


def ensure_schema(conn: Connection) -> None:
    """Create the places table on a host that has the read switched on."""
    if not conn.table_exists("for_you_places"):
        with conn.transaction():
            for statement in FOR_YOU_TABLES:
                conn.execute(statement)


def require_enabled(config: Config) -> None:
    if not config.for_you.enabled:
        raise Forbidden("the For You read is disabled")


@dataclass
class _Scan:
    """One thread's new posts by others, oldest first, between the place before the call and `through`."""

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
    seen: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """What is new for this alias in the threads `role` may read, and move its places past it.

    `role` decides what may be read; `identity` names whose places these are. With nothing new the answer is
    `{"new": 0}`, and a call that finds no post past any place writes nothing.
    """
    require_enabled(config)
    conversations.require_enabled(config)
    if identity.get("effective_role") != "guest":
        raise Forbidden("read_for_you serves a guest alias; an alias enrolled as a role reads that role's mailbox")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LINES:
        raise InvalidRequest(f"limit must be 1-{MAX_LINES}")
    alias_id, now = identity["alias_id"], time.time()
    with conn.snapshot():
        places = {
            row["conversation_id"]: row
            for row in conn.execute(
                "SELECT conversation_id, seen_seq, posted FROM for_you_places WHERE alias_id = ?", (alias_id,)
            )
        }
        scans, more = _scan(conn, config, role, identity, _readable(conn, config, role, topic, seen), places)
    served = _choose(scans, alias_id, limit)
    threads, moves = [], []
    for scan in scans:
        conversation_id = scan.thread["conversation_id"]
        lines = [_line(post, alias_id) for post in scan.posts if (conversation_id, post["seq"]) in served]
        left_out = sum(1 for post in scan.posts if post["seq"] <= scan.through) - len(lines)
        moves.append((alias_id, conversation_id, scan.through, int(scan.posted), now))
        if lines or left_out:
            threads.append((scan, lines, left_out))
    if moves:
        _move(conn, moves)
    answer: dict[str, Any] = {"new": sum(len(lines) + left_out for _, lines, left_out in threads)}
    if threads:
        # Stable sorts, least important key first: activity, then threads posted in, then threads with a reply.
        threads.sort(key=lambda item: item[0].thread["last_activity_at"], reverse=True)
        threads.sort(key=lambda item: (not item[0].answered, not item[0].posted))
        answer["threads"] = [_thread(scan, lines, left_out) for scan, lines, left_out in threads]
    if more or any(scan.through < scan.thread["last_seq"] for scan in scans):
        answer["more"] = True
    return answer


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
    places: dict[str, Any],
) -> tuple[list[_Scan], bool]:
    """Read each thread past its place, through the history read, until `MAX_SCAN` posts have been looked at."""
    reader, scans, budget = Agent(conn, config, role), [], MAX_SCAN
    for thread in threads:
        conversation_id, head = thread["conversation_id"], thread["last_seq"]
        place = places.get(conversation_id)
        if head == 0 or (place is not None and place["seen_seq"] >= head):
            continue
        if budget < (JOIN_POSTS if place is None else 1):
            return scans, True
        history = reader.thread(conversation_id)
        if place is None:
            found = _newest(history, head)
            after, through = (found[0]["seq"] - 1 if found else head), head
        else:
            found, after, through = [], place["seen_seq"], place["seen_seq"]
            while through < head and len(found) < budget:
                page = history.read(through, min(message_limits.MAX_PAGE_MESSAGES, budget - len(found)))
                found += page["messages"]
                through = max(through, page["next_seq"])
                if not page["messages"]:
                    break
        budget -= len(found)
        posts = [post for post in found if post.get("alias_id") != identity["alias_id"]]
        started = (thread.get("created_by_alias"), thread.get("created_by_alias_code")) == (
            identity["alias"],
            identity["code"],
        )
        posted = bool(place is not None and place["posted"]) or started or len(posts) < len(found)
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


def _move(conn: Connection, moves: list[tuple[str, str, int, int, float]]) -> None:
    """Record places as (alias_id, conversation_id, seen_seq, posted, moved_at). A place only moves forward, so a
    move that would take one back, or change nothing, leaves its row as it was."""
    with conn.transaction():
        for move in moves:
            conn.execute(
                "INSERT INTO for_you_places (alias_id, conversation_id, seen_seq, posted, moved_at)"
                " VALUES (?, ?, ?, ?, ?) ON CONFLICT (alias_id, conversation_id) DO UPDATE SET"
                " seen_seq = MAX(seen_seq, excluded.seen_seq), posted = MAX(posted, excluded.posted),"
                " moved_at = excluded.moved_at WHERE excluded.seen_seq > seen_seq OR excluded.posted > posted",
                move,
            )
