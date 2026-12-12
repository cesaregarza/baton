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

    Direct messages always require sender or recipient. On the board a
    restricted reader also needs current membership. A delivery check must
    match the actual recipient, even if the reader has another delivery.
    """
    received = (
        "m.recipient = :reader"
        if delivery
        else "EXISTS (SELECT 1 FROM deliveries d WHERE d.post_id = m.id AND d.recipient = :reader)"
    )
    involved = f"(m.sender = :reader OR {received})"
    params = {"reader": role}
    if config is None:
        # Local history checks membership when opening the conversation.
        # An inbox without config can still show an already delivered parent.
        return involved, params
    if sees_all(config, role):
        return f"(m.conversation_id IS NOT NULL OR {involved})", params
    return (
        f"({involved} AND (m.conversation_id IS NULL OR EXISTS (SELECT 1 FROM participants p"
        " WHERE p.conversation_id = m.conversation_id AND p.role = :reader)))",
        params,
    )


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
