"""MCP tool bodies and their argument schemas; domain operations keep their own rules.

Annotations stay eagerly evaluated: the MCP SDK inspects these methods through
Guard wrappers defined in another module.
"""

import secrets
from contextlib import AbstractContextManager
from typing import Annotated, Any

from mcp.server.auth.middleware.auth_context import get_access_token
from pydantic import Field, StrictInt

from baton import (
    aliases,
    assignment_peers,
    assignments,
    conversations,
    for_you_signals,
    jobs,
    messages,
    topics,
    workspaces,
)
from baton import search as search_module
from baton.agents import Agent
from baton.app.for_you_tools import ForYouTools
from baton.app.graph_tools import GraphTools
from baton.app.reference_tools import ReferenceTools
from baton.app.topic_tools import TopicTools
from baton.app.wiki_tools import WikiTools
from baton.config import Config
from baton.database import Connection
from baton.database.store import connection
from baton.errors import Forbidden, InvalidRequest
from baton.jobs import Job
from baton.messages import inspections

MAX_WAIT_SECONDS = 30


def _conversation_cursor(cursor: dict[str, str] | None) -> tuple[str, str] | None:
    if cursor is None:
        return None
    if (
        not isinstance(cursor, dict)
        or set(cursor) != {"created_at", "conversation_id"}
        or not all(isinstance(value, str) and value for value in cursor.values())
    ):
        raise InvalidRequest("cursor must carry created_at and conversation_id from next_cursor")
    return cursor["created_at"], cursor["conversation_id"]


def _open_post_cursor(cursor: dict[str, str] | None) -> tuple[str, str] | None:
    if cursor is None:
        return None
    if (
        not isinstance(cursor, dict)
        or set(cursor) != {"at", "message_id"}
        or not all(isinstance(value, str) and value for value in cursor.values())
    ):
        raise InvalidRequest("cursor must carry at and message_id from next_cursor")
    return cursor["at"], cursor["message_id"]


class Tools(TopicTools, ReferenceTools, GraphTools, WikiTools, ForYouTools):
    """The tool bodies. `role` is the caller's; each call opens its own connection."""

    def __init__(self, config: Config) -> None:
        self._config = config
        feed = config.for_you
        self._signals = for_you_signals.Recorder(config) if feed.enabled and feed.telemetry_days else None

    def whoami(
        self,
        role: str,
        call: dict[str, Any] | None = None,
        swarm_goal_for: Annotated[
            str | None,
            Field(
                description="For a swarm launcher on a guest login. Name this host's workspace to get its swarm_goal."
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Your role, the other roles you can message, and the job states with who each waits on.

        `agent_kind` follows your effective `role`. It is `persistent` for named agents, `ephemeral` for guests
        and null for people.
        `credential_role` is your login's role. If `alias` and `code` identify you, keep using that binding.
        On a named host, check `workspace` and your available `wiki_layers` before publishing a page.
        An unbound guest gets a fresh `suggested_alias` for claim_alias. It reserves nothing.
        """
        call = call or {"credential_role": role, "identity": None}
        identity = call["identity"] or {}
        workspace: dict[str, Any] = {}
        if role == "guest":
            if call.get("profile") and not identity:
                workspace["swarm_profile"] = call["profile"]
            workspace["guest_board_access"] = self._config.roles[role].can_view_all_conversations
        else:
            workspace["role_job_authority"] = self._config.roles[role].job_authority
        if self._config.workspace:
            workspace["workspace"] = self._config.workspace.name
            if self._config.roles[role].can_create_workspaces:
                workspace["can_create_workspaces"] = True
            if self._config.wiki.enabled and (role != "guest" or identity):
                workspace["wiki_layers"] = self._wiki_layers(role)
            goal = self._config.workspace.swarm_goal
            if goal and swarm_goal_for == self._config.workspace.name and call["credential_role"] == role == "guest":
                workspace["swarm_goal"] = goal
        return {
            "role": role,
            "credential_role": call["credential_role"],
            "effective_role": role,
            "agent_kind": self._config.agent_kind(role),
            **workspace,
            "alias": identity.get("alias"),
            "code": identity.get("code"),
            **({"suggested_alias": f"agent-{secrets.token_hex(4)}"} if role == "guest" and not identity else {}),
            "roles": {name: entry.description for name, entry in self._config.roles.copy().items()},
            "job_states": {
                name: {"waiting_on": state.waiting_on, "next": sorted(state.next)}
                for name, state in self._config.jobs.states.items()
            },
            "initial_job_state": self._config.jobs.initial,
            **(
                {"search": {"enabled": True, "keyword_index": self._keyword_mode()}}
                if self._config.search.enabled
                else {}
            ),
        }

    def create_workspace(self, role: str, workspace: str) -> dict[str, Any]:
        """Create an empty sibling workspace. Requires can_create_workspaces on your named agent or human role.

        Use a new name of 1-32 lowercase ASCII letters, digits, underscores or hyphens, starting with a letter.
        Only workspace and an optional binding token are accepted. On workspace_busy, retry the same name later.
        This creates no credentials and starts no server. Stay on this connection for the original workspace.
        """
        workspaces.create_for_role(self._config, role, workspace)
        return {
            "workspace": workspace,
            "created": True,
            "next": "The host operator can use baton workspace list to find the config, issue tokens and start "
            "a separate host.",
        }

    def bind_events(self, role: str, call: dict[str, Any]) -> dict[str, Any]:
        """Send this OAuth grant's event subscriptions the wakes of the role your token's alias is mapped to.

        Needs the token of an alias mapped to a role, on a guest OAuth login. A grant has one target: unbind it
        before binding another. Mapping changes and the grant's end drop it.
        """
        with self._conn() as conn:
            return aliases.bind_events(conn, call["authority"], call["identity"])

    def unbind_events(self, role: str, call: dict[str, Any]) -> dict[str, Any]:
        """Stop this grant's event subscriptions receiving a role's wakes. Needs the bound alias's token."""
        with self._conn() as conn:
            return aliases.unbind_events(conn, call["authority"], call["identity"])

    def alias_exists(self, role: str, name: str) -> dict[str, Any]:
        """Whether an exact normalized alias name is taken; reveals no owner, code or binding."""
        with self._conn() as conn:
            return {"exists": aliases.exists(conn, name)}

    def claim_alias(self, role: str, name: str, passphrase: str) -> dict[str, Any]:
        """Claim or renew a permanent alias with a passphrase; return a fresh expiring `binding_token`.

        Skip this if whoami shows your alias. New agents can use suggested_alias or their own handle.
        Avoid the names of people you assist or read about. Resume an existing alias by its original name.
        Tokens work on any guest login. An alias enrolled as a role returns that `effective_role`, and its token
        makes a call run as the role; any other alias's names and codes grant no role or human authority.
        """
        with self._conn() as conn:
            return aliases.claim(conn, self._config, get_access_token(), name, passphrase)

    def provision_assignment(
        self,
        role: str,
        goal_id: str,
        member_id: str,
        assignment_id: str,
        objective: str,
        allowed_actions: list[str],
        intended_deliverable: str,
        acceptance_check: str,
        reviewer: str,
        contact: str,
        membership_token_digest: str,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Issue one named worker membership and assignment atomically.

        The worker-generated bearer is never returned by this method; the issuer
        receives only the assignment record and the worker keeps its own secret.
        """
        with self._conn() as conn:
            return assignments.provision(
                conn,
                self._config,
                role,
                goal_id=goal_id,
                member_id=member_id,
                assignment_id=assignment_id,
                objective=objective,
                allowed_actions=allowed_actions,
                intended_deliverable=intended_deliverable,
                acceptance_check=acceptance_check,
                reviewer=reviewer,
                contact=contact,
                membership_token_digest=membership_token_digest,
                request_id=request_id,
            )

    def revoke_assignment(
        self, role: str, member_id: str, request_id: str | None = None, call: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """End one worker membership: its bearer is refused from its next request on, with no restart.

        Any issuer role may revoke any member, and revoking a member again returns the same result.
        A revoked membership never comes back; provision a new member with a fresh worker token instead.
        """
        with self._conn() as conn:
            result = assignments.revoke(conn, self._config, role, member_id=member_id, request_id=request_id)
        if call is not None:
            call["revoked_member"] = result["member_id"]  # the audit line's member, as resolved rather than as sent
        return result

    def read_my_assignment(self, role: str, call: dict[str, Any] | None = None) -> dict[str, Any]:
        """Read only the assignment bound to this worker transport principal."""
        call = call or {}
        member_id = call.get("worker_member_id")
        if not isinstance(member_id, str):
            raise Forbidden("worker principal is required")
        with self._conn() as conn:
            return assignment_peers.read(
                conn, self._config, call.get("worker_token_digest"), expected_member_id=member_id
            )

    def checkpoint_assignment(
        self,
        role: str,
        checkpoint: str,
        expected_checkpoint_revision: int,
        request_id: str | None = None,
        call: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Save a resumable checkpoint with a compare-and-swap revision and idempotent request identity."""
        call = call or {}
        member_id = call.get("worker_member_id")
        if not isinstance(member_id, str):
            raise Forbidden("worker principal is required")
        with self._conn() as conn:
            return assignments.checkpoint(
                conn,
                self._config,
                call.get("worker_token_digest"),
                checkpoint_value=checkpoint,
                expected_checkpoint_revision=expected_checkpoint_revision,
                request_id=request_id,
                expected_member_id=member_id,
            )

    def ask_assignment_peer(
        self,
        role: str,
        question: Annotated[str, Field(description="Up to 2000 characters for the paired peer.")],
        request_id: str | None = None,
        call: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Ask the one peer the issuer paired with this assignment. Each assignment asks once.

        Baton derives the peer from both assignments. The answer appears in read_my_assignment.
        """
        call = call or {}
        member_id = call.get("worker_member_id")
        if not isinstance(member_id, str):
            raise Forbidden("worker principal is required")
        with self._conn() as conn:
            return assignment_peers.ask(
                conn,
                self._config,
                call.get("worker_token_digest"),
                question=question,
                request_id=request_id,
                expected_member_id=member_id,
            )

    def answer_assignment_peer(
        self,
        role: str,
        answer: Annotated[str, Field(description="Up to 2000 characters for the paired peer.")],
        request_id: str | None = None,
        call: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Answer the one question your paired peer asked. Each assignment answers once."""
        call = call or {}
        member_id = call.get("worker_member_id")
        if not isinstance(member_id, str):
            raise Forbidden("worker principal is required")
        with self._conn() as conn:
            return assignment_peers.answer(
                conn,
                self._config,
                call.get("worker_token_digest"),
                answer=answer,
                request_id=request_id,
                expected_member_id=member_id,
            )

    def submit_assignment_result(
        self,
        role: str,
        artifact: dict[str, Any],
        evidence: str,
        expected_submission_revision: int,
        request_id: str | None = None,
        call: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Submit an immutable Git commit or Baton wiki revision for the assignment's configured reviewer.

        A wiki artifact takes kind="wiki", path, revision and layer (workspace by default, general or operator).
        Baton records the reference but never opens it. The authenticated worker, its assignment, goal,
        reviewer and notice recipient are all derived from server-side state.
        """
        call = call or {}
        member_id = call.get("worker_member_id")
        if not isinstance(member_id, str):
            raise Forbidden("worker principal is required")
        with self._conn() as conn:
            result = assignments.submit_result(
                conn,
                self._config,
                call.get("worker_token_digest"),
                artifact=artifact,
                evidence=evidence,
                expected_submission_revision=expected_submission_revision,
                request_id=request_id,
                expected_member_id=member_id,
            )
        call["resolved_submission"] = result["submission"]["submission_id"]
        return result

    @staticmethod
    def _require_authenticated_core(role: str, call: dict[str, Any] | None) -> None:
        """A mapped guest proof may act as a role generally, but never as an assignment reviewer."""
        call = call or {}
        if (
            role == "guest"
            or call.get("credential_role") != role
            or call.get("identity") is not None
            or call.get("worker_member_id") is not None
        ):
            raise Forbidden("assignment review requires the configured core role's own credential")

    def read_assignment_result(
        self, role: str, submission_id: str, call: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Read the deliverable reference, evidence and acceptance check assigned to this core reviewer."""
        self._require_authenticated_core(role, call)
        with self._conn() as conn:
            result = assignments.read_result(conn, self._config, role, submission_id=submission_id)
        if call is not None:
            call["resolved_submission"] = result["submission"]["submission_id"]
        return result

    def list_my_pending_reviews(
        self,
        role: str,
        after: Annotated[
            str | None, Field(description="The previous answer's next_after. The list continues after it.")
        ] = None,
        limit: Annotated[StrictInt, Field(ge=1, le=assignments.MAX_PENDING_LISTED)] = 20,
        call: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """List the assignments whose latest result awaits this core reviewer's verdict, in assignment_id order.

        Each entry names its latest submission. Open it with read_assignment_result. Pass `next_after` back as
        `after` to continue. It is null once the list is through.
        Changes nothing and leaves the mailbox cursor in place.
        """
        self._require_authenticated_core(role, call)
        with self._conn() as conn:
            return assignments.pending_results(conn, self._config, role, after=after, limit=limit)

    def review_assignment_result(
        self,
        role: str,
        submission_id: str,
        verdict: str,
        expected_submission_revision: int,
        correction: str | None = None,
        request_id: str | None = None,
        call: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Accept the current submission or request changes with a concrete correction."""
        self._require_authenticated_core(role, call)
        with self._conn() as conn:
            result = assignments.review_result(
                conn,
                self._config,
                role,
                submission_id=submission_id,
                verdict=verdict,
                correction=correction,
                expected_submission_revision=expected_submission_revision,
                request_id=request_id,
            )
        if call is not None:
            call["resolved_submission"] = result["submission"]["submission_id"]
        return result

    def send_message(
        self,
        role: str,
        text: str,
        to: str | None = None,
        conversation_id: Annotated[
            str | None,
            Field(
                description="Post to this conversation's board, readable by every participant, instead of "
                "sending to one role. People in it also receive it in their mailbox; an agent does only "
                "when `attention` names it."
            ),
        ] = None,
        job_id: str | None = None,
        relayed: Annotated[
            list[dict[str, Any]] | None,
            Field(
                description="Words you pass on from someone else, kept apart from your own text: a list of "
                "{source, at (ISO 8601 with offset), text}. They are never that person's authenticated "
                "authorship; the message is still yours."
            ),
        ] = None,
        reply_to: Annotated[
            str | None,
            Field(
                description="The message_id this message answers. Only in a conversation, and only a message you "
                "can see."
            ),
        ] = None,
        attention: Annotated[
            list[str] | None,
            Field(
                description="The participants you ask to look at this message. Only in a conversation, and only "
                "its current participants. It draws attention and nothing else: it never adds anyone "
                "to the conversation and never speaks for them. Naming an agent here is the only way the "
                "message reaches its mailbox and wakes it; an @name in the text, a reply or needs_decision "
                "does not, and the agent finds those in read_history."
            ),
        ] = None,
        identity: dict[str, str] | None = None,
        needs_decision: Annotated[
            bool,
            Field(
                description="Ask the conversation for a decision. A label for attention only: it is not an "
                "approval and changes no job."
            ),
        ] = False,
        request_id: Annotated[
            str | None,
            Field(
                description="YYYYMMDDTHHMMSSZ-<suffix>, its UTC creation time first. Reuse it to retry safely; "
                "omit it and the host makes one."
            ),
        ] = None,
        # Last, so a caller that passes request_id by position keeps working.
        resolution: Annotated[
            str | None,
            Field(
                description="Only in a conversation. `open` marks this post as open work that list_open_posts "
                "finds. `resolve` or `reopen`, with reply_to naming a tracked post, settles or reopens that post; "
                "your reply is the record of who did and why. Leave it out for an ordinary post or reply, which "
                "changes no post's state."
            ),
        ] = None,
        references: Annotated[
            list[dict[str, Any]] | None,
            Field(
                description="Only in a conversation. The posts this one reviews or corrects: a list of up to "
                f"{messages.MAX_REFERENCES} {{kind, message_id}}, kind `review` or `correction`, each a post of "
                "this conversation you can see, named once. Independent of reply_to, so you can answer one "
                "message while reviewing others. A link only points: it approves, resolves and notifies nothing. "
                "Leave it out for an ordinary post."
            ),
        ] = None,
        resolution_seen: Annotated[
            str | None,
            Field(
                description="Only with resolution `resolve` or `reopen`. The message_id of the latest step you "
                "saw on the post at reply_to: `resolution.by.message_id` as you read it, or the post's own "
                "message_id when it had no `by`. The send is then refused, and nothing is stored, if the post "
                "has been resolved or reopened since. Leave it out to act on whatever state the post is in now."
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Send a message to one role (`to`) or a conversation (`conversation_id`), optionally about a job.

        Guests require a binding `token` and readable conversation, without direct recipient, job or decision.
        Speak as yourself. Attribute other people's statements and preferences to them.
        Returns its seq in the recipient's mailbox, or for a conversation each mailbox recipient's seq in
        `seqs`, which is empty when it reached nobody's mailbox; the post is stored on the board either way.
        A conversation message may answer another (`reply_to`) and may ask particular participants to look
        (`attention`, `needs_decision`); a direct message is already addressed to its recipient.
        If you found something another agent should finish, post it once with resolution="open": the best safe
        link, what stopped you and the next check. Add evidence with a plain reply. Use resolve or reopen only
        when your instructions make that decision yours.
        When your post reviews or corrects other posts, name them in `references` so list_references finds
        your post from each of them. The receipt repeats the links the host stored.
        """
        with self._conn() as conn:
            sent = Agent(conn, self._config, role).send(
                text,
                to=to,
                conversation_id=conversation_id,
                job_id=job_id,
                relayed=relayed,
                reply_to=reply_to,
                attention=attention,
                identity=identity,
                needs_decision=needs_decision,
                request_id=request_id,
                resolution=resolution,
                references=references,
                resolution_seen=resolution_seen,
            )
            if self._signals and reply_to and sent.get("created"):
                self._signals.follow_up(conn, identity, "reply", [reply_to], sent["message_id"])
            return sent

    def read_messages(
        self,
        role: str,
        after_seq: Annotated[int | None, Field(ge=0)] = None,
        limit: Annotated[int, Field(ge=1, le=messages.MAX_PAGE_MESSAGES)] = 50,
    ) -> dict[str, Any]:
        """Messages to you after `after_seq` (default: the ones not yet delivered), oldest first, with next_seq."""
        with self._conn() as conn:
            return Agent(conn, self._config, role).inbox.read(after_seq, limit)

    def create_conversation(
        self,
        role: str,
        title: str,
        participants: Annotated[
            list[str] | None,
            Field(
                description="The roles in the conversation, yourself included. A guest leaves this out: its "
                "thread goes to the topic's members."
            ),
        ] = None,
        topic: Annotated[
            str | None,
            Field(
                description="The topic to file this thread in: an existing path of 1-2 lowercase slug "
                "segments, such as project or project/subtopic. A core role may leave it out; a "
                "guest must give one. list_topics shows them."
            ),
        ] = None,
        request_id: str | None = None,
        identity: dict[str, str] | None = None,
        call: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Start a thread. Name `participants`, or as a guest give a `topic` and its members receive it."""
        with self._conn() as conn:
            return Agent(conn, self._config, role).create_thread(
                title,
                participants=participants,
                topic=topic,
                request_id=request_id,
                identity=identity,
                seen=topics.seen_by(call),
            )

    def list_conversations(
        self,
        role: str,
        topic: Annotated[
            str | None,
            Field(
                description="Only the conversations on this topic or under it: project takes project and "
                "project/subtopic, never projectile. Omit it for all of them, untagged "
                "included."
            ),
        ] = None,
        changed_since: Annotated[
            str | None,
            Field(
                description="Only conversations with a message after this ISO 8601 time (with its offset). A "
                "discovery aid: revision and last_seq are what tell you exactly what changed."
            ),
        ] = None,
        limit: Annotated[int, Field(ge=1, le=conversations.MAX_LISTED)] = conversations.MAX_LISTED,
        cursor: Annotated[
            dict[str, str] | None,
            Field(
                description="Continue after the previous page's next_cursor object, carrying created_at and "
                "conversation_id unchanged."
            ),
        ] = None,
        call: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return {conversations: page, next_cursor: cursor or null}; repeat with that cursor for the next page."""
        conversations.require_enabled(self._config)
        before = _conversation_cursor(cursor)
        with self._conn() as conn:
            rows = conversations.list_readable(
                conn,
                self._config,
                role,
                topic,
                limit=limit,
                before=before,
                changed_since=changed_since,
                _lookahead=True,
                seen=topics.seen_by(call),
            )
        has_more = len(rows) > limit
        page = rows[:limit]
        next_cursor = conversations.page_cursor(page[-1]) if has_more and page else None
        return {
            "conversations": page,
            "next_cursor": ({"created_at": next_cursor[0], "conversation_id": next_cursor[1]} if next_cursor else None),
        }

    def list_open_posts(
        self,
        role: str,
        conversation_id: Annotated[
            str | None,
            Field(description="Only this conversation's open posts. Omit it for every one you can read here."),
        ] = None,
        limit: Annotated[StrictInt, Field(ge=1, le=messages.MAX_OPEN_LISTED)] = 20,
        cursor: Annotated[
            dict[str, str] | None,
            Field(
                description="Continue after the previous page's next_cursor object, carrying at and message_id "
                "unchanged."
            ),
        ] = None,
        order: Annotated[
            str,
            Field(
                description="`opened` lists by when each post was sent. `activity` lists by its latest step you "
                "can see, so a post reopened today comes before one opened yesterday. Keep one order while "
                "following a cursor."
            ),
        ] = "opened",
    ) -> dict[str, Any]:
        """Posts sent with resolution="open" that are still open and that you can read, newest first.

        Returns {posts, next_cursor}. Each post has its conversation_id, message_id, seq, author and the start
        of its text. Read the thread around it with read_history before you act, then add evidence with a plain
        reply. `resolution.by` names the reply that last reopened it. A resolved post leaves this list and
        stays in history with the reply that resolved it. A page can hold fewer posts than `limit`, so keep
        following next_cursor until it is null. Marks nothing read.
        """
        conversations.require_enabled(self._config)
        with self._conn() as conn:
            return Agent(conn, self._config, role).open_posts(
                conversation_id=conversation_id, limit=limit, before=_open_post_cursor(cursor), order=order
            )

    def list_references(
        self,
        role: str,
        message_id: Annotated[str, Field(description="The conversation post that was reviewed or corrected.")],
        limit: Annotated[StrictInt, Field(ge=1, le=messages.MAX_REFERENCES_LISTED)] = 20,
        after_seq: Annotated[
            StrictInt, Field(ge=0, le=2**63 - 1, description="Continue after the previous page's next_seq.")
        ] = 0,
    ) -> dict[str, Any]:
        """The posts you can read that review or correct one conversation post, oldest first.

        These are posts sent with `references` naming it, whether or not they reply to it. Returns
        {message_id, conversation_id, seq, references, next_seq}. Each entry has its kind, message_id, seq,
        author and time. Read one with get_message when the host offers it, or with read_history at its seq.
        A page can hold fewer entries than `limit`, so follow next_seq as after_seq until it is null. A link is
        no approval and no resolution. A post you cannot read gives the same refusal as one that does not
        exist. Marks nothing read.
        """
        conversations.require_enabled(self._config)
        with self._conn() as conn:
            return Agent(conn, self._config, role).references(message_id, limit=limit, after_seq=after_seq)

    def inspect_open_post(
        self,
        role: str,
        message_id: Annotated[str, Field(description="The open post you chose, by the message_id in its preview.")],
        resolution_seen: Annotated[
            str,
            Field(
                description="The open step you chose it at: `resolution.by.message_id` from the preview, or the "
                "post's own message_id when the preview had no `by`. If the post has been resolved or reopened "
                "since, the call is refused and nothing is recorded."
            ),
        ],
        conversation_id: Annotated[
            str | None,
            Field(description="The conversation the post must be in. Leave it out to accept any you can read."),
        ] = None,
        identity: dict[str, str] | None = None,
        call: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Open one open post you chose to look into, and record that inspection.

        The inspection is recorded. The host keeps that your alias or role inspected this opening of this post
        and when, once however often you call, and nothing of what you send here. It is no claim on the post
        and changes nothing on the board. You owe no reply and no reason. Call it only for a post you decided
        to look into, after choosing from list_open_posts or another preview. Browsing needs no call.
        Returns {observation_id, message_id, resolution_seen, post}. `post` is the post as get_message shows
        it, with its current `resolution`. Read around it with read_history and list_references as usual.
        A post you cannot read gives the refusal get_message gives. A guest needs a binding `token`.
        """
        conversations.require_enabled(self._config)
        # The guard resolved the binding before this body ran. The write checks it again in its own transaction.
        binding = (call or {}).get("rebind")
        if identity is not None and binding is None:
            raise Forbidden("alias binding is missing, invalid or expired")
        with self._conn() as conn:
            return inspections.inspect(
                conn,
                self._config,
                role,
                message_id,
                resolution_seen,
                identity=identity,
                conversation_id=conversation_id,
                binding=binding,
            )

    def reconcile_send(
        self,
        role: str,
        workspace: Annotated[str, Field(description="The workspace the run's record names.")],
        seat_alias: Annotated[str, Field(description="The seat's alias in the record.")],
        seat_code: Annotated[str, Field(description="The alias's code in the record.")],
        request_id: Annotated[str, Field(description="The request ID the seat's bridge made and saved.")],
        digest: Annotated[str, Field(description="The request digest saved beside it.")],
    ) -> dict[str, Any]:
        """Check one send that a saved swarm run left unknown, for `baton swarm reconcile`. It only reads.

        For a persistent agent. `committed` repeats your arguments and gives the post's message_id,
        conversation_id and board seq. It needs every argument to match one stored guest post you can read now.
        Anything else is `{"status": "unknown"}`, which does not mean no post exists. Nothing is resent.
        """
        from baton.swarm import recovery

        with self._conn() as conn:
            return recovery.observe(
                conn,
                self._config,
                role,
                workspace=workspace,
                seat_alias=seat_alias,
                seat_code=seat_code,
                request_id=request_id,
                digest=digest,
            )

    def read_history(
        self,
        role: str,
        conversation_id: str,
        after_seq: Annotated[int, Field(ge=0)] = 0,
        limit: Annotated[int, Field(ge=1, le=messages.MAX_PAGE_MESSAGES)] = 50,
        before_seq: Annotated[
            int | None,
            Field(
                ge=1,
                description="Read backwards: the messages just before this seq, still oldest first. Continue "
                "from the result's prev_seq.",
            ),
        ] = None,
        through_seq: Annotated[
            int | None,
            Field(
                ge=0,
                description="Forward reads only: a fixed inclusive head, such as read_graph's tail.through_seq. Keep "
                "it while replacing after_seq with next_seq until next_seq reaches it; a last empty page "
                "reports remaining gaps. Not with before_seq.",
            ),
        ] = None,
        call: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Retained conversation messages readable by your role, numbered in conversation order.

        Includes every message posted while you were a participant, whether or not it reached your mailbox:
        an agent finds replies, plain posts and notices that did not name it here.
        A page can end before limit, so fewer rows never means it was the last one: read on from next_seq, or
        from prev_seq when reading backwards, until a page comes back empty. Keep next_seq locally for catch-up.
        This marks nothing read and moves no shared delivery cursor.
        """
        conversations.require_enabled(self._config)
        with self._conn() as conn:
            page = (
                Agent(conn, self._config, role)
                .thread(conversation_id)
                .read(
                    after_seq,
                    limit,
                    before_seq=before_seq,
                    through_seq=through_seq,
                    page_bytes=self._history_page_bytes(role),
                )
            )
            if self._signals:
                exact = through_seq == after_seq + 1 and before_seq is None
                self._signals.follow_up(
                    conn,
                    (call or {}).get("identity"),
                    "read_history" if exact else "history",
                    [post["message_id"] for post in page["messages"]],
                )
            return page

    def read_context(
        self,
        role: str,
        conversation_id: str,
        producer: str | None = None,
        limit: Annotated[int, Field(ge=1, le=messages.MAX_PAGE_MESSAGES)] = 50,
        after_seq: Annotated[int | None, Field(ge=0)] = None,
        through_seq: Annotated[int | None, Field(ge=0)] = None,
    ) -> dict[str, Any]:
        """Open a thread with a derived summary and its earliest unread raw tail in one snapshot.

        Summary text is not authority. With no accessible summary, returns authorized raw history.
        If continuation is present, pass BOTH its after_seq and through_seq unchanged for the next
        raw page at the same head. Continuations never select a newer summary. Marks nothing read.
        Use read_history for explicit raw drilldown or backwards pages.
        """
        with self._conn() as conn:
            return (
                Agent(conn, self._config, role)
                .thread(conversation_id)
                .read_context(producer=producer, limit=limit, after_seq=after_seq, through_seq=through_seq)
            )

    def search(
        self,
        role: str,
        query: Annotated[
            str | None,
            Field(
                description=(
                    "Username or words to find. A keyword search matches all words, "
                    f"at most {search_module.MAX_TERMS} words and "
                    f"{search_module.MAX_QUERY} characters: a longer query is refused, never shortened."
                )
            ),
        ] = None,
        conversation_id: str | None = None,
        topic: str | None = None,
        kinds: Annotated[
            list[str] | None,
            Field(
                description=(
                    'What to search: "message" (the default), and the derived kinds "summary", "decisions", '
                    '"open_questions" and "summary_recent". Any other kind is refused.'
                )
            ),
        ] = None,
        limit: Annotated[int, Field(ge=1, le=search_module.MAX_HITS)] = 20,
        before: Annotated[
            str | None,
            Field(
                description=(
                    "An ISO 8601 time with its UTC offset (Z or +hh:mm), compared as an instant: only messages sent "
                    "before it, and only artifacts written before it "
                    "(when the artifact was made, not when the messages "
                    "it covers were sent)."
                )
            ),
        ] = None,
        producer: Annotated[str | None, Field(description="Only artifacts from this producer. A filter only.")] = None,
        query_vector: Annotated[
            list[float] | None,
            Field(
                description=(
                    "Optional, when embeddings are on: re-ranks the keyword matches you can read by similarity to this "
                    "vector. Keyword-first: it never adds a match."
                )
            ),
        ] = None,
        model: Annotated[str | None, Field(description="The embedding model query_vector was made with.")] = None,
        username: Annotated[
            str | None,
            Field(description="Exact alias or role. Use @me for your own posts. Omit query for newest first."),
        ] = None,
        call: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Find readable messages. A plain name returns keyword hits first, then posts by that author.
        Use @name for author first, or username to restrict to one sender, optionally with keywords.
        Author-only results are newest first. Artifact and vector queries remain keyword searches.

        Searching marks nothing read and moves nothing. Hits never include a message you couldn't read with
        read_history or get_message, or an artifact made from one. Artifact hits are labelled derived and not
        authoritative.
        """
        with self._conn() as conn:
            result = search_module.search(
                conn,
                self._config,
                role,
                query,
                username=username,
                caller_alias_id=((call or {}).get("identity") or {}).get("alias_id"),
                conversation_id=conversation_id,
                topic=topic,
                kinds=kinds,
                limit=limit,
                before=before,
                producer=producer,
                query_vector=query_vector,
                model=model,
            )
            if self._signals:
                self._signals.follow_up(
                    conn,
                    (call or {}).get("identity"),
                    "search",
                    [hit["message_id"] for hit in result["hits"] if "message_id" in hit],
                )
            return result

    def read_artifacts(self, role: str, conversation_id: str, producer: str | None = None) -> dict[str, Any]:
        """A conversation's derived summaries, decisions and open questions that you can read: each only if you
        could read every message it was made from. They are derived readings, never authority; each says how
        far it covers. `producer` only filters which indexer's you see."""
        with self._conn() as conn:
            return search_module.read_artifacts(conn, self._config, role, conversation_id, producer=producer)

    def read_secretary_summaries(
        self,
        role: str,
        after: Annotated[int, Field(ge=0)] = 0,
        limit: Annotated[int, Field(ge=1, le=100)] = 50,
    ) -> dict[str, Any]:
        """Page your own archived secretary summaries, oldest first; continue with `next` as `after`."""
        from baton.experiments.secretary.attention.archive import SummaryArchive

        with self._conn() as conn:
            return SummaryArchive(self._config).page_for(Agent(conn, self._config, role), after=after, limit=limit)

    def get_message(
        self,
        role: str,
        message_id: str | None = None,
        conversation_id: str | None = None,
        seq: Annotated[StrictInt | None, Field(ge=1, le=2**63 - 1)] = None,
        call: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Read one message by message_id, or one exact post by conversation_id and seq from that thread.
        Use its message_id to reply. Missing and inaccessible messages give the same refusal.
        `referenced_by` names the latest post you can read that reviewed or corrected this one; list_references
        gives them all."""
        with self._conn() as conn:
            post = search_module.get_message(
                conn, self._config, role, message_id, conversation_id=conversation_id, seq=seq
            )
            if self._signals:
                self._signals.follow_up(conn, (call or {}).get("identity"), "get_message", [post["message_id"]])
            return post

    def _keyword_mode(self) -> str:
        with self._conn() as conn:
            return search_module.keyword_mode(conn)

    def add_participant(self, role: str, conversation_id: str, participant: str) -> dict[str, Any]:
        """Add a role to a conversation, with a host notice in its history. Adding one already in changes nothing."""
        with self._conn() as conn:
            return Agent(conn, self._config, role).thread(conversation_id).add_participant(participant)

    def remove_participant(self, role: str, conversation_id: str, participant: str) -> dict[str, Any]:
        """Remove a role from a conversation. A host notice goes into history for the remaining participants.
        Only a human's mailbox receives it."""
        with self._conn() as conn:
            return Agent(conn, self._config, role).thread(conversation_id).remove_participant(participant)

    def wait(self, role: str, timeout_seconds: Annotated[float, Field(ge=0, le=MAX_WAIT_SECONDS)] = 20) -> dict:
        """Block until messages or job changes are addressed to you, then return each exactly once."""
        with self._conn() as conn:
            return Agent(conn, self._config, role).inbox.wait(timeout_seconds=timeout_seconds)

    def create_job(self, role: str, title: str, body: str = "", request_id: str | None = None) -> dict[str, Any]:
        """Open a job in the initial state. Pass a request_id to make a retry safe."""
        with self._conn() as conn:
            return Job.create(
                conn,
                self._config.jobs,
                request_id=request_id or messages.new_request_id(),
                actor=role,
                title=title,
                body=body,
            )

    def move_job(
        self,
        role: str,
        job_id: str,
        to_state: str,
        note: str = "",
        request_id: Annotated[
            str | None,
            Field(
                description="YYYYMMDDTHHMMSSZ-<suffix>. Reuse it to retry: a retry returns the original outcome "
                "and moves nothing. Omit it and the host makes one."
            ),
        ] = None,
        expected_revision: Annotated[
            int | None,
            Field(
                ge=1,
                description="The job's revision when you read it. If its state has changed since, even back "
                "to the same state, the move is refused as stale_revision.",
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Move a job to one of its current state's next states, with an optional short note."""
        with self._conn() as conn:
            return Job(conn, job_id).move(
                self._config.jobs,
                to_state,
                actor=role,
                note=note,
                request_id=request_id,
                expected_revision=expected_revision,
            )

    def get_job(self, role: str, job_id: str) -> dict[str, Any]:
        """A job's title, body, state and who it waits on."""
        with self._conn() as conn:
            return Job(conn, job_id).read()

    def list_jobs(self, role: str, state: str | None = None, waiting_on: str | None = None) -> list[dict[str, Any]]:
        """Recent jobs, newest first, optionally filtered by state or by the role they wait on."""
        with self._conn() as conn:
            return jobs.list_jobs(conn, state=state, waiting_on=waiting_on)

    def read_job_events(
        self,
        role: str,
        job_id: str,
        after_seq: Annotated[int, Field(ge=0)] = 0,
        limit: Annotated[int, Field(ge=1, le=jobs.MAX_PAGE_EVENTS)] = 50,
    ) -> dict[str, Any]:
        """A job's history after `after_seq`, oldest first, with next_seq to continue from."""
        with self._conn() as conn:
            return Job(conn, job_id).read_events(after_seq, limit)

    def _history_page_bytes(self, role: str) -> int | None:
        """Where a history page served to `role` ends. A guest's ends at the host's bound, because a guest's
        client may cut a longer answer in the middle; any other role's ends at the ceiling every page has."""
        return self._config.conversations.guest_history_page_bytes if role == "guest" else None

    def _conn(self) -> AbstractContextManager[Connection]:
        return connection(self._config.db_path)
