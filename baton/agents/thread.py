"""Thread access bound to the agent reading or changing it."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from baton.conversations import Conversation, queries, require_enabled
from baton.errors import InvalidRequest

if TYPE_CHECKING:
    from .agent import Agent


@dataclass(frozen=True)
class Thread:
    agent: Agent
    id: str

    def read(
        self,
        after_seq: int = 0,
        limit: int = 50,
        *,
        before_seq: int | None = None,
        through_seq: int | None = None,
        page_bytes: int | None = None,
    ) -> dict[str, Any]:
        """Read retained history visible to this agent without advancing its inbox.

        `through_seq` fixes an inclusive forward head, so a client can page the raw tail a graph or summary
        leaves uncovered without a later post moving the target. History authorizes first; only then is a
        ceiling above the current head refused, so a forged ceiling reveals nothing about a private thread.

        `page_bytes` is for the caller that serves this page to a client that holds less than a full page.
        Readers inside the host leave it unset and take full pages.
        """
        require_enabled(self.agent.config)
        conversation = Conversation(self.agent.connection, self.id)
        if through_seq is None:
            return conversation.history(
                self.agent.role,
                after_seq,
                limit,
                before_seq=before_seq,
                config=self.agent.config,
                page_bytes=page_bytes,
            )
        with self.agent.connection.snapshot():
            page = conversation.history(
                self.agent.role,
                after_seq,
                limit,
                before_seq=before_seq,
                config=self.agent.config,
                through_seq=through_seq,
                page_bytes=page_bytes,
            )
            head = queries._load(self.agent.connection, self.id)["last_seq"]
        if through_seq > head:
            raise InvalidRequest("through_seq cannot exceed the conversation head")
        return page

    def read_context(
        self,
        *,
        producer: str | None = None,
        limit: int = 50,
        after_seq: int | None = None,
        through_seq: int | None = None,
    ) -> dict[str, Any]:
        """Open with an authorized cumulative summary and raw tail, or continue that fixed tail."""
        from baton.conversations.context import read_context

        return read_context(
            self.agent.connection,
            self.agent.config,
            self.agent.role,
            self.id,
            producer=producer,
            limit=limit,
            after_seq=after_seq,
            through_seq=through_seq,
        )

    def send(
        self,
        text: str,
        *,
        job_id: str | None = None,
        relayed: Any = None,
        reply_to: str | None = None,
        attention: Any = None,
        needs_decision: bool = False,
        request_id: str | None = None,
        identity: dict[str, str] | None = None,
        resolution: Any = None,
        references: Any = None,
        resolution_seen: Any = None,
    ) -> dict[str, Any]:
        return self.agent.send(
            text,
            conversation_id=self.id,
            job_id=job_id,
            relayed=relayed,
            reply_to=reply_to,
            attention=attention,
            needs_decision=needs_decision,
            request_id=request_id,
            identity=identity,
            resolution=resolution,
            references=references,
            resolution_seen=resolution_seen,
        )

    def open_posts(
        self, *, limit: int = 20, before: tuple[str, str] | None = None, order: str = "opened"
    ) -> dict[str, Any]:
        """This thread's open posts as the agent may read them, newest first."""
        return self.agent.open_posts(conversation_id=self.id, limit=limit, before=before, order=order)

    def add_participant(self, role: str) -> dict[str, Any]:
        return Conversation(self.agent.connection, self.id).add(self.agent.config, role, actor=self.agent.role)

    def remove_participant(self, role: str) -> dict[str, Any]:
        return Conversation(self.agent.connection, self.id).remove(self.agent.config, role, actor=self.agent.role)

    def set_topic(
        self,
        topic: str | None,
        *,
        identity: dict[str, str] | None = None,
        seen: dict[str, Any] | None = None,
        grant_key: str | None = None,
    ) -> dict[str, Any]:
        return Conversation(self.agent.connection, self.id).set_topic(
            self.agent.config, topic, actor=self.agent.role, identity=identity, seen=seen, grant_key=grant_key
        )
