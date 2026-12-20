"""The shared visibility rule for retained board conversations and their messages."""

from __future__ import annotations

from typing import Any

from baton.agents.permissions import Capability, Permissions
from baton.config import Config
from baton.database import Connection


def sees_all(config: Config, role: str) -> bool:
    """Whether the configured principal may read every board conversation."""
    return Permissions.for_role(config, role).allows(Capability.VIEW_ALL_CONVERSATIONS)


def message_condition(config: Config | None, role: str, *, delivery: bool = False) -> tuple[str, dict[str, Any]]:
    """Visibility for a post `m`, or for one specific inbox delivery of that post.

    Direct messages always require sender or recipient. A board post is
    also readable by a role that was a member when it was posted, whether or
    not it went into that role's mailbox; a restricted reader also needs
    current membership. A delivery check must match the actual recipient,
    even if the reader has another delivery.
    """
    if delivery:
        received = "m.recipient = :reader"
    else:
        received = (
            "EXISTS (SELECT 1 FROM deliveries d WHERE d.post_id = m.id AND d.recipient = :reader)"
            f" OR ({_MEMBER_WHEN_POSTED} AND {_MEMBER_NOW})"
        )
    involved = f"(m.sender = :reader OR {received})"
    params = {"reader": role}
    if config is None:
        # Local history checks membership when opening the conversation.
        # An inbox without config can still show an already delivered parent.
        return involved, params
    if sees_all(config, role):
        return f"(m.conversation_id IS NOT NULL OR {involved})", params
    return f"({involved} AND (m.conversation_id IS NULL OR {_MEMBER_NOW}))", params


def board_condition(config: Config | None, role: str) -> tuple[str, dict[str, Any]]:
    """Visibility for a post `m` as board evidence: either end of an explicit reference, and a tracked post
    or the reply that resolved or reopened it.

    The same rule as `message_condition` with a config. Without one the caller's role flags are unknown, so a
    retained mailbox copy is not enough and the reader must also be a current member. A participant reading
    history without a config is one, so it keeps what it could read.
    """
    condition, params = message_condition(config, role)
    return (condition if config is not None else f"({condition} AND {_MEMBER_NOW})"), params


# The reader's membership covered the post's board position: no mailbox copy is needed to read it.
_MEMBER_WHEN_POSTED = (
    "EXISTS (SELECT 1 FROM memberships s WHERE s.conversation_id = m.conversation_id AND s.role = :reader"
    " AND s.from_seq <= m.conversation_seq AND (s.through_seq IS NULL OR m.conversation_seq <= s.through_seq))"
)
_MEMBER_NOW = "EXISTS (SELECT 1 FROM participants p WHERE p.conversation_id = m.conversation_id AND p.role = :reader)"


def may_read_conversation(conn: Connection, config: Config, role: str, conversation_id: str) -> bool:
    """Apply the conversation-level part of the same rule before reading history."""
    if sees_all(config, role):
        return True
    return (
        conn.execute(
            "SELECT 1 FROM participants WHERE conversation_id = ? AND role = ?", (conversation_id, role)
        ).fetchone()
        is not None
    )
