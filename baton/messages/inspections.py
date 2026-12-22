"""Deliberate inspections of open board posts, and the host's read of them by question and opening.

`inspect` serves one open tracked post to a reader who chose it, and keeps one row in `post_inspections` saying
so. It is the only thing that writes that table. Browsing, search, the For You read, history, `get_message` and every
other read leave no row. The row holds who inspected which opening of which post, when, and the board position
the thread had reached. It holds no text, token or argument.

An opening is one round of a tracked post: from the step that opened or reopened it to the reply that resolved
it. It is named by the post behind that step, which is what `resolution_seen` already names on a send. The
caller passes the opening it selected. The inspection is taken only while that is still the post's latest step
and still leaves it open, checked in the transaction that writes the row. So an inspection chosen from an old
preview is never counted in a later round.

One inspector counts once in a round. A guest is its alias ID and a persistent reader is its role. A repeat,
a retry, a second call at the same moment and a new binding of the same alias all find the first row and
return its ID. The ID is opaque and grants nothing.

An inspection is the host's record that it served the post. A reply lost on the way back leaves the row, and
nothing here shows that anyone read the answer. It gives no ownership, and changes no post, step, mailbox,
wake or quota.

`mark_closed` keeps one clock reading when a reply resolves a round that someone inspected, so a report can
tell a seat that completed while the round was open from one that completed after it closed.

`page` is the read side for the host owner's report in `baton.swarm.attention`. It reads only.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Callable
from typing import Any

from baton import board_read, events, monotonic
from baton.database import Connection
from baton.errors import Forbidden, InvalidRequest, UnknownConversation, UnknownMessage

from . import resolution
from .rendering import as_page_for

OBSERVATION = re.compile(r"obs_[a-f0-9]{32}")
MAX_ROUNDS = 50  # of one page of the report
SCAN = 200  # the tracked posts one page of open questions looks at, open or closed
# One refusal for a post that is not tracked, one that is resolved, one whose latest step the caller cannot see
# and one that has moved on from the step the caller selected. It names no step.
NOT_OPEN = (
    "resolution_seen is not the open step this host shows you for this post, so no inspection was recorded. "
    "List the open posts again and pass the step you see"
)


def workspace_of(config: Any) -> str:
    """The name an inspection is kept under. A host that serves no named workspace keeps the empty name."""
    return config.workspace.name if config.workspace else ""


def inspect(
    conn: Connection,
    config: Any,
    role: str,
    message_id: Any,
    seen: Any,
    *,
    identity: dict[str, Any] | None = None,
    conversation_id: Any = None,
    binding: Callable[[Connection], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Serve the open post `message_id` to `role` and record that inspection of the opening `seen`.

    `seen` is the tracked post's own ID while nothing has moved it, or the ID of the reply that last reopened
    it. `conversation_id`, when given, is the conversation the post must be in. A guest is identified by the
    alias its binding proves, and has none without one. The read check, the open step and the row are one
    write transaction, and the answer is returned only after it commits.

    `binding` is the guard's lookup of the proof behind `identity`, for a call that came with one. It is run on
    `conn` inside that transaction and must still give the same alias acting as `role`. A proof that expired
    or whose mapping changed since the guard read it is refused, and nothing is stored.

    A post the caller cannot read, one that does not exist and one in another conversation give the refusal
    `get_message` gives. Every other failure of the step gives `NOT_OPEN`. Neither stores anything.
    """
    if not isinstance(message_id, str) or not message_id:
        raise InvalidRequest("message_id must be the message_id of an open post")
    if not isinstance(seen, str) or not seen:
        raise InvalidRequest("resolution_seen must be the message_id of the open step you selected")
    if conversation_id is not None and not (isinstance(conversation_id, str) and conversation_id):
        raise InvalidRequest("conversation_id must be a conversation ID, or be left out")
    if role == "guest":
        if not identity or not isinstance(identity.get("alias_id"), str):
            raise Forbidden("alias binding is missing, invalid or expired")
        kind, inspector = "alias", identity["alias_id"]
    elif role in config.roles:
        kind, inspector = "role", role
    else:
        raise Forbidden("an inspection needs a configured role or a bound guest alias")
    condition, values = board_read.message_condition(config, role)
    key = (message_id, seen, workspace_of(config), kind, inspector)
    with conn.transaction():
        if binding is not None:
            current = binding(conn)
            if not identity or (current["alias_id"], current["effective_role"]) != (identity.get("alias_id"), role):
                raise Forbidden("alias binding is missing, invalid or expired")
        row = conn.execute(
            "SELECT m.*, m.conversation_seq AS seq FROM posts m"
            f" WHERE m.id = :message_id AND m.conversation_id IS NOT NULL AND {condition}",
            {**values, "message_id": message_id},
        ).fetchone()
        if row is None or conversation_id not in (None, row["conversation_id"]):
            raise UnknownMessage(f"there is no conversation post {message_id} that you can read")
        if resolution.open_step(conn, config, role, message_id) != seen:
            raise InvalidRequest(NOT_OPEN)
        reached = conn.execute("SELECT last_seq FROM conversations WHERE id = ?", (row["conversation_id"],)).one()
        conn.execute(
            "INSERT INTO post_inspections"
            " (id, post_id, opening, workspace, kind, inspector, through_seq, at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (post_id, opening, workspace, kind, inspector) DO NOTHING",
            (f"obs_{secrets.token_hex(16)}", *key, reached["last_seq"], events.now()),
        )
        kept = conn.execute(
            "SELECT id FROM post_inspections"
            " WHERE post_id = ? AND opening = ? AND workspace = ? AND kind = ? AND inspector = ?",
            key,
        ).one()
        [shown] = as_page_for(conn, role, [row], config=config)
    return {"observation_id": kept["id"], "message_id": message_id, "resolution_seen": seen, "post": shown}


def mark_closed(conn: Connection, message_id: str) -> None:
    """Keep where the host's comparable clock stands as the stored reply `message_id` resolves an inspected round.

    Called in the transaction that stores the reply, before it commits, so the round is still open to every
    other reader at this reading. It writes one row in `post_closes` and changes no step. A reply that resolved
    nothing, a round nobody inspected and a host with no such clock (`baton.monotonic`) leave no row, and a
    report then says that the order of that close and a seat's completion is unknown.
    """
    read = monotonic.now()
    if read is None:
        return
    conn.execute(
        "INSERT INTO post_closes (post_id, opening, by_post_id, clock, ticks)"
        " SELECT r.post_id, o.by_post_id, r.by_post_id, ?, ? FROM post_resolutions r"
        " JOIN post_resolutions o ON o.post_id = r.post_id AND o.step = r.step - 1"
        " WHERE r.by_post_id = ? AND r.action = 'resolve' AND EXISTS (SELECT 1 FROM post_inspections i"
        " WHERE i.post_id = r.post_id AND i.opening = o.by_post_id)",
        (*read, message_id),
    )


def head(conn: Connection, conversation_id: str) -> tuple[int, int]:
    """Where a report's snapshot ends now: the conversation's last board position and the last inspection kept."""
    row = conn.execute("SELECT last_seq FROM conversations WHERE id = ?", (conversation_id,)).fetchone()
    if row is None:
        raise UnknownConversation(conversation_id)
    kept = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM post_inspections").one()[0]
    return row["last_seq"], kept


def since(conn: Connection) -> str | None:
    """When this database began to keep inspections. Nothing before it was observed."""
    row = conn.execute("SELECT value FROM log_meta WHERE key = 'inspections_since'").fetchone()
    return None if row is None else row["value"]


def page(
    conn: Connection,
    config: Any,
    conversation_id: str,
    *,
    through_seq: int,
    observations_through: int,
    message_id: str | None = None,
    after: str | int | None = None,
    limit: int = 20,
) -> tuple[list[dict[str, Any]], str | int | None]:
    """One page of rounds as the board and the inspections stood at a fixed snapshot, oldest first, and its place.

    The place is what to pass as `after` for the page that follows, or None when nothing follows.

    Without `message_id` these are the current rounds of the tracked posts of the conversation that were open
    at `through_seq`, one for each post, in the order the posts were sent. One page looks at no more than `SCAN`
    tracked posts of that snapshot after `after`, open or closed, through an index, so its work does not grow
    with the closed questions of the conversation. A tracked post sent after the snapshot is passed over. It
    ends at `limit` rounds or at the last post it looked at, whichever comes first, and its place is that post.
    So a page can hold fewer rounds than `limit`, or none, and still have a place. A caller that follows the
    places meets each open question once.

    With `message_id` they are every round of that one tracked post, open or closed, in step order, and the
    place is the last step listed.

    Each round lists its inspections up to `observations_through`, each with whether its inspector followed up
    (`_followed`). Both are found by the post and its opening, so no other post's inspection and no other
    round's is read. Nothing after the snapshot is counted, so a later page of the same snapshot counts as the
    first did. A round with no inspection is still listed.

    A round closed at the snapshot also has `closed_clock`, the reading `mark_closed` kept for it, or None.
    """
    place: str | int | None = None
    if message_id is None:
        paged, params = "", {"conversation_id": conversation_id, "head": through_seq, "scan": SCAN}
        if after is not None:
            paged = (
                " AND (o.opened_at, o.post_id) > ((SELECT a.opened_at FROM post_resolutions a"
                " WHERE a.post_id = :after AND a.step = 1), :after)"
            )
            params["after"] = after
        # Nothing here filters on a post's state, so LIMIT counts the tracked posts looked at, not the open ones.
        # A post sent after the snapshot is passed over, so a page's place is always a post of its own snapshot
        # and the cursor made from it is one the next page takes.
        scanned = conn.execute(
            "SELECT o.post_id, m.conversation_seq AS seq,"
            " (SELECT r.action FROM post_resolutions r JOIN posts b ON b.id = r.by_post_id"
            " WHERE r.post_id = o.post_id AND b.conversation_seq <= :head"
            " ORDER BY r.step DESC LIMIT 1) AS latest"
            " FROM post_resolutions o JOIN posts m ON m.id = o.post_id"
            f" WHERE o.step = 1 AND o.conversation_id = :conversation_id AND m.conversation_seq <= :head{paged}"
            " ORDER BY o.opened_at, o.post_id LIMIT :scan",
            params,
        ).fetchall()
        posts: list[Any] = []
        for one in scanned:
            if one["latest"] == "resolve":  # resolved at the snapshot
                continue
            if len(posts) == limit:  # another open question follows on this page's own scan
                place = posts[-1]["post_id"]
                break
            posts.append(one)
        else:
            # A full scan may have more behind it. The next page starts after everything this one looked at.
            place = scanned[-1]["post_id"] if len(scanned) == SCAN else None
        found = [(post, step) for post in posts for step in _openings(conn, post["post_id"], through_seq, newest=True)]
    else:
        post = conn.execute(
            "SELECT o.post_id, m.conversation_seq AS seq FROM post_resolutions o JOIN posts m ON m.id = o.post_id"
            " WHERE o.post_id = ? AND o.step = 1 AND o.conversation_id = ? AND m.conversation_seq <= ?",
            (message_id, conversation_id, through_seq),
        ).fetchone()
        if post is None:
            raise UnknownMessage(f"there is no tracked post {message_id} in {conversation_id}")
        start = after if isinstance(after, int) else 0
        steps = _openings(conn, message_id, through_seq, after=start, limit=limit + 1)
        if len(steps) > limit:
            steps = steps[:limit]
            place = steps[-1]["step"]
        found = [(post, step) for step in steps]
    workspace = workspace_of(config)
    listed = []
    for post, step in found:
        seen = conn.execute(
            "SELECT id, kind, inspector, through_seq, at FROM post_inspections"
            " WHERE post_id = ? AND opening = ? AND workspace = ? AND seq <= ? ORDER BY seq",
            (post["post_id"], step["by_post_id"], workspace, observations_through),
        ).fetchall()
        end = step["closed_seq"] or through_seq
        # Only a round closed at the snapshot has a close to read. An open round's lookup names no opening.
        close = conn.execute(
            "SELECT clock, ticks FROM post_closes WHERE post_id = ? AND opening = ?",
            (post["post_id"], step["by_post_id"] if step["closed_seq"] else None),
        ).fetchone()
        first = min((one["through_seq"] for one in seen), default=end)
        followed = _followed(conn, conversation_id, post["post_id"], first, end)
        listed.append(
            {
                "message_id": post["post_id"],
                "seq": post["seq"],
                "round": step["by_post_id"],
                "step": step["step"],
                "state": "closed" if step["closed_seq"] else "open",
                "opened_seq": step["seq"],
                "opened_at": step["at"],
                "closed_seq": step["closed_seq"],
                "closed_clock": None if close is None else (close["clock"], close["ticks"]),
                "observations": [
                    {
                        **{name: one[name] for name in ("id", "kind", "inspector", "through_seq", "at")},
                        "linked": followed.get((one["kind"], one["inspector"]), 0) > one["through_seq"],
                    }
                    for one in seen
                ],
            }
        )
    return listed, place


def _openings(
    conn: Connection, post_id: str, through_seq: int, *, after: int = 0, limit: int = 1, newest: bool = False
) -> list[Any]:
    """The steps that opened or reopened a tracked post by `through_seq`, each with where its round was closed.

    A round is closed by the next step, when that step was taken by `through_seq`. In step order after `after`,
    or with `newest` only the latest one.
    """
    return conn.execute(
        "SELECT r.step, r.by_post_id, b.conversation_seq AS seq, b.at,"
        " (SELECT c.conversation_seq FROM post_resolutions n JOIN posts c ON c.id = n.by_post_id"
        " WHERE n.post_id = r.post_id AND n.step = r.step + 1 AND c.conversation_seq <= :head) AS closed_seq"
        " FROM post_resolutions r JOIN posts b ON b.id = r.by_post_id"
        " WHERE r.post_id = :post_id AND r.action != 'resolve' AND b.conversation_seq <= :head AND r.step > :after"
        f" ORDER BY r.step {'DESC' if newest else 'ASC'} LIMIT :limit",
        {"post_id": post_id, "head": through_seq, "after": after, "limit": limit},
    ).fetchall()


def _followed(conn: Connection, conversation_id: str, post_id: str, after_seq: int, end_seq: int) -> dict[tuple, int]:
    """The last board position at which each author followed up on `post_id`, after `after_seq` through `end_seq`.

    A follow-up is a direct reply to the post, or a post that names it in `references` as a review or a
    correction. Both are found by index, so no other post of the thread is read. An author is a guest alias by
    its ID or a role by its name, as an inspector is. A host notice has no author and is never one.
    """
    window = {"post_id": post_id, "conversation_id": conversation_id, "after": after_seq, "end": end_seq}
    rows = conn.execute(
        "SELECT m.sender, m.alias_id, m.conversation_seq AS seq FROM posts m"
        " WHERE m.reply_to = :post_id AND m.conversation_seq > :after AND m.conversation_seq <= :end"
        " AND m.conversation_id = :conversation_id"
        " UNION ALL SELECT m.sender, m.alias_id, r.source_seq FROM post_references r"
        " JOIN posts m ON m.id = r.source_post_id"
        " WHERE r.target_post_id = :post_id AND r.source_seq > :after AND r.source_seq <= :end",
        window,
    )
    last: dict[tuple, int] = {}
    for row in rows:
        if row["sender"] is None:
            continue
        author = ("alias", row["alias_id"]) if row["sender"] == "guest" else ("role", row["sender"])
        last[author] = max(last.get(author, 0), row["seq"])
    return last
