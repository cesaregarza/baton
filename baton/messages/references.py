"""Explicit links from one board post to the posts it reviews or corrects.

A conversation post sent with `references=[{"kind": "review", "message_id": "msg_..."}]` names other posts of
the same conversation. Each link is one row in `post_references`, written in the transaction that stores the
post and never edited afterwards. Nothing is read out of a post's text, and no existing post gains a link.

A link is separate from where a post sits and from any state. `reply_to` still says which message the post
answers, so one post can answer A while it reviews B and C. A link opens, resolves and reopens nothing, grants
no approval, role or access, and adds no delivery and no wake.

A reader is told of a link only while it can read both ends. The source lists its links to visible targets,
and `list_references` finds the visible sources from a target, even one that has no replies. A read also puts
`referenced_by` on a target: the latest visible source of each kind, from `incoming`. A link with a hidden
end is not shown, counted or hinted at.
"""

from __future__ import annotations

from typing import Any

from baton import board_read
from baton.database import Connection, Row
from baton.errors import InvalidRequest, UnknownMessage

from .rendering import as_page, attribution

REVIEW, CORRECTION = "review", "correction"
KINDS = (REVIEW, CORRECTION)
# The most posts one send may name, the longest id it may carry, and the most sources one list call returns.
MAX_REFERENCES = 8
MAX_ID_CHARS = 100
MAX_REFERENCES_LISTED = 50
# The largest board position SQLite can hold, so a cursor past it is refused instead of failing in the driver.
MAX_SEQ = 2**63 - 1
_FIELDS = {"kind", "message_id"}


def check(references: Any) -> list[dict[str, str]] | None:
    """The validated targets of a conversation send in the order given, or None for an ordinary post."""
    if references is None:
        return None
    if not isinstance(references, list) or not 1 <= len(references) <= MAX_REFERENCES:
        raise InvalidRequest(f"references must be a list of 1-{MAX_REFERENCES} targets, or be left out")
    checked = []
    for item in references:
        if not isinstance(item, dict) or set(item) != _FIELDS:
            raise InvalidRequest("each references entry carries exactly kind and message_id")
        kind, target = item["kind"], item["message_id"]
        if not isinstance(kind, str) or kind not in KINDS:
            raise InvalidRequest(f"each references kind must be one of {', '.join(KINDS)}")
        if not isinstance(target, str) or not 1 <= len(target) <= MAX_ID_CHARS:
            raise InvalidRequest("each references message_id must be the message_id of a post")
        checked.append({"kind": kind, "message_id": target})
    if len({item["message_id"] for item in checked}) != len(checked):
        raise InvalidRequest("references names a post more than once. Name each post once, with one kind")
    return checked


def admit(
    conn: Connection, config: Any, conversation_id: str, sender: str, references: list[dict[str, str]] | None
) -> None:
    """Refuse the send unless every target is a post of this conversation that the sender can read now.

    A post that does not exist, one the sender cannot see, a direct message and a post of another conversation
    all get the same refusal, which does not say which target failed or why.
    """
    if not references:
        return
    condition, values = board_read.message_condition(config, sender)
    targets = {f"target_{index}": item["message_id"] for index, item in enumerate(references)}
    seen = conn.execute(
        "SELECT m.id FROM posts m WHERE m.conversation_id = :conversation_id"
        f" AND m.id IN ({', '.join(':' + name for name in targets)}) AND {condition}",
        {**values, **targets, "conversation_id": conversation_id},
    ).fetchall()
    if len(seen) != len(references):
        raise InvalidRequest(
            f"each references message_id must be a message in {conversation_id} that you can see. This host "
            "has no such message for you at one or more of them, and nothing was stored"
        )


def record(conn: Connection, references: list[dict[str, str]] | None, message_id: str) -> list[dict[str, str]] | None:
    """Store the links the stored post `message_id` carries and return them for its receipt.

    Nothing is written for an ordinary post. Each row copies its post's board position, which never changes,
    so the list from a target is read in conversation order from one index.
    """
    if not references:
        return None
    for position, item in enumerate(references):
        conn.execute(
            "INSERT INTO post_references (source_post_id, position, kind, target_post_id, source_seq)"
            " SELECT id, ?, ?, ?, conversation_seq FROM posts WHERE id = ?",
            (position, item["kind"], item["message_id"], message_id),
        )
    return references


def carried(conn: Connection, message_id: str) -> list[dict[str, str]] | None:
    """The links a stored post carried, in the order sent, for a send's replay. None for an ordinary post."""
    rows = conn.execute(
        "SELECT kind, target_post_id FROM post_references WHERE source_post_id = ? ORDER BY position", (message_id,)
    ).fetchall()
    return [{"kind": row["kind"], "message_id": row["target_post_id"]} for row in rows] or None


def for_reader(
    conn: Connection, reader: str, rows: list[Row], config: Any = None
) -> tuple[dict[str, list[dict[str, Any]]], set[str]]:
    """The links `reader` is shown on each of these posts, keyed by the source's message id, in one query.

    Each link gives its `kind` and the target's `message_id` and board `seq`. A link is listed only when the
    board lets the reader read both the source and the target now. A post with no such link is absent, so it
    reads as it always has. A target always precedes its source, so a read at a fixed head needs no cut.

    The second value is the ids of the posts that must name no reply parent to this reader: those whose
    parent is also one of their targets, where the reader is not shown that link. Every read drops the parent
    of such a post outright, whatever else it knows about the parent, so a target is never named as a parent
    when it is not shown as a target. That covers a target that is hidden, one held only as a mailbox copy
    and one that is no longer stored.
    """
    parents = {row["id"]: row["reply_to"] for row in rows if row["conversation_id"] is not None}
    if not parents:
        return {}, set()
    condition, values = board_read.board_condition(config, reader)
    sources = {f"source_{index}": post_id for index, post_id in enumerate(sorted(parents))}
    # `m` is the target here, and the source inside the EXISTS, since the condition is written for `m`. The
    # join is a left one, so a link whose target is gone still comes back, as one the reader is not shown.
    links = conn.execute(
        f"SELECT r.source_post_id, r.kind, r.target_post_id, m.conversation_seq, ({condition}"
        f" AND EXISTS (SELECT 1 FROM posts m WHERE m.id = r.source_post_id AND {condition})) AS seen"
        " FROM post_references r LEFT JOIN posts m ON m.id = r.target_post_id"
        f" WHERE r.source_post_id IN ({', '.join(':' + name for name in sources)})"
        " ORDER BY r.source_post_id, r.position",
        {**values, **sources},
    ).fetchall()
    shown: dict[str, list[dict[str, Any]]] = {}
    unnamed: set[str] = set()
    for link in links:
        source, target = link["source_post_id"], link["target_post_id"]
        if link["seen"]:
            shown.setdefault(source, []).append(
                {"kind": link["kind"], "message_id": target, "seq": link["conversation_seq"]}
            )
        elif parents[source] == target:
            unnamed.add(source)
    return shown, unnamed


def incoming(
    conn: Connection, reader: str, post_ids: list[str], config: Any = None, through_seq: int | None = None
) -> dict[str, list[dict[str, Any]]]:
    """The latest post of each kind that reviews or corrects each of these posts, keyed by the target's id.

    This is the short signal a read puts on a target as `referenced_by`, so a reader who finds the post learns
    that it was reviewed or corrected without asking. Each entry gives the `kind` and the source's
    `message_id` and board `seq`, a review before a correction. That is enough for `get_message`, and
    `list_references` pages through every source. A post with no entry is absent.

    A link counts only while the board lets the reader read both of its ends, by the rule `for_reader` uses,
    so a hidden source changes nothing here. There is no count. With `through_seq` only sources at or before
    that board position count, so a read at a fixed head keeps what the head had.

    One query serves the whole page. For each target and kind it seeks the newest source of that kind on the
    `post_references_by_kind` index and stops at the first visible one. A kind the target has no link of ends
    at once, so a post with many reviews and no correction costs what a post with one review costs.
    """
    ids = sorted({post_id for post_id in post_ids if post_id})
    if not ids:
        return {}
    condition, values = board_read.board_condition(config, reader)
    sql = _incoming_query(condition, len(ids))
    params = {**values, "through_seq": MAX_SEQ if through_seq is None else through_seq}
    shown: dict[str, list[dict[str, Any]]] = {}
    for found in conn.execute(sql, {**params, **{f"target_{index}": one for index, one in enumerate(ids)}}):
        shown.setdefault(found["target"], []).append(
            {"kind": found["kind"], "message_id": found["source_post_id"], "seq": found["source_seq"]}
        )
    for links in shown.values():
        links.sort(key=lambda link: KINDS.index(link["kind"]))
    return shown


def _incoming_query(condition: str, targets: int) -> str:
    """The signal's SQL. `t` is each of the page's posts that the reader can read on the board. `latest` is the
    position of its newest visible source of one kind. Target, kind and position are the leading columns of
    `post_references_by_kind`, so that is one seek that passes over no link of the other kind. The join reads
    those one or two links by primary key. `m` is the alias the condition is written for."""
    places = ", ".join(f":target_{index}" for index in range(targets))

    def latest(kind: str) -> str:
        return (
            "(SELECT v.source_seq FROM post_references v JOIN posts m ON m.id = v.source_post_id"
            f" WHERE v.target_post_id = t.id AND v.source_seq <= :through_seq AND v.kind = '{kind}'"
            f" AND {condition} ORDER BY v.source_seq DESC LIMIT 1)"
        )

    return (
        "SELECT t.id AS target, r.kind, r.source_post_id, r.source_seq"
        " FROM posts t JOIN post_references r ON r.target_post_id = t.id"
        f" AND r.source_seq IN ({latest(REVIEW)}, {latest(CORRECTION)})"
        f" WHERE t.id IN ({places}) AND EXISTS (SELECT 1 FROM posts m WHERE m.id = t.id AND {condition})"
    )


def list_references(
    conn: Connection,
    config: Any,
    reader: str,
    message_id: Any,
    *,
    limit: int = 20,
    after_seq: int = 0,
    page_bytes: int | None = None,
) -> dict[str, Any]:
    """The posts `reader` may read that review or correct the board post `message_id`, oldest first.

    It walks one index from the target in conversation order and reads only the sources. Each entry names its
    kind and the source's id, position, author and time, which is enough for `get_message`. One call returns at
    most `limit` entries, and fewer when `page_bytes` ends the page sooner, as a history page ends. The first
    entry always arrives. `next_seq` is the last listed position when another visible source follows, to pass
    back as `after_seq`, and None otherwise. A target the reader cannot read, a direct message and an unknown
    id give the same refusal. A source the reader cannot read is skipped without a trace.
    """
    if type(limit) is not int or not 1 <= limit <= MAX_REFERENCES_LISTED:
        raise InvalidRequest(f"limit must be 1-{MAX_REFERENCES_LISTED}")
    if type(after_seq) is not int or not 0 <= after_seq <= MAX_SEQ:
        raise InvalidRequest(f"after_seq must be 0-{MAX_SEQ}")
    if not isinstance(message_id, str) or not 1 <= len(message_id) <= MAX_ID_CHARS:
        raise InvalidRequest("message_id must be the message_id of a conversation post")
    condition, values = board_read.board_condition(config, reader)
    with conn.snapshot():
        target = conn.execute(
            "SELECT m.conversation_id, m.conversation_seq FROM posts m"
            f" WHERE m.id = :target AND m.conversation_id IS NOT NULL AND {condition}",
            {**values, "target": message_id},
        ).fetchone()
        if target is None:
            raise UnknownMessage(f"there is no conversation post {message_id} that you can read")
        sql, params = _sources_query(config, reader)
        rows = conn.execute(sql, {**params, "target": message_id, "after_seq": after_seq, "limit": limit + 1})
        rows = rows.fetchall()
    page = as_page(rows[:limit], _listed, page_bytes)
    return {
        "message_id": message_id,
        "conversation_id": target["conversation_id"],
        "seq": target["conversation_seq"],
        "references": page,
        "next_seq": page[-1]["seq"] if len(page) < len(rows) else None,
    }


def _sources_query(config: Any, reader: str) -> tuple[str, dict[str, Any]]:
    """The list's SQL: a target's links `r` in primary key order, each joined to its source `m` by its id."""
    condition, values = board_read.board_condition(config, reader)
    return (
        "SELECT r.kind, m.id, m.conversation_seq, m.sender, m.alias_id, m.alias, m.alias_code, m.at"
        " FROM post_references r JOIN posts m ON m.id = r.source_post_id"
        f" WHERE r.target_post_id = :target AND r.source_seq > :after_seq AND {condition}"
        " ORDER BY r.source_seq LIMIT :limit",
        values,
    )


def _listed(row: Row) -> dict[str, Any]:
    """One source, short enough to scan: its kind, where it is, who posted it and when."""
    return {
        **attribution(row),
        "kind": row["kind"],
        "message_id": row["id"],
        "seq": row["conversation_seq"],
        "from_role": row["sender"],
        "at": row["at"],
    }
