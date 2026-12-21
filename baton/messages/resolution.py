"""Open board posts, and the replies that resolve or reopen them.

A conversation post sent with `resolution="open"` is tracked from then on. A reply sent with
`resolution="resolve"` or `"reopen"`, whose `reply_to` names a tracked post, moves that post between open
and resolved. Each step is one row in `post_resolutions`, written in the transaction that stores the post
carrying it and never edited afterwards. That post is the evidence for the step and names who took it.

A plain post, a plain reply, `attention` and `needs_decision` write nothing here. Direct messages and host
notices are never tracked. This state is separate from a graph strand's, which stays a derived reading.

A reader is told only what its own visible posts prove. The state it sees is the latest step whose post it
may read, and a step it cannot read is neither shown nor counted. A sender may take a step only when it can
read the post that took the latest one. Every other case gets one refusal that names no hidden post.

A resolve or reopen may also name the step its sender last saw, as `resolution_seen`. That is the visible
identifier of a step: the `message_id` under the tracked post's `resolution.by`, or the tracked post's own
`message_id` while nothing has moved it. Such a send is taken only while that step is still the latest one,
so a decision made on an earlier round cannot land on a later one. Nothing is stored for the condition: the
step before a stored step is the one it named.
"""

from __future__ import annotations

from typing import Any

from baton import board_read
from baton.database import Connection, Row
from baton.errors import InvalidRequest, UnknownConversation

from .rendering import as_page, attribution

OPEN, RESOLVE, REOPEN = "open", "resolve", "reopen"
ACTIONS = (OPEN, RESOLVE, REOPEN)
# The state each step leaves its post in, and the state a step needs to find.
STATE = {OPEN: "open", REOPEN: "open", RESOLVE: "resolved"}
NEEDS = {RESOLVE: "open", REOPEN: "resolved"}
# The most open posts one list call returns, and the most characters of each post's text it carries.
MAX_OPEN_LISTED = 50
PREVIEW_CHARS = 280
# How the open list is ordered: by each post's own time, or by the time of the latest step its reader can see.
OPENED, ACTIVITY = "opened", "activity"
ORDERS = (OPENED, ACTIVITY)
# The refusal of a stale `resolution_seen`. It quotes nothing, so the remote CLI shows it as the host gave it.
STALE = (
    "resolution_seen is not the latest step this host shows you for the post at reply_to, so nothing "
    "was sent. Read the post again, then decide on the step you see"
)


def check(action: Any, reply_to: Any) -> str | None:
    """The validated action of a conversation send, or None for an ordinary post."""
    if action is None:
        return None
    if not isinstance(action, str) or action not in ACTIONS:
        raise InvalidRequest("resolution must be open, resolve or reopen, or be left out")
    if action != OPEN and reply_to is None:
        raise InvalidRequest(
            f"resolution={action} needs reply_to: the message_id of the tracked post this reply settles or reopens"
        )
    return action


def check_step(action: Any, reply_to: Any, seen: Any) -> tuple[str | None, str | None]:
    """A conversation send's validated action and `resolution_seen`. The second is None for an unconditional send."""
    action = check(action, reply_to)
    if seen is None:
        return action, None
    if not isinstance(seen, str) or not seen:
        raise InvalidRequest("resolution_seen must be the message_id of the latest step you saw, or be left out")
    if action not in NEEDS:
        raise InvalidRequest("resolution_seen goes only with resolution=resolve or resolution=reopen")
    return action, seen


def admit(
    conn: Connection,
    config: Any,
    conversation_id: str,
    sender: str,
    action: str | None,
    reply_to: str | None,
    seen: str | None = None,
) -> tuple[str | None, int] | None:
    """Where a send's step goes, checked inside the send's write transaction: (tracked post, step number).

    The tracked post is None for `open`, because the post being sent is the one tracked. A resolve or reopen
    needs its parent to be tracked in this conversation, the parent's latest step to be one whose post the
    sender can read, and that step to leave the state this action starts from. The caller has already checked
    that the sender can read the parent itself.

    With `seen` the latest step must also be the one that post took. The check runs under the same write lock
    as the insert, so of two sends that saw the same step at most one is taken.
    """
    if action is None:
        return None
    if action == OPEN:
        return None, 1
    condition, values = board_read.message_condition(config, sender)
    latest = conn.execute(
        "SELECT r.step, r.action, r.by_post_id FROM post_resolutions r JOIN posts root ON root.id = r.post_id"
        " WHERE r.post_id = :target AND root.conversation_id = :conversation_id"
        f" AND {_visible('r.by_post_id', condition)}"
        " AND NOT EXISTS (SELECT 1 FROM post_resolutions n WHERE n.post_id = r.post_id AND n.step > r.step)",
        {**values, "target": reply_to, "conversation_id": conversation_id},
    ).fetchone()
    if seen is not None and (latest is None or latest["by_post_id"] != seen):
        raise InvalidRequest(STALE)
    if latest is None or STATE[latest["action"]] != NEEDS[action]:
        raise InvalidRequest(
            f"resolution={action} applies only to a post that is {NEEDS[action]} now; this host has no such "
            "post at reply_to for you. Read the post again for the state you can see"
        )
    return reply_to, latest["step"] + 1


def open_step(conn: Connection, config: Any, reader: str, post_id: str) -> str | None:
    """The post behind the step that leaves the tracked post `post_id` open now, as `reader` may be told it.

    That is the tracked post itself, or the reply that last reopened it. None when the post is not tracked, when
    its latest step resolved it, and when the reader cannot read the post that took the latest step. The three
    read the same, so the answer says nothing of a step its reader cannot see. It reads and changes nothing.
    """
    condition, values = board_read.message_condition(config, reader)
    latest = conn.execute(
        "SELECT r.action, r.by_post_id FROM post_resolutions r WHERE r.post_id = :target"
        f" AND {_visible('r.by_post_id', condition)}"
        " AND NOT EXISTS (SELECT 1 FROM post_resolutions n WHERE n.post_id = r.post_id AND n.step > r.step)",
        {**values, "target": post_id},
    ).fetchone()
    return latest["by_post_id"] if latest is not None and STATE[latest["action"]] == "open" else None


def record(
    conn: Connection, place: tuple[str | None, int] | None, action: str | None, message_id: str
) -> dict[str, str] | None:
    """Append the step the stored post `message_id` carries, at the place `admit` gave, and return its receipt.

    Nothing is written for an ordinary post. The table refuses a second step with the same number and a step
    out of turn, so a mistake here fails the whole send.
    """
    if place is None or action is None:
        return None
    tracked = place[0] or message_id
    if action == OPEN:  # the opening step copies where and when its post was sent, for the list's indexes
        conn.execute(
            "INSERT INTO post_resolutions (post_id, step, action, by_post_id, conversation_id, opened_at)"
            " SELECT id, 1, 'open', id, conversation_id, at FROM posts WHERE id = ?",
            (message_id,),
        )
    else:
        conn.execute(
            "INSERT INTO post_resolutions (post_id, step, action, by_post_id) VALUES (?, ?, ?, ?)",
            (tracked, place[1], action, message_id),
        )
    return {"action": action, "message_id": tracked}


def carried(conn: Connection, message_id: str) -> dict[str, str] | None:
    """The step a stored post carried, for a send's receipt and its replay: the action and the tracked post."""
    row = conn.execute("SELECT action, post_id FROM post_resolutions WHERE by_post_id = ?", (message_id,)).fetchone()
    return None if row is None else {"action": row["action"], "message_id": row["post_id"]}


def seen_before(conn: Connection, message_id: str) -> str | None:
    """The post behind the step before the one `message_id` carried: the only step a condition on it could name."""
    row = conn.execute(
        "SELECT p.by_post_id FROM post_resolutions r JOIN post_resolutions p"
        " ON p.post_id = r.post_id AND p.step = r.step - 1 WHERE r.by_post_id = ?",
        (message_id,),
    ).fetchone()
    return None if row is None else row["by_post_id"]


def conditional(step: dict[str, str] | None, seen: str | None) -> dict[str, str] | None:
    """A step's receipt, naming the step it was conditional on when the send gave one."""
    return {**step, "seen": seen} if step and seen is not None else step


def for_reader(
    conn: Connection, reader: str, rows: list[Row], config: Any = None, through_seq: int | None = None
) -> dict[str, dict[str, Any]]:
    """What `reader` is told about resolution for each of these posts, keyed by message id.

    A tracked post gets `state`, and `by` once a reply has moved it: the reply's id, seq, author and time. A
    reply that carried a step gets its `action`. Posts that carried no step are absent, so they read as they
    always have. Only steps whose post the reader may see on the board are used, and with `through_seq` only
    steps taken at or before that board position, so a read at a fixed head keeps the state the head had.

    Every one of these posts that carried a step has an entry, and the entry is empty when the board gives
    the reader nothing to show for it. That is a reply whose tracked post the reader cannot see, and any
    step-carrying post the reader holds only as a mailbox copy after losing the board. The empty entry is the
    marker `rendering.as_page_for` needs to drop the parent of such a post.

    The rule is `board_read.board_condition`, the one explicit references use. A caller that passes no config
    gets the conservative reading: its role flags are unknown, so a retained mailbox copy proves nothing here
    and only a current member is shown a state, a step, the reply behind it or its author.
    """
    ids = sorted({row["id"] for row in rows if row["conversation_id"] is not None})
    if not ids:
        return {}
    places = ", ".join(f":post_{index}" for index in range(len(ids)))
    condition, values = board_read.board_condition(config, reader)
    steps = conn.execute(
        "SELECT r.post_id, r.step, r.action, r.by_post_id, m.conversation_seq, m.sender, m.alias_id, m.alias,"
        f" m.alias_code, m.at, ({condition}) AS by_seen, {_visible('r.post_id', condition)} AS tracked_seen"
        " FROM post_resolutions r JOIN posts m ON m.id = r.by_post_id"
        f" WHERE r.post_id IN ({places}) OR r.by_post_id IN ({places})"
        " ORDER BY r.post_id, r.step",
        {**values, **{f"post_{index}": post_id for index, post_id in enumerate(ids)}},
    ).fetchall()
    wanted = set(ids)
    shown: dict[str, dict[str, Any]] = {}
    for step in steps:
        seen = step["by_seen"] and (through_seq is None or step["conversation_seq"] <= through_seq)
        if step["by_post_id"] in wanted:
            moved = seen and step["tracked_seen"] and step["action"] != OPEN
            shown.setdefault(step["by_post_id"], {"action": step["action"]} if moved else {})
        # Ordered by step, so the last one written here is the latest visible. Step 1 is the post itself.
        if step["post_id"] in wanted and seen and step["tracked_seen"]:
            shown[step["post_id"]] = {"state": STATE[step["action"]], **_by(step)}
    return shown


def _by(step: Row) -> dict[str, Any]:
    """The reply behind a tracked post's current state. A post nobody has moved yet has none: it opened itself."""
    if step["action"] == OPEN:
        return {}
    return {
        "by": {
            **attribution(step),
            "message_id": step["by_post_id"],
            "seq": step["conversation_seq"],
            "from_role": step["sender"],
            "at": step["at"],
        }
    }


def _visible(post_id: str, condition: str) -> str:
    """SQL: the reader may read the post `post_id` names. The inner `m` is the alias the condition is written for."""
    return f"EXISTS (SELECT 1 FROM posts m WHERE m.id = {post_id} AND {condition})"


def list_open(
    conn: Connection,
    config: Any,
    reader: str,
    *,
    conversation_id: str | None = None,
    limit: int = 20,
    before: tuple[str, str] | None = None,
    page_bytes: int | None = None,
    order: str = OPENED,
) -> dict[str, Any]:
    """The open posts `reader` may read in this workspace, newest first, or those of one conversation.

    It walks the opening steps newest first through an index, and for each seeks the latest step the reader
    can see, so it reads no ordinary post. A post is listed while that step leaves it open. One call returns
    at most `limit` short entries, and fewer when `page_bytes` ends the page sooner, as a history page ends.
    The first entry always arrives. `next_cursor` is the last listed entry's time and id when more follow, to
    pass back as `before`. An unknown conversation and one the reader cannot read give the same refusal.

    With `order="activity"` the list is ordered by the time of the latest step the reader can see, newest
    first, so a post reopened today comes before one opened yesterday. Equal times fall back to the post id.
    The cursor's `at` is then that step's time, and a cursor belongs to the order that made it. This order
    reads the steps of every tracked post in scope, where the default walks an index.
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_OPEN_LISTED:
        raise InvalidRequest(f"limit must be 1-{MAX_OPEN_LISTED}")
    if before is not None and not (len(before) == 2 and all(isinstance(part, str) and part for part in before)):
        raise InvalidRequest("cursor must carry at and message_id from next_cursor")
    if not isinstance(order, str) or order not in ORDERS:
        raise InvalidRequest("order must be opened or activity")
    with conn.snapshot():
        if conversation_id is not None and not _readable(conn, config, reader, conversation_id):
            raise UnknownConversation(conversation_id)
        query = _active_query if order == ACTIVITY else _open_query
        sql, params = query(config, reader, conversation_id, before)
        rows = conn.execute(sql, {**params, "limit": limit + 1}).fetchall()
        states = for_reader(conn, reader, rows[:limit], config)
    page = as_page(rows[:limit], lambda row: _listed(row, states.get(row["id"])), page_bytes)
    more = len(page) < len(rows)
    # The cursor is the sort key of the row behind the last listed entry.
    last = rows[len(page) - 1] if more else None
    return {
        "posts": page,
        "next_cursor": {"at": last["sorted_at"], "message_id": last["id"]} if last is not None else None,
    }


def _open_query(
    config: Any, reader: str, conversation_id: str | None, before: tuple[str, str] | None
) -> tuple[str, dict[str, Any]]:
    """The open list's SQL: opening steps `o` in index order, each joined to its post `m` by primary key."""
    condition, values = board_read.message_condition(config, reader)
    where, params = "", dict(values)
    if conversation_id is not None:
        where += " AND o.conversation_id = :conversation_id"
        params["conversation_id"] = conversation_id
    if before is not None:
        where += " AND (o.opened_at, o.post_id) < (:before_at, :before_id)"
        params.update(before_at=before[0], before_id=before[1])
    return (
        "SELECT m.*, m.conversation_seq AS seq, m.at AS sorted_at"
        " FROM post_resolutions o JOIN posts m ON m.id = o.post_id"
        f" WHERE o.step = 1{where} AND {condition}"
        " AND (SELECT r.action FROM post_resolutions r WHERE r.post_id = o.post_id"
        f" AND {_visible('r.by_post_id', condition)} ORDER BY r.step DESC LIMIT 1) != 'resolve'"
        " ORDER BY o.opened_at DESC, o.post_id DESC LIMIT :limit",
        params,
    )


def _active_query(
    config: Any, reader: str, conversation_id: str | None, before: tuple[str, str] | None
) -> tuple[str, dict[str, Any]]:
    """The open list's SQL by activity: each readable tracked post with the latest step its reader can see.

    The inner query is the default list's, keeping the post behind that step in place of testing its action.
    The outer one drops the posts that step resolved and orders the rest by when it was taken. A step the
    reader cannot see is never chosen, so it changes no sort key, cursor or state.
    """
    condition, values = board_read.message_condition(config, reader)
    where, paged, params = "", "", dict(values)
    if conversation_id is not None:
        where = " AND o.conversation_id = :conversation_id"
        params["conversation_id"] = conversation_id
    if before is not None:
        paged = " AND (b.at, t.id) < (:before_at, :before_id)"
        params.update(before_at=before[0], before_id=before[1])
    return (
        "SELECT t.*, b.at AS sorted_at FROM ("
        "SELECT m.*, m.conversation_seq AS seq, (SELECT r.by_post_id FROM post_resolutions r"
        f" WHERE r.post_id = o.post_id AND {_visible('r.by_post_id', condition)}"
        " ORDER BY r.step DESC LIMIT 1) AS latest_by"
        " FROM post_resolutions o JOIN posts m ON m.id = o.post_id"
        f" WHERE o.step = 1{where} AND {condition}"
        ") t JOIN post_resolutions s ON s.by_post_id = t.latest_by JOIN posts b ON b.id = t.latest_by"
        f" WHERE s.action != 'resolve'{paged}"
        " ORDER BY b.at DESC, t.id DESC LIMIT :limit",
        params,
    )


def _readable(conn: Connection, config: Any, reader: str, conversation_id: str) -> bool:
    exists = conn.execute("SELECT 1 FROM conversations WHERE id = ?", (conversation_id,)).fetchone() is not None
    return exists and board_read.may_read_conversation(conn, config, reader, conversation_id)


def _listed(row: Row, state: dict[str, Any] | None) -> dict[str, Any]:
    """One open post, short enough to scan: where it is, who posted it, and the start of what it says."""
    text = row["text"]
    return {
        **attribution(row),
        "conversation_id": row["conversation_id"],
        "message_id": row["id"],
        "seq": row["seq"],
        "from_role": row["sender"],
        "at": row["at"],
        "text": text[:PREVIEW_CHARS],
        **({"truncated": True} if len(text) > PREVIEW_CHARS else {}),
        "resolution": state or {"state": "open"},
    }
