"""One authored post, independent of the mailboxes that receive it."""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field

from baton import events
from baton.database import Connection

from . import mailbox


def new_message_id() -> str:
    return f"msg_{uuid.uuid4().hex[:16]}"


@dataclass(frozen=True, kw_only=True)
class Post:
    """The shared content of a direct message, conversation post or host notice."""

    sender: str | None
    text: str
    message_id: str = field(default_factory=new_message_id)
    job_id: str | None = None
    author_kind: str | None = None
    identity: dict[str, str] | None = None
    relayed: list[dict[str, str]] | None = None
    notice: Mapping[str, str | int | None] | None = None
    reply_to: str | None = None
    attention: list[str] | None = None
    needs_decision: bool = False

    def deliver(
        self,
        conn: Connection,
        recipients: list[str],
        *,
        conversation_id: str | None = None,
        conversation_seq: int | None = None,
    ) -> dict[str, int]:
        """Persist once, then allocate inbox positions within the caller's admitted write transaction.

        A direct message has exactly one recipient. A board post may have none: it is kept on the board
        either way, and its readers are proven by membership, not by a mailbox copy.
        """
        if not conn.in_transaction:
            raise RuntimeError("delivery requires an open write transaction")
        if conversation_id is None and len(recipients) != 1:
            raise ValueError("a direct message needs exactly one recipient")
        identity = self.identity or {}
        conn.execute(
            "INSERT INTO posts (id, job_id, conversation_id, conversation_seq, sender, author_kind,"
            " text, relayed, notice, reply_to, attention, needs_decision, at, alias_id, alias, alias_code)"
            " VALUES (:id, :job_id, :conversation_id, :conversation_seq, :sender, :author_kind,"
            " :text, :relayed, :notice, :reply_to, :attention, :needs_decision, :at, :alias_id, :alias, :alias_code)",
            {
                "id": self.message_id,
                "job_id": self.job_id,
                "conversation_id": conversation_id,
                "conversation_seq": conversation_seq,
                "sender": self.sender,
                "author_kind": self.author_kind,
                "text": self.text,
                "relayed": json.dumps(self.relayed) if self.relayed else None,
                "notice": json.dumps(self.notice) if self.notice else None,
                "reply_to": self.reply_to,
                "attention": json.dumps(self.attention) if self.attention else None,
                "needs_decision": int(self.needs_decision),
                "at": events.now(),
                "alias_id": identity.get("alias_id"),
                "alias": identity.get("alias"),
                "alias_code": identity.get("code"),
            },
        )
        return {role: mailbox.deliver(conn, self, role) for role in recipients}
