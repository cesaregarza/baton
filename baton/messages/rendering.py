"""Build message payloads and resolve reply parents according to the reader's access."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from baton import board_read
from baton.database import Connection, Row

from . import limits

type Shape = Callable[[Row, dict[str, Any] | None], dict[str, Any]]


def attribution(row: Row) -> dict[str, str]:
    """Persisted server-bound attribution, optional so legacy/fixed-role results keep their shape."""
    return (
        {"alias_id": row["alias_id"], "alias": row["alias"], "badge": "guest", "code": row["alias_code"]}
        if row["alias_id"]
        else {}
    )


def author_label(item: dict[str, Any]) -> str:
    if item.get("alias_id"):
        return f"guest · {item['alias']} · {item['code']}"
    return item.get("from_role") or "the host"


def reply_references(
    conn: Connection, reader: str, rows: list[Row], config: Any = None
) -> dict[tuple[str | None, str], dict[str, Any]]:
    """What `reader` may be told about each parent the rows answer, keyed by (conversation, parent id).

    A parent is resolved only when it is retained and the shared board predicate allows the reader to see
    it. Otherwise the reference keeps the id carried by the reply but gives `seq` as None, without revealing
    its text or author.

    A parent counts only within the conversation of the reply that names it, so this answers correctly
    on its own rather than on the strength of the check `conversations.send` makes.
    """
    answered = {(row["conversation_id"], row["reply_to"]) for row in rows if row["reply_to"]}
    if not answered:
        return {}
    places = ", ".join(f":parent_{index}" for index in range(len(answered)))
    condition, values = board_read.message_condition(config, reader)
    params = {**values, **{f"parent_{index}": parent for index, (_, parent) in enumerate(answered)}}
    visible = {
        (found["conversation_id"], found["id"]): found
        for found in conn.execute(
            f"SELECT m.id, m.conversation_id, m.conversation_seq, m.alias_id, m.alias, m.alias_code"
            f" FROM posts m WHERE m.id IN ({places}) AND ({condition})",
            params,
        )
    }
    return {
        key: {
            "message_id": key[1],
            "seq": visible[key]["conversation_seq"] if key in visible else None,
            **(attribution(visible[key]) if key in visible else {}),
        }
        for key in answered
    }


def shown_reference(reference: dict[str, Any] | None, carried_step: bool) -> dict[str, Any] | None:
    """The parent reference a reader is given. A post that opened, resolved or reopened a tracked post names
    no parent its reader cannot see. An ordinary reply keeps the reference with a null `seq`. A post that
    reviews or corrects its own parent is decided by `references.for_reader` instead."""
    return None if carried_step and reference is not None and reference["seq"] is None else reference


def as_dict(row: Row, reply_to: dict[str, Any] | None = None) -> dict[str, Any]:
    """A message as readers see it. `from_role` is the sender's credential role, or None for a host notice.

    `author_kind` is `human` or `agent`, recorded when the message was sent; None for a host notice.

    `reply_to` is the reader's view of the message this one answers, from `reply_references`; None means
    this message answers nothing, or that it is being shaped for no particular reader.
    """
    return {
        **attribution(row),
        "seq": row["seq"],
        "message_id": row["id"],
        "sender": row["sender"],
        "from_role": row["sender"],
        "author_kind": row["author_kind"],
        "conversation_id": row["conversation_id"],
        "job_id": row["job_id"],
        "text": row["text"],
        "relayed": json.loads(row["relayed"]) if row["relayed"] else None,
        "notice": json.loads(row["notice"]) if row["notice"] else None,
        "reply_to": reply_to,
        "attention": json.loads(row["attention"]) if row["attention"] else None,
        "needs_decision": bool(row["needs_decision"]),
        "at": row["at"],
    }


def as_page_for(
    conn: Connection,
    reader: str,
    rows: list[Row],
    shape: Shape = as_dict,
    config: Any = None,
    page_bytes: int | None = None,
    through_seq: int | None = None,
) -> list[dict[str, Any]]:
    """A page of messages as `reader` sees them, with each reply's parent resolved in one query.

    A tracked post, and a reply that resolved or reopened one, also carries `resolution`. Every other message
    has no such field, so it reads as it did before posts could be tracked. A post that carried a step names
    no parent its reader cannot see, and says nothing of a step on such a parent. An ordinary reply keeps the
    reference with a null `seq`, as it always has. `through_seq` is the fixed head of the read, when it has
    one, and no step taken after it is shown. A post that carried a step the board does not show its reader
    names no parent at all. That covers a mailbox copy read after its reader left the conversation, with or
    without a config, where an ordinary reply still keeps the parent it always had.

    A post sent with explicit references carries `references`: the kind, id and board seq of each target the
    reader can read, in one more query for the page. A link with an end the reader cannot read on the board is
    left out, and a post left with none has no such field. A post that references its own reply parent names no
    parent to a reader who is not shown that link, whatever the reply lookup found for the parent.

    A post that other posts review or correct carries `referenced_by`, from `references.incoming`: the latest
    source of each kind among the links whose two ends the reader can read on the board, in one more query
    for the page. With `through_seq` a source posted after that head is not used. A post with no such link
    has no such field.
    """
    from . import references as post_references  # lazily: both import this module
    from . import resolution

    references = reply_references(conn, reader, rows, config)
    tracked = resolution.for_reader(conn, reader, rows, config, through_seq)
    linked, unnamed = post_references.for_reader(conn, reader, rows, config)
    incoming = post_references.incoming(conn, reader, [row["id"] for row in rows], config, through_seq)

    def shaped(row: Row) -> dict[str, Any]:
        state = tracked.get(row["id"])
        reference = shown_reference(references.get((row["conversation_id"], row["reply_to"])), state is not None)
        # Its parent is a target the reader is not shown, or it carried a step the board does not show the
        # reader. Either way a copy of the parent in the reader's mailbox does not make it a parent here.
        if row["id"] in unnamed or state == {}:
            reference = None
        message = shape(row, reference)
        if row["id"] in linked:
            message = {**message, "references": linked[row["id"]]}
        if row["id"] in incoming:
            message = {**message, "referenced_by": incoming[row["id"]]}
        return {**message, "resolution": state} if state else message

    return as_page(rows, shaped, page_bytes)


def as_page(
    rows: list[Row], shape: Callable[[Row], dict[str, Any]] = as_dict, page_bytes: int | None = None
) -> list[dict[str, Any]]:
    """The leading rows that fit one page, shaped for their reader.

    A page is sized as MCP carries it, a structured copy and a text copy: twice the JSON of its messages. It
    ends at `page_bytes` when a caller sets a bound below the ceiling every page has. The first message always
    arrives, even when it alone is over the bound, so a reader can always page past it.
    """
    bound = limits.MAX_PAGE_BYTES if page_bytes is None else min(page_bytes, limits.MAX_PAGE_BYTES)
    page: list[dict[str, Any]] = []
    size = 0
    for row in rows:
        message = shape(row)
        size += 2 * len(json.dumps(message))
        if page and size > bound:
            break
        page.append(message)
    return page
