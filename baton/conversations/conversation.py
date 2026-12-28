"""Behavior-owning object for one group conversation.

This object owns thread operations. Access, delivery, retention and collection
queries live in sibling modules with those names.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from contextlib import nullcontext
from typing import Any

from baton import board_read, changes, events, messages, topics
from baton.agents.permissions import Capability, Permissions
from baton.config import Config, Conversations
from baton.conversations import access, delivery, queries, retention
from baton.database import Connection
from baton.errors import (
    ConversationRateLimited,
    Forbidden,
    InvalidRequest,
    NotAParticipant,
)
from baton.messages import inspections as post_inspections
from baton.messages import limits as message_limits
from baton.messages import references as post_references
from baton.messages import resolution as post_resolution
from baton.topics.paths import check_topic


def _check_fresh_send(conn: Connection, job_id: str | None, before_send: Callable[[Connection], bool] | None) -> None:
    """Final checks under the writer lock, before even a rate-limit escalation."""
    if job_id is not None:
        from baton import jobs  # lazily: jobs imports messages, which this module imports

        jobs.require_exists(conn, job_id)
    if before_send is not None and before_send(conn) is not True:
        raise Forbidden("the host declined this send")


def _carried(step: dict[str, str] | None, links: list[dict[str, str]] | None) -> dict[str, Any]:
    """What a send's receipt names beyond the post: its resolution step and its references, each only if stored."""
    return {**({"resolution": step} if step else {}), **({"references": links} if links else {})}


def _record_carried(
    conn: Connection,
    place: tuple[str | None, int] | None,
    action: str | None,
    seen: str | None,
    links: list[dict[str, str]] | None,
    message_id: str,
) -> dict[str, Any]:
    """Store the step and the references the stored post `message_id` carries, in the send's transaction.

    Returns what the receipt names of them. A resolve also notes when it closed an inspected round.
    """
    carried = _carried(
        post_resolution.conditional(post_resolution.record(conn, place, action, message_id), seen),
        post_references.record(conn, links, message_id),
    )
    if action == post_resolution.RESOLVE:  # the step is stored, and this only notes when
        post_inspections.mark_closed(conn, message_id)
    return carried


def _membership_write(conn: Connection, joining: bool):
    """Registration owns the outer write so a refused membership cannot consume a place."""
    if not joining:
        return conn.transaction()
    if not conn.in_transaction:
        raise RuntimeError("joining a membership write requires an existing transaction")
    return nullcontext()


class Conversation:
    """Operations and history for one conversation, bound to a live connection."""

    def __init__(self, connection: Connection, id: str) -> None:
        self.connection = connection
        self.id = id

    def set_topic(
        self,
        config: Config,
        topic: Any,
        *,
        actor: str,
        identity: dict[str, str] | None = None,
        seen: dict[str, Any] | None = None,
        grant_key: str | None = None,
    ) -> dict[str, Any]:
        """Set, rename or clear a conversation's topic. `None` clears it; the conversation's id never changes.

        A core role needs the permission to manage participants, and membership of this conversation: a label on
        a conversation is the conversation's own business. A guest holding `grant_key` needs neither: it may move a
        thread whose topic and destination its grant covers, and the thread's participants are told. A move that
        changes the topic is recorded in the topic history; one that changes nothing is not.
        """
        conn = self.connection
        conversation_id = self.id
        access.require_enabled(config)
        if grant_key is None:
            Permissions.for_role(config, actor).require(
                Capability.MANAGE_PARTICIPANTS,
                f"{actor} may not change a conversation's topic (roles.{actor}.can_manage_participants)",
            )
        topic = check_topic(topic)
        with conn.transaction():
            before = queries._load(conn, conversation_id)["topic"]
            grant = access._authorize_move(conn, actor, conversation_id, before, topic, identity, grant_key)
            grant_id = None if grant is None else grant["id"]
            if topic is not None:
                # A topic is a container now, so a conversation cannot be filed somewhere that isn't one.
                # Clearing it to None stays allowed, and moving a thread never changes its participants.
                topics.record_seen(seen, topic, topics.require_exists(conn, topic), grant_id=grant_id)
            if topic != before:
                conn.execute("UPDATE conversations SET topic = ? WHERE id = ?", (topic, conversation_id))
                who = topics.history_actor(actor, identity)
                topics.record_move(
                    conn, conversation_id=conversation_id, actor=who, before=before, after=topic, grant_id=grant_id
                )
                if grant is not None:
                    delivery._tell_of_move(conn, config, conversation_id, grant, identity or {}, who, before, topic)
        return {"conversation_id": conversation_id, "topic": topic, "changed": topic != before}

    @staticmethod
    def create(
        conn: Connection,
        config: Config,
        *,
        actor: str,
        title: str,
        participants: list[str] | None = None,
        topic: Any = None,
        request_id: str | None = None,
        identity: dict[str, str] | None = None,
        seen: dict[str, Any] | None = None,
        joining: bool = False,
    ) -> dict[str, Any]:
        """Open a conversation. A retry with the same request_id replays rather than opening a second one.

        A role names its own `participants`, which must include it. A guest instead presents an alias
        binding, which the guard resolves into `identity`, and names a topic: the thread goes to that
        topic's members, so a guest decides what to start and the topic decides who hears it. The guest
        path is the only one that takes an identity, and `actor` is already the effective role, so an
        enrolled alias mapped to a role comes through here as that role and takes the role's path.
        """
        settings = access.require_enabled(config)
        guest = actor == "guest"
        if guest:
            access._admit_guest_thread(config, identity)
        else:
            Permissions.for_role(config, actor).require(
                Capability.CREATE_CONVERSATIONS,
                f"{actor} may not create conversations (roles.{actor}.can_create_conversations)",
            )
        request_id = request_id or messages.new_request_id()
        if not 1 <= len(request_id) <= 200 or not 1 <= len(title) <= queries.MAX_TITLE:
            raise InvalidRequest(f"request_id is 1-200 characters and title 1-{queries.MAX_TITLE}")
        topic = check_topic(topic)
        if guest:
            if participants:
                raise InvalidRequest("a guest does not name participants: the topic's members receive its thread")
            if topic is None:
                raise InvalidRequest("a guest's thread needs a topic to go in; list_topics shows them")
        # The guest digest is deliberately alias-and-topic only: members are derived and may change, and a
        # replay has to match after a member edit or a rename.
        digest = events.request_digest(
            "create_conversation",
            {
                "actor": actor,
                "title": title,
                **({"topic": topic} if topic else {}),
                **(
                    {"alias_id": identity["alias_id"]}
                    if guest and identity is not None
                    else {"participants": sorted(access._check_roles(config, participants))}
                ),
            },
        )
        return Conversation._create_transaction(
            conn,
            config,
            settings,
            actor,
            title,
            participants,
            topic,
            request_id,
            identity,
            seen,
            guest,
            digest,
            joining,
        )

    @staticmethod
    def _create_transaction(
        conn: Connection,
        config: Config,
        settings: Conversations,
        actor: str,
        title: str,
        participants: list[str] | None,
        topic: str | None,
        request_id: str,
        identity: dict[str, str] | None,
        seen: dict[str, Any] | None,
        guest: bool,
        digest: str,
        joining: bool,
    ) -> dict[str, Any]:
        refusal = None
        with _membership_write(conn, joining):
            existing = events.replayed(conn, "conversations", request_id, digest)
            if existing is not None:
                topics.note_replay(conn, seen, topic, existing["topic"])
                return {**queries._summary(conn, existing), "request_id": request_id, "created": False}
            topics.note_path(conn, seen, topic)
            if guest:
                assert topic is not None and identity is not None  # Validated before this transaction.
                roles = topics.members_for_thread(conn, config, topic)
                # Returned rather than raised: when the guest-wide cap is full this also stores the alert,
                # which has to commit with the refusal rather than be rolled back by it.
                refusal = delivery._thread_cap_refusal(conn, config, identity)
            else:
                roles = access._check_roles(config, participants)
                if not queries.MIN_PARTICIPANTS <= len(roles) <= settings.max_participants:
                    raise InvalidRequest(
                        f"a conversation has {queries.MIN_PARTICIPANTS}-{settings.max_participants} participants"
                    )
                if actor not in roles:
                    raise InvalidRequest(f"the creator, {actor}, must be one of the participants")
                if topic is not None:
                    topics.require_exists(conn, topic)
            if refusal is None:
                conversation_id = f"conv_{uuid.uuid4().hex[:16]}"
                stamp = events.now()
                conn.execute(
                    "INSERT INTO conversations (id, request_id, request_digest, title, created_by,"
                    " created_at, topic, created_by_alias_id, created_by_alias, created_by_alias_code)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        conversation_id,
                        request_id,
                        digest,
                        title,
                        actor,
                        stamp,
                        topic,
                        *(
                            (identity["alias_id"], identity["alias"], identity["code"])
                            if guest and identity is not None
                            else (None, None, None)
                        ),
                    ),
                )
                conn.executemany(
                    "INSERT INTO participants (conversation_id, role, added_at) VALUES (?, ?, ?)",
                    [(conversation_id, role, stamp) for role in roles],
                )
                for role in roles:
                    delivery.join(conn, conversation_id, role, 1)
                summary = queries._summary(conn, queries._load(conn, conversation_id))
        if refusal is not None:
            raise refusal
        return {**summary, "request_id": request_id, "created": True}

    def add(self, config: Config, participant: str, *, actor: str, joining: bool = False) -> dict[str, Any]:
        """Add a participant, with a host notice every participant can read, the new one included.

        It reads from that notice on. Adding a present one changes nothing.
        """
        conn = self.connection
        conversation_id = self.id
        settings = access._may_manage(config, actor, participant)
        with _membership_write(conn, joining):
            conversation = queries._load(conn, conversation_id)
            current = queries._participants(conn, conversation_id)
            if participant not in current:
                if len(current) >= settings.max_participants:
                    raise InvalidRequest(
                        f"{conversation_id} already has the most participants allowed, {settings.max_participants}"
                    )
                conn.execute(
                    "INSERT INTO participants (conversation_id, role, added_at) VALUES (?, ?, ?)",
                    (conversation_id, participant, events.now()),
                )
                # It reads from the notice of its own addition on, never what was said before it came back.
                delivery.join(conn, conversation_id, participant, conversation["last_seq"] + 1)
                changes.record(conn, conversation_id, "participant_added", role=participant)
                delivery._fan_out(
                    conn,
                    config,
                    conversation_id,
                    [*current, participant],
                    messages.Post(
                        sender=None,
                        text=f"{actor} added {participant}",
                        notice={"event": "participant_added", "participant": participant, "by": actor},
                    ),
                )
            participants = queries._participants(conn, conversation_id)
        return {"conversation_id": conversation_id, "participants": participants, "changed": participant not in current}

    def remove(self, config: Config, participant: str, *, actor: str) -> dict[str, Any]:
        """Remove a participant and tell the ones who remain; it receives and reads nothing from then on."""
        conn = self.connection
        conversation_id = self.id
        access._may_manage(config, actor, participant, allow_guest=True)
        with conn.transaction():
            conversation = queries._load(conn, conversation_id)
            current = queries._participants(conn, conversation_id)
            if participant in current:
                if len(current) <= queries.MIN_PARTICIPANTS:
                    raise InvalidRequest(f"a conversation keeps at least {queries.MIN_PARTICIPANTS} participants")
                conn.execute(
                    "DELETE FROM participants WHERE conversation_id = ? AND role = ?", (conversation_id, participant)
                )
                delivery.leave(conn, conversation_id, participant, conversation["last_seq"])
                changes.record(conn, conversation_id, "participant_removed", role=participant)
                delivery._fan_out(
                    conn,
                    config,
                    conversation_id,
                    [role for role in current if role != participant],
                    messages.Post(
                        sender=None,
                        text=f"{actor} removed {participant}",
                        notice={"event": "participant_removed", "participant": participant, "by": actor},
                    ),
                )
            participants = queries._participants(conn, conversation_id)
        return {"conversation_id": conversation_id, "participants": participants, "changed": participant in current}

    def send(
        self,
        config: Config,
        *,
        sender: str,
        text: str,
        relayed: Any = None,
        request_id: str | None = None,
        job_id: str | None = None,
        reply_to: str | None = None,
        attention: Any = None,
        needs_decision: bool = False,
        identity: dict[str, str] | None = None,
        resolution: Any = None,
        references: Any = None,
        resolution_seen: Any = None,
        before_send: Callable[[Connection], bool] | None = None,
    ) -> dict[str, Any]:
        """Post to the board for every participant at once; `seqs` gives each mailbox delivery's seq. A retry replays.

        Every participant can read the post in history. Which of them also receive it in their mailbox is
        `delivery.delivers_to`: a persistent agent only when `attention` names it, so `seqs` may be empty
        while the post is still stored. `reply_to` is the message_id of a message in this conversation that
        the sender can see. `attention` names the participants it asks to look, and `needs_decision` asks
        the conversation for one; both only draw attention. Which delivery wakes a recipient is
        `Config.conversation_wakes`.

        `resolution` is `open` to track this post as open, or `resolve` or `reopen` to move the tracked post
        that `reply_to` names. The step is stored with the post or not at all, and the receipt names it. It
        adds no delivery and no wake. Left out, the post changes no post's state, whatever it answers.
        `resolution_seen` makes a resolve or reopen conditional. It names the post behind the latest step the
        sender saw, and the send is refused whole unless that is still the latest step. The receipt repeats it.

        `references` is a short list of `{"kind", "message_id"}` naming posts of this conversation that the
        sender can read and that this post reviews or corrects. The links are stored with the post or not at
        all, and the receipt names them. They are independent of `reply_to` and of `resolution`, and add no
        delivery, wake, access or approval.

        Trusted local code may supply a synchronous, read-only `before_send(conn)` check. It runs for a
        fresh request under the writer lock and must return `True`. Exceptions abort the send and propagate.
        The check is outside the request digest. An authorized replay skips it.

        A failed authorization or an hourly conversation limit refuses the whole send.
        Hitting the limit wakes the escalation role at most once an hour.
        """
        conn, conversation_id = self.connection, self.id
        settings = access.require_enabled(config)
        guest = sender == "guest"
        if guest and (identity is None or job_id is not None or needs_decision):
            raise Forbidden("guest posting requires alias continuity and cannot carry jobs or decisions")
        request_id = request_id or messages.new_request_id()
        created_at = messages.request_time(request_id)
        relayed = messages.check(text, relayed)
        attention = access._check_attention(config, attention)
        action, seen = post_resolution.check_step(resolution, reply_to, resolution_seen)
        links = post_references.check(references)
        digest = events.request_digest(
            "send",
            {
                "sender": sender,
                "conversation_id": conversation_id,
                "text": text,
                **({"alias_id": identity["alias_id"]} if guest and identity is not None else {}),
                "job_id": job_id,
                **({"relayed": relayed} if relayed else {}),
                **({"reply_to": reply_to} if reply_to else {}),
                **({"attention": attention} if attention else {}),
                **({"needs_decision": True} if needs_decision else {}),
                # Present only when given, like the fields above, so a send from before this field keeps its digest.
                **({"resolution": action} if action else {}),
                **({"references": links} if links else {}),
                # A condition is in the digest whenever one was given. `check_step` lets through only None
                # or a message ID, and `swarm.receipts.send_digest` keeps the same rule on the seat's side.
                **({} if seen is None else {"resolution_seen": seen}),
            },
        )
        with conn.transaction():
            # Current authorization first, so a retry never returns a cached result to a sender who lost it.
            conversation = queries._load(conn, conversation_id)
            participants = queries._participants(conn, conversation_id)
            if guest and not board_read.may_read_conversation(conn, config, sender, conversation_id):
                raise Forbidden("guest may post only to a readable board conversation")
            if not guest and sender not in participants:
                raise NotAParticipant(f"{sender} is not in {conversation_id}")
            # Before the replay too: a retry's receipt names its targets, so the sender must still read them all.
            post_references.admit(conn, config, conversation_id, sender, links)
            existing = events.replayed(conn, "message_requests", request_id, digest)
            if existing is not None:
                # A replay answers from what the first send stored, whatever state the tracked post is in now.
                # The digest matched, so a condition on this request is the one the first send was taken under.
                return {
                    "message_id": existing["message_id"],
                    "conversation_id": conversation_id,
                    "seqs": json.loads(existing["seqs"]),
                    "request_id": request_id,
                    "created": False,
                    **_carried(
                        post_resolution.conditional(post_resolution.carried(conn, existing["message_id"]), seen),
                        post_references.carried(conn, existing["message_id"]),
                    ),
                }
            recipients = [role for role in participants if role not in (sender, "guest")]
            if not recipients:
                raise InvalidRequest("conversation has no eligible delivery recipients; no message was stored")
            outside = [role for role in attention or () if role not in participants]
            if outside:
                raise NotAParticipant(
                    f"attention names {outside[0]}, which is not in {conversation_id}; naming a "
                    "role never adds it to a conversation"
                )
            access._check_reply_to(conn, config, conversation_id, sender, reply_to)
            # Checked under this transaction's write lock, so two replies cannot both take the same step.
            place = post_resolution.admit(conn, config, conversation_id, sender, action, reply_to, seen)
            _check_fresh_send(conn, job_id, before_send)
            limited = delivery._sent_within_window(conn, conversation_id) >= settings.max_messages_per_hour
            if limited and not guest:
                delivery._escalate(conn, settings, conversation, sender)
            if not limited:
                post = messages.Post(
                    sender=sender,
                    text=text,
                    relayed=relayed,
                    job_id=job_id,
                    author_kind="agent" if guest else Permissions.for_role(config, sender).author_kind,
                    reply_to=reply_to,
                    attention=attention,
                    needs_decision=needs_decision,
                    identity=identity if guest else None,
                )
                seqs = delivery._fan_out(conn, config, conversation_id, recipients, post)
                message_id = post.message_id
                carried = _record_carried(conn, place, action, seen, links, message_id)
                conn.execute(
                    "INSERT INTO message_requests (request_id, request_digest, message_id, seqs, created_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (request_id, digest, message_id, json.dumps(seqs), created_at.isoformat()),
                )
                if guest and identity is not None and config.for_you.enabled:
                    from baton import for_you  # lazily: for_you imports this package

                    # The fan-out gave the post the thread's next seq, and this transaction still holds it.
                    posted_at = queries._load(conn, conversation_id)["last_seq"]
                    for_you.start_before_own_post(conn, identity["alias_id"], conversation_id, posted_at)
        # Raised after the transaction commits, so the escalation it recorded stays.
        if limited:
            raise ConversationRateLimited(
                f"{conversation_id} has had {settings.max_messages_per_hour} messages in the last hour; retry later"
            )
        return {
            "message_id": message_id,
            "conversation_id": conversation_id,
            "seqs": seqs,
            "request_id": request_id,
            "created": True,
            **carried,
        }

    def history(
        self,
        role: str,
        after_seq: int = 0,
        limit: int = 50,
        before_seq: int | None = None,
        config: Config | None = None,
        *,
        through_seq: int | None = None,
        page_bytes: int | None = None,
    ) -> dict[str, Any]:
        """A readable conversation page, oldest first, with retained gaps reported explicitly.

        Participants see retained posts they sent, received, or that were posted while they were a member,
        mailbox copy or not. A role with
        ``can_view_all_conversations`` sees retained history from before it joined. Reading
        marks nothing read and moves no cursor. ``before_seq`` reads backwards, oldest first.
        ``through_seq`` caps forward reads at a fixed inclusive head; it cannot be combined with backwards reads.
        ``page_bytes`` ends the page below the ceiling every page has, for a reader whose client holds less.
        """
        conn = self.connection
        conversation_id = self.id
        if (
            not 1 <= limit <= message_limits.MAX_PAGE_MESSAGES
            or after_seq < 0
            or (before_seq is not None and before_seq < 1)
            or (through_seq is not None and (through_seq < 0 or before_seq is not None))
        ):
            raise InvalidRequest(
                f"limit must be 1-{message_limits.MAX_PAGE_MESSAGES}, after_seq at least 0 and before_seq at least 1; "
                "through_seq must be at least 0 and cannot accompany before_seq"
            )
        with conn.snapshot():
            conversation = queries._load(conn, conversation_id)
            participant = conn.execute(
                "SELECT added_at FROM participants WHERE conversation_id = ? AND role = ?", (conversation_id, role)
            ).fetchone()
            view_all = config is not None and board_read.sees_all(config, role)
            condition, values = board_read.message_condition(config, role)
            if not view_all and participant is None:
                raise NotAParticipant(f"{role} is not in {conversation_id}")
            backwards = before_seq is not None
            upper_seq = min(conversation["last_seq"], before_seq - 1) if backwards else conversation["last_seq"]
            if through_seq is not None:
                upper_seq = min(upper_seq, through_seq)
            lower_seq = after_seq + 1
            access_start = retention._access_start_seq(conn, conversation_id, role, participant, conversation, view_all)
            known_lower = max(lower_seq, access_start) if access_start is not None else None
            rows = conn.execute(
                f"SELECT m.*, m.conversation_seq AS seq FROM posts m WHERE m.conversation_id = :conversation_id "
                "AND m.conversation_seq > :after_seq AND m.conversation_seq < :before_seq "
                f"AND {condition} "
                f"ORDER BY m.conversation_seq {'DESC' if backwards else ''} LIMIT :limit",
                {
                    **values,
                    "conversation_id": conversation_id,
                    "after_seq": after_seq,
                    "before_seq": upper_seq + 1,
                    "limit": limit,
                },
            ).fetchall()
            page = messages.as_page_for(conn, role, rows, config=config, page_bytes=page_bytes, through_seq=through_seq)
            if backwards:
                page.reverse()
            seqs = [item["seq"] for item in page]
            if seqs:
                older = known_lower is not None and retention._has_readable_seq(
                    conn, condition, values, conversation_id, known_lower, seqs[0] - 1
                )
                newer = retention._has_readable_seq(conn, condition, values, conversation_id, seqs[-1] + 1, upper_seq)
                gaps = retention._retention_gaps(
                    page,
                    known_lower if known_lower is not None and not older else None,
                    upper_seq if not newer else None,
                    access_start,
                    participant["added_at"] if participant is not None else None,
                )
            elif known_lower is not None and upper_seq >= known_lower:
                gaps = [{"from_seq": known_lower, "to_seq": upper_seq}]
            else:
                gaps = []
        next_seq = page[-1]["seq"] if page else (max(after_seq, upper_seq) if not backwards else after_seq)
        return {
            "messages": page,
            "next_seq": next_seq,
            "prev_seq": page[0]["seq"] if page else (before_seq if backwards else after_seq),
            "retention_gaps": gaps,
        }
