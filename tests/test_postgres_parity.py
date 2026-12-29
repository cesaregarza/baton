"""One seeded trace of each coordination surface, run on SQLite and on PostgreSQL and compared answer by answer.

A trace goes through the real MCP app, its guard and its tools, or through the owner's own operations. It keeps every
answer and refusal, then the number of rows in every table and the audit log. Random IDs are named by their first
appearance and times are left out, so two equal transcripts mean the same answers, order, links and stored rows.

Baton has no route to PostgreSQL. `route` makes one inside this process, for the workspace database alone. Keyword
search has its own cases in tests/test_postgres_search.py. Everything here is fictional.
"""

from __future__ import annotations

import fcntl
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest
import test_postgres_workspace
import test_swarm
from conftest import Host
from test_aliases import dispatch, payload, rpc
from test_graph_reader import TEXTS, build_graph
from test_index_writer import say
from test_postgres_workspace import Service
from test_reminder_wakes import Clock
from test_secretary_archive import _result as summary
from test_swarm import as_role, assignments_file
from test_swarm_adapter import Probe, Supervisor
from test_wakes import Recorder

from baton import aliases, app, auth, changes, conversations, datadir, derived, jobs, messages, wakes
from baton import config as config_module
from baton.agents import Agent
from baton.config import Role
from baton.database import Connection, store
from baton.database.postgres_schema import TABLES
from baton.database.postgres_workspace import WorkspaceRuntime, install_workspace, open_workspace
from baton.errors import BatonError
from baton.experiments.secretary.attention import archive
from baton.jobs import Job
from baton.swarm import launcher, receipts
from baton.swarm.policy import Policy
from baton.topics import grants

service = test_postgres_workspace.service
workspace = test_swarm.workspace
isolate_queue = test_swarm.isolate_queue

SEAT = "swarm-0a1b2c3d-1"  # an alias a swarm launcher could have made, so `reconcile_send` takes it
HOSTILE = "100% ready? see :name, ?1, %(x)s, 'quotes'; -- and ünïcode"
ROLES: dict[str, dict[str, Any]] = {
    "planner": {
        "can_create_conversations": True,
        "can_manage_participants": True,
        "can_create_topics": True,
        "can_create_workspaces": True,
    },
    "worker": {"wake": {"command": ["true"], "only_when_addressed": False}},
    "auditor": {},  # a persistent agent that is in no thread
    "person": {"human": True},
    "guest": {"can_view_all_conversations": True},
}
SECTIONS: dict[str, Any] = {
    "conversations": {"enabled": True, "max_messages_per_hour": 1000},
    "search": {"enabled": True},  # for the exact and derived reads
    "wiki": {"enabled": True},
    "for_you": {"enabled": True},
    "indexer": {"producers": ["alpha"]},
    "assignments": {"enabled": True, "result_review": True, "peer_questions": True, "issuer_roles": ["planner"]},
    "aliases": {
        "max_posts_per_alias_per_hour": 7,
        "max_threads_per_alias_per_hour": 1,
        "max_claims_per_alias_per_hour": 20,
    },
    "jobs": {
        "initial": "open",
        "states": {
            "open": {"waiting_on": "worker", "next": ["working", "cancelled"]},
            "working": {"waiting_on": "worker", "next": ["done"]},
            "done": {},
            "cancelled": {},
        },
    },
}


def fictional_host(base: Path) -> Host:
    """One workspace with every optional surface on, and a login for each role."""
    tokens = {role: auth.new_token() for role in ROLES}
    entries = [{"name": role, "role": role, "sha256": digest} for role, (_, digest) in tokens.items()]
    raw = {
        "host": {"public_url": "http://127.0.0.1:8765"},
        "workspace": {"root": "lab", "name": "north"},
        "roles": ROLES,
        "auth": {"tokens": entries},
        **SECTIONS,
    }
    return Host(config_module.parse(raw, base=base), {role: token for role, (token, _) in tokens.items()})


def installed(service: Service) -> WorkspaceRuntime:
    owner = service.workspace("one")
    return service.runtime(owner, install_workspace(owner))


def route(patch: pytest.MonkeyPatch, runtime: WorkspaceRuntime) -> None:
    """Route the source host to PostgreSQL. Shared files and freshly created siblings stay on SQLite."""

    def instead_of(original: Callable[..., Connection]) -> Callable[..., Connection]:
        return lambda path: open_workspace(runtime) if path.parts[-2:] == ("north", "baton.db") else original(path)

    for module in (store, app, wakes, archive):
        patch.setattr(module, "connect", instead_of(module.connect))
    for module in (store, archive):
        patch.setattr(module, "connect_read_only", instead_of(module.connect_read_only))


ID = re.compile(r"\b(?:[a-z]+_[0-9a-f]{16,}|\d{8}T\d{6}Z-[0-9a-f]{12}|[0-9a-f]{32}|[0-9a-f]{64})\b")
TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)")
# The fields whose values are random and have no shape of their own.
CODES = {"code", "alias_code", "seat_code", "created_by_alias_code"}
RANDOM = {"alias_id", "binding_token", "grant_key", "receipt", *CODES}


@dataclass
class Scene:
    """One host, and what its callers and its owner were told."""

    base: Path
    patch: pytest.MonkeyPatch
    lines: list[tuple[str, Any]] = field(default_factory=list)
    names: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.host = fictional_host(self.base)

    def connection(self) -> Any:
        return store.connection(self.host.config.db_path)

    def note(self, label: str, answer: Any) -> Any:
        self.lines.append((label, self._plain(answer)))
        return answer

    def owner(self, operation: Callable[..., Any], *args: Any) -> Any:
        """Run one of the host owner's operations on a connection of its own."""
        with self.connection() as conn:
            return self.note(operation.__name__, operation(conn, *args))

    def serve(self, steps: Callable[[Caller], Awaitable[None]]) -> None:
        async def scenario(client: Any) -> None:
            await steps(Caller(client, self))

        dispatch(self.host, scenario)

    def rows(self) -> dict[str, int]:
        with self.connection() as conn:
            held = [table for table in TABLES if conn.table_exists(table)]  # SQLite makes the optional ones on use
            counted = {table: conn.execute(f"SELECT COUNT(*) FROM {table}").one()[0] for table in held}
        return {table: counted.get(table, 0) for table in TABLES}

    def _name(self, value: str) -> str:
        return self.names.setdefault(value, f"<{len(self.names) + 1}>")

    def _plain(self, value: Any, key: str = "") -> Any:
        if isinstance(value, dict):
            return {name: self._plain(value[name], name) for name in sorted(value)}
        if isinstance(value, list | tuple):
            return [self._plain(item, key) for item in value]
        if key == "expires_at":
            return "<time>"
        if not isinstance(value, str):
            return value
        if key in RANDOM:
            return self._name(value)
        value = TIME.sub("<time>", ID.sub(lambda found: self._name(found[0]), value))
        for random, name in self.names.items():
            value = re.sub(rf"(?<![\w<]){re.escape(random)}(?![\w>])", name, value)
        return value


class Caller:
    """Calls the host's MCP tools as a role, a guest or a worker, and notes each answer."""

    def __init__(self, client: Any, scene: Scene) -> None:
        self.client, self.scene = client, scene

    async def __call__(self, who: str, tool: str, /, **arguments: Any) -> Any:
        params = {"name": tool, "arguments": arguments}
        response = await rpc(self.client, self.scene.host, "tools/call", params, role=who)
        if "result" not in response:  # refused before the tool: no live login, or a worker outside its tools
            return self.scene.note(f"{who} {tool}", {"error": response["error"]})
        try:
            answer = payload(response)
        except ValueError:
            pytest.fail(f"{tool} broke on the host: {response['result']['content'][0]['text']}")
        return self.scene.note(f"{who} {tool}", answer)

    async def refused(self, code: str, who: str, tool: str, /, **arguments: Any) -> dict[str, Any]:
        answer = await self(who, tool, **arguments)
        assert answer.get("error") == code, (who, tool, answer)
        return answer


def attempt(operation: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    try:
        return operation(*args, **kwargs)
    except BatonError as refusal:
        return {"error": refusal.code, "detail": str(refusal), **refusal.extra}


# The traces ------------------------------------------------------------------------------------------------


def board(scene: Scene) -> None:
    """Conversations: retries, open posts, inspections, links, paging, private membership and mailboxes."""

    async def steps(call: Caller) -> None:
        opened = {"title": "Ferry", "participants": ["planner", "worker", "person"], "request_id": "open-once"}
        made = await call("planner", "create_conversation", **opened)
        thread = made["conversation_id"]
        again = await call("planner", "create_conversation", **opened)
        assert (made["created"], again["created"], again["conversation_id"]) == (True, False, thread)
        await call.refused("idempotency_conflict", "planner", "create_conversation", **{**opened, "title": "Bus"})
        await call.refused("forbidden", "worker", "create_conversation", **{**opened, "request_id": "another"})

        here = {"conversation_id": thread}
        relayed = [{"source": "a visitor", "at": "2026-01-02T03:04:05+00:00", "text": "as told"}]
        post = {**here, "text": HOSTILE, "request_id": messages.new_request_id(), "attention": ["worker"]}
        post["relayed"] = relayed
        first = await call("planner", "send_message", **post)
        assert await call("planner", "send_message", **post) == {**first, "created": False}
        await call.refused("idempotency_conflict", "planner", "send_message", **{**post, "text": "another body"})

        async def send(who: str, text: str, **more: Any) -> str:
            return (await call(who, "send_message", **here, text=text, **more))["message_id"]

        asked = await send("planner", "Which ferry runs on Sunday?", resolution="open")
        other = await send("planner", "Which bus meets it?", resolution="open")
        chosen = {"message_id": asked, "resolution_seen": asked}
        seen = await call("worker", "inspect_open_post", **chosen)
        assert (await call("worker", "inspect_open_post", **chosen))["observation_id"] == seen["observation_id"]
        settles = {"reply_to": asked, "resolution": "resolve", "resolution_seen": asked}
        review = {"kind": "review", "message_id": asked}
        answer = await send("worker", "The nine o'clock", **settles, references=[review])
        # Whoever still holds the first opening can neither settle nor inspect the post.
        await call.refused("invalid_request", "person", "send_message", **here, text="At ten", **settles)
        await call.refused("invalid_request", "worker", "inspect_open_post", **chosen)
        reopens = {"reply_to": asked, "resolution": "reopen", "resolution_seen": answer}
        reopened = await send(
            "planner", "Not in winter", **reopens, references=[{"kind": "correction", "message_id": answer}]
        )
        fresh = await call("worker", "inspect_open_post", message_id=asked, resolution_seen=reopened)
        assert fresh["observation_id"] != seen["observation_id"]
        checked = await send("person", "I checked the timetable", references=[review])

        for order, expected in (("opened", [other, asked]), ("activity", [asked, other])):
            listed, cursor = [], None
            while not listed or cursor:
                page = await call("worker", "list_open_posts", limit=1, order=order, cursor=cursor)
                listed += [entry["message_id"] for entry in page["posts"]]
                cursor = page["next_cursor"]
            assert listed == expected, order
        sources, after = [], 0
        while after is not None:
            page = await call("worker", "list_references", message_id=asked, limit=1, after_seq=after)
            sources += [entry["message_id"] for entry in page["references"]]
            after = page["next_seq"]
        assert sources == [answer, checked]
        exact = await call("worker", "get_message", message_id=asked)
        assert exact["resolution"]["by"]["message_id"] == reopened
        assert [entry["message_id"] for entry in exact["referenced_by"]] == [checked]

        # An agent outside the thread learns nothing of it and leaves nothing in it.
        before = scene.rows()
        for code, tool, arguments in (
            ("not_a_participant", "read_history", here),
            ("not_a_participant", "send_message", {**here, "text": "Let me in"}),
            ("unknown_conversation", "list_open_posts", here),
            ("unknown_message", "get_message", {"message_id": asked}),
            ("unknown_message", "list_references", {"message_id": asked}),
            ("unknown_message", "inspect_open_post", {"message_id": asked, "resolution_seen": reopened}),
            ("forbidden", "add_participant", {**here, "participant": "auditor"}),
        ):
            await call.refused(code, "auditor", tool, **arguments)
        assert (await call("auditor", "list_conversations"))["conversations"] == []
        assert scene.rows() == before

        # What was said while the worker was out stays out of its reach after it returns.
        await call("planner", "remove_participant", **here, participant="worker")
        await call.refused("not_a_participant", "worker", "read_history", **here)
        await send("planner", "Said while the worker was out")
        await call("planner", "add_participant", **here, participant="worker")
        texts, seqs, after = [], [], 0
        while True:
            page = await call("worker", "read_history", **here, after_seq=after, limit=3)
            if not page["messages"]:
                break
            texts += [message["text"] for message in page["messages"]]
            seqs += [message["seq"] for message in page["messages"]]
            after = page["next_seq"]
        assert texts[0] == HOSTILE and "Said while the worker was out" not in texts and seqs == sorted(set(seqs))
        await call("worker", "read_history", **here, before_seq=after, limit=2)
        await call("worker", "read_history", **here, through_seq=4)

        # Each delivery is handed over once, whichever tool takes it.
        assert [one["text"] for one in (await call("worker", "read_messages", limit=1))["messages"]] == [HOSTILE]
        await call("planner", "send_message", to="worker", text="Direct and private")
        waited = await call("worker", "wait", timeout_seconds=0)
        assert [event["message"]["text"] for event in waited["events"]] == ["Direct and private"]
        assert (await call("worker", "wait", timeout_seconds=0))["events"] == []
        assert (await call("worker", "read_messages"))["unread"] == 0
        await call("person", "read_messages")
        await call.refused("unknown_role", "planner", "send_message", to="nobody", text="Hello?")

        second = await call("planner", "create_conversation", title="Bus", participants=["planner", "worker"])
        found, cursor = [], None
        while not found or cursor:
            page = await call("worker", "list_conversations", limit=1, cursor=cursor)
            found += [entry["conversation_id"] for entry in page["conversations"]]
            cursor = page["next_cursor"]
        assert found == [second["conversation_id"], thread]

    scene.serve(steps)


def guests(scene: Scene) -> None:
    """Guest identity: claims, bindings, quotas, a saved send, For You, topic grants, a mapped role and a rekey."""

    async def steps(call: Caller) -> None:
        made = await call("planner", "create_conversation", title="Ferry", participants=["planner", "worker"])
        here = {"conversation_id": made["conversation_id"]}
        welcome = (await call("planner", "send_message", **here, text="Two places left to check"))["message_id"]
        await call.refused("forbidden", "guest", "send_message", **here, text="Unbound")
        await call.refused("forbidden", "guest", "read_messages")
        seat = await call("guest", "claim_alias", name=SEAT, passphrase="a fictional phrase")
        for name in (SEAT, "swarm-oa1b2c3d-1", "planner"):  # a wrong passphrase, a confusable name and a role's
            await call.refused("forbidden", "guest", "claim_alias", name=name, passphrase="another phrase")
        bound = {"token": seat["binding_token"]}

        post = {**here, "text": "A finding", "reply_to": welcome}
        saved = {"request_id": messages.new_request_id()}
        sent = await call("guest", "send_message", **post, **saved, **bound)
        assert await call("guest", "send_message", **post, **saved, **bound) == {**sent, "created": False}
        await call.refused("forbidden", "guest", "send_message", to="planner", text="Psst", **bound)
        await call.refused("forbidden", "guest", "send_message", **post, token="not-a-binding")

        # A supervisor can ask about the saved send. An agent that cannot read the thread gets a bare unknown.
        asked = {"workspace": "north", "seat_alias": SEAT, "seat_code": seat["code"], **saved}
        asked["digest"] = receipts.send_digest(seat["alias_id"], post)
        found = await call("planner", "reconcile_send", **asked)
        assert (found["status"], found["message_id"]) == ("committed", sent["message_id"])
        unknown = {"status": "unknown"}
        assert await call("auditor", "reconcile_send", **asked) == unknown
        assert await call("planner", "reconcile_send", **{**asked, "digest": "0" * 64}) == unknown
        await call.refused("forbidden", "guest", "reconcile_send", **asked, **bound)

        assert (await call("guest", "read_for_you", **bound))["new"] == 1
        await call("planner", "send_message", **here, text="Thank you", reply_to=sent["message_id"])
        offered = await call("guest", "read_for_you", **bound)
        assert offered["new"] == 2 and "answers your 2" in json.dumps(offered)
        assert await call("guest", "read_for_you", received=offered["receipt"], **bound) == {"new": 0}

        await call("planner", "create_topic", path="project", members=["planner", "worker"])
        await call("planner", "create_topic", path="other")
        started = await call("guest", "create_conversation", title="From a seat", topic="project", **bound)
        assert started["participants"] == ["planner", "worker"]
        over = await call.refused("limit_exceeded", "guest", "create_conversation", title="2", topic="project", **bound)
        assert over["limit"] == "threads_per_alias"

        # A grant reaches its own topic for its own alias, until the owner ends it.
        await call.refused("forbidden", "guest", "create_topic", path="project/notes", **bound)
        proposal = scene.owner(grants.propose, SEAT, "project", list(grants.CAPABILITIES), True, 1)
        granted = scene.owner(grants.authorize, proposal["id"], proposal["digest"])
        held = {**bound, "grant_token": granted["grant_key"]}
        heron = await call("guest", "claim_alias", name="heron", passphrase="a heron's phrase")
        borrowed = {**held, "token": heron["binding_token"]}
        await call("guest", "create_topic", path="project/notes", **held)
        await call.refused("forbidden", "guest", "create_topic", path="other/notes", **held)
        await call.refused("forbidden", "guest", "create_topic", path="project/mine", **borrowed)
        moved = {"conversation_id": started["conversation_id"], "topic": "project/notes"}
        assert (await call("guest", "set_topic", **moved, **held))["changed"]
        page = {"topic": "project/notes", "name": "places", "body": "Ferry, bus", "expected_revision": 0}
        await call("guest", "edit_reference", **page, **held)
        await call.refused("stale_revision", "guest", "edit_reference", **{**page, "body": "Bus"}, **held)
        rename = {"path": "project", "new_path": "trip"}
        await call.refused("invalid_request", "planner", "rename_topic", **rename)
        await call("planner", "rename_topic", **rename, acknowledge_topic_grants=[granted["id"]])
        scene.owner(grants.revoke, granted["id"], "the work is done")
        after = {**page, "topic": "trip/notes", "expected_revision": 1}
        await call.refused("forbidden", "guest", "edit_reference", **after, **held)

        # An enrolled role's proof acts as that role on a guest login, and only until its mapping ends.
        config = scene.host.config
        for _ in range(2):  # a second arm takes the place of the first
            scene.owner(aliases.arm_enrol, config, "worker")
        mapped = await call("worker", "claim_alias", name="worker", passphrase="a worker's phrase")
        assert mapped["effective_role"] == "worker"
        acting = {"token": mapped["binding_token"]}
        await call("guest", "read_messages", **acting)
        await call.refused("forbidden", "worker", "read_messages", **acting)
        scene.owner(aliases.bind_events, {"kind": "oauth", "grant": "grant-1"}, mapped)
        assert scene.owner(aliases.sweep_events_targets, config) == 1  # no such login is live
        scene.owner(aliases.unmap_alias, "worker")
        await call.refused("forbidden", "guest", "read_messages", **acting)

        for _ in range(2):
            scene.owner(aliases.arm_rekey, SEAT)
        renewed = await call("guest", "claim_alias", name=SEAT, passphrase="a newer phrase")
        assert renewed["alias_id"] == seat["alias_id"]
        await call.refused("forbidden", "guest", "read_for_you", **bound)
        await call("guest", "read_for_you", token=renewed["binding_token"])

        for number in range(7):
            await call("guest", "send_message", **here, text=f"Note {number}", token=heron["binding_token"])
        noisy = {**here, "text": "One more", "token": heron["binding_token"]}
        assert (await call.refused("limit_exceeded", "guest", "send_message", **noisy))["limit"] == "posts_per_alias"
        with scene.connection() as conn:
            conn.execute("UPDATE alias_bindings SET expires_at = 0")
        await call.refused("forbidden", "guest", "read_for_you", token=heron["binding_token"])

    scene.serve(steps)
    with scene.connection() as conn:
        events = conn.execute("SELECT event, actor, detail FROM topic_grant_events ORDER BY at, event").fetchall()
        scene.note("grant events", [dict(row) for row in events])


def documents(scene: Scene) -> None:
    """Topics, reference documents, wiki pages, their history and the change log."""

    async def steps(call: Caller) -> None:
        for path in ("project", "project-two", "project/notes"):
            await call("planner", "create_topic", path=path, request_id=f"make-{path}")
        again = await call("planner", "create_topic", path="project", request_id="make-project")
        assert again["created"] is False
        await call.refused("invalid_request", "planner", "create_topic", path="project")
        await call.refused("invalid_request", "planner", "create_topic", path="absent/notes")
        await call.refused("forbidden", "worker", "create_topic", path="mine")
        both = {"participants": ["planner", "worker"]}
        inside = await call("planner", "create_conversation", title="In", topic="project/notes", **both)
        await call("planner", "create_conversation", title="Beside", topic="project-two", **both)
        listed = (await call("worker", "list_conversations", topic="project"))["conversations"]
        assert [one["conversation_id"] for one in listed] == [inside["conversation_id"]]
        # Paths sort by their bytes: a hyphen comes before a slash whatever the server's locale says.
        topics = (await call("worker", "list_topics"))["topics"]
        assert [one["path"] for one in topics] == ["project", "project-two", "project/notes"]
        await call("planner", "update_topic", path="project", title="The project", members=["planner", "worker"])
        assert (await call("planner", "rename_topic", path="project", new_path="trip"))["subtopics"] == 1
        await call.refused("unknown_topic", "worker", "get_topic", path="project")
        assert (await call("worker", "get_topic", path="trip"))["subtopics"] == ["trip/notes"]
        where = {"conversation_id": inside["conversation_id"]}
        await call("planner", "set_topic", **where, topic="project-two")
        await call("planner", "set_topic", **where, topic=None)

        page = {"topic": "trip/notes", "name": "places"}
        first = {**page, "body": "Ferry", "expected_revision": 0, "request_id": "first-edit"}
        await call("planner", "edit_reference", **first)
        await call("planner", "edit_reference", **page, body="Ferry, bus", expected_revision=1)
        assert (await call("planner", "edit_reference", **first))["created"] is False
        await call.refused("idempotency_conflict", "planner", "edit_reference", **{**first, "body": "Bus"})
        stale = {**first, "request_id": "late-edit"}
        assert (await call.refused("stale_revision", "planner", "edit_reference", **stale))["current_revision"] == 2
        await call.refused("forbidden", "worker", "edit_reference", **stale)
        assert (await call("worker", "read_reference", **page, revision=1))["body"] == "Ferry"
        await call.refused("unknown_reference", "worker", "read_reference", **page, revision=3)
        await call("worker", "read_reference", topic="trip/notes")
        past = await call("worker", "reference_history", **page, limit=1)
        await call("worker", "reference_history", **page, limit=1, after_revision=past["next_revision"])

        text = "Zürich ≥ 3\nSee [[ops]]\n"
        for path in ("ops/deploys", "ops-two", "ops"):
            await call("worker", "edit_wiki", path=path, body=text, expected_revision=0, request_id=path)
        assert (await call("worker", "read_wiki", path="ops"))["size"] == len(text.encode())
        second = {"path": "ops", "body": text + "More\n", "expected_revision": 1}
        await call("planner", "edit_wiki", **second)
        assert (await call.refused("stale_revision", "worker", "edit_wiki", **second))["current_revision"] == 2
        retried = await call("worker", "edit_wiki", path="ops", body=text, expected_revision=0, request_id="ops")
        assert (retried["created"], retried["revision"]) == (False, 1)
        await call("worker", "read_wiki", path="ops", since_revision=1)
        restored = await call("worker", "restore_wiki", path="ops", revision=1, expected_revision=2)
        assert (restored["revision"], restored["restored_from"]) == (3, 1)
        assert (await call("auditor", "read_wiki", path="ops"))["body"] == text
        await call("worker", "wiki_history", path="ops", after_revision=1, limit=1)
        await call.refused("unknown_wiki_page", "worker", "read_wiki", path="absent")
        paths, after = [], None
        while not paths or after:
            listing = await call("worker", "list_wiki", limit=1, after=after)
            paths += [one["path"] for one in listing["pages"]]
            after = listing["next_after"]
        assert paths == ["ops", "ops-two", "ops/deploys"]
        under = await call("worker", "list_wiki", prefix="ops")
        assert [one["path"] for one in under["pages"]] == ["ops", "ops/deploys"]
        # The shared layers are files of their own on either engine, and never reach the workspace's pages.
        shared = {"path": "shared", "body": "For every workspace", "expected_revision": 0}
        await call("worker", "edit_wiki", **shared, layer="general")
        await call.refused("unknown_wiki_page", "worker", "read_wiki", path="shared")
        await call.refused("forbidden", "worker", "create_workspace", workspace="south")
        await call.refused("invalid_request", "planner", "create_workspace", workspace="south", port=9000)
        with datadir.checked_parent(scene.host.config.data_dir.parent) as fd:
            fcntl.flock(fd, fcntl.LOCK_EX)
            await call.refused("workspace_busy", "planner", "create_workspace", workspace="south")
        assert (await call("planner", "create_workspace", workspace="south"))["created"]
        await call.refused("workspace_exists", "planner", "create_workspace", workspace="south")
        # The same connection still sees the source workspace's local page.
        assert (await call("planner", "read_wiki", path="ops"))["body"] == text

    scene.serve(steps)
    south = scene.host.config.data_dir.parent / "south"
    with store.connection(south / "baton.db", read_only=True) as empty:
        assert empty.execute("SELECT COUNT(*) FROM conversations").one()[0] == 0
    with scene.connection() as conn:
        moves = conn.execute(
            "SELECT operation, actor, grant_id, before, after FROM topic_changes ORDER BY at, operation, after"
        )
        scene.note("topic history", [dict(row) for row in moves.fetchall()])
        conversation = conn.execute("SELECT id FROM conversations WHERE title = 'Beside'").one()[0]
        for number in range(3):
            say(conn, scene.host.config, conversation, f"Note {number}", sender="worker")
        kept, cursor = [], None
        while True:
            page = scene.note("changes", changes.read(conn, changes.Scope.ALL, cursor=cursor, limit=2))
            if not page["entries"]:
                break
            kept += [entry["revision"] for entry in page["entries"]]
            cursor = page["next_cursor"]
        assert kept == [1, 2, 3]
        lost = scene.note("changes", attempt(changes.read, conn, changes.Scope.ALL, cursor=f"{'0' * 32}:1"))
        assert lost["error"] == "cursor_expired"


def workers(scene: Scene) -> None:
    """Goal-scoped workers: their own tools, checkpoints, one peer question, reviewed results and revocation."""

    async def steps(call: Caller) -> None:
        issued = {}
        for member, peer in (("one", "two"), ("two", "one")):
            scene.host.tokens[member], digest = auth.new_worker_token()
            issued[member] = {
                "goal_id": "count-ferries",
                "member_id": member,
                "assignment_id": f"part-{member}",
                "objective": "Count the fictional ferries.",
                "allowed_actions": ["checkpoint", "submit_result", "peer_question"],
                "intended_deliverable": "A count",
                "acceptance_check": "It names the count",
                "reviewer": "worker",
                "contact": peer,
                "membership_token_digest": digest,
                "request_id": f"issue-{member}",
            }
            await call("planner", "provision_assignment", **issued[member])
        assert (await call("planner", "provision_assignment", **issued["one"]))["replayed"] is True
        await call.refused("forbidden", "worker", "provision_assignment", **issued["one"])
        assert (await call("one", "whoami"))["error"]  # a worker has its assignment tools and no others

        saved = {"checkpoint": "two counted", "expected_checkpoint_revision": 0, "request_id": "save-1"}
        await call("one", "checkpoint_assignment", **saved)
        assert (await call("one", "checkpoint_assignment", **saved))["replayed"] is True
        await call.refused("stale_revision", "one", "checkpoint_assignment", **{**saved, "request_id": "save-2"})
        await call("one", "ask_assignment_peer", question="Do you count the night ferry?", request_id="ask")
        await call.refused("idempotency_conflict", "one", "ask_assignment_peer", question="And the bus?")
        await call("two", "answer_assignment_peer", answer="Yes")
        assert (await call("one", "read_my_assignment"))["peer_questions"]["outgoing"]["answer"] == "Yes"

        artifact = {"kind": "git", "repository": "example/ferries", "commit": "1" * 40}
        result = {"artifact": artifact, "evidence": "Three ferries", "expected_submission_revision": 0}
        first = (await call("one", "submit_assignment_result", **result, request_id="result-1"))["submission"]
        await call.refused("stale_revision", "one", "submit_assignment_result", **result)
        mine = {"submission_id": first["submission_id"]}
        await call.refused("forbidden", "planner", "read_assignment_result", **mine)
        assert (await call("worker", "list_my_pending_reviews"))["pending"][0]["assignment_id"] == "part-one"
        again = {"verdict": "changes_requested", "correction": "Name them", "expected_submission_revision": 1}
        await call("worker", "review_assignment_result", **mine, **again)
        result = {**result, "evidence": "Named", "expected_submission_revision": 1}
        second = (await call("one", "submit_assignment_result", **result))["submission"]
        accept = {"verdict": "accepted", "expected_submission_revision": 2}
        await call.refused("stale_revision", "worker", "review_assignment_result", **mine, **accept)
        await call("worker", "review_assignment_result", submission_id=second["submission_id"], **accept)
        assert (await call("worker", "list_my_pending_reviews"))["pending"] == []
        assert (await call("one", "read_my_assignment"))["verdict"]["status"] == "accepted"
        assert len((await call("worker", "read_messages"))["messages"]) == 2  # one notice for each result

        await call("planner", "revoke_assignment", member_id="one")
        rows = scene.rows()
        await call.refused("invalid_token", "one", "read_my_assignment")
        await call.refused("invalid_token", "one", "checkpoint_assignment", **{**saved, "request_id": "save-3"})
        assert scene.rows() == rows

    scene.serve(steps)


def background(scene: Scene) -> None:
    """Jobs, wakes and reminders on a moved clock, the summary archive, and a published graph with its reads."""
    config, clock, woken = scene.host.config, Clock(), Recorder(False)
    scene.patch.setattr(wakes, "_now", clock)
    sweeper = wakes.Dispatcher(config, woken)
    with scene.connection() as conn:
        opened = {"request_id": "job-once", "actor": "planner", "title": "Count ferries"}
        made = scene.note("job", Job.create(conn, config.jobs, **opened))
        assert scene.note("job", Job.create(conn, config.jobs, **opened)) == {**made, "created": False}
        job = Job(conn, made["job_id"])
        step = {"actor": "worker", "expected_revision": 1, "request_id": messages.new_request_id()}
        scene.note("move", job.move(config.jobs, "working", **step))
        assert scene.note("move", job.move(config.jobs, "working", **step))["created"] is False
        for state, revision, code in (("done", 1, "stale_revision"), ("open", 2, "illegal_transition")):
            late = scene.note("move", attempt(job.move, config.jobs, state, actor="worker", expected_revision=revision))
            assert late["error"] == code
        messages.send(conn, sender="planner", recipient="worker", text="About the job", job_id=job.id)
        page = scene.note("job events", job.read_events(limit=2))
        rest = scene.note("job events", job.read_events(after_seq=page["next_seq"]))
        assert [event["seq"] for event in page["events"] + rest["events"]] == [1, 2, 3]
        scene.note("jobs", jobs.list_jobs(conn, state="working", waiting_on="worker"))

        # The first wake fails and is retried. An unread message is reminded of once, and a read ends that.
        tried = [sweeper.pass_once()]
        for seconds in (61, 240):
            clock.advance(seconds)
            tried.append(sweeper.pass_once())
        scene.note("inbox", messages.read(conn, "worker", config=config))
        clock.advance(1200)
        assert [*tried, sweeper.pass_once()] == [3, 1, 1, 0]

        # A thread over its limit refuses the post and tells the escalation role once.
        strict = replace(config.conversations, max_messages_per_hour=2, escalation_role="worker")
        narrow = replace(config, conversations=strict)
        both = {"actor": "planner", "participants": ["planner", "worker"]}
        busy = conversations.create(conn, narrow, title="Busy", **both)["conversation_id"]
        for number in range(4):
            sent = attempt(conversations.send, conn, narrow, sender="planner", conversation_id=busy, text=f"{number}")
            assert scene.note("busy", sent).get("error") == (None if number < 2 else "conversation_rate_limited")
        assert sweeper.pass_once() == 1
        scene.note("wakes", woken.calls)
        states = conn.execute("SELECT role, key, status, attempts FROM wakes ORDER BY role, key").fetchall()
        scene.note("wake states", [dict(row) for row in states])

        # An archived summary is shown while its reader can still read what it cites.
        event = conn.execute("SELECT pos, data FROM events WHERE kind = 'message' ORDER BY pos LIMIT 1").one()
        cited = [{"pos": event["pos"], "message_id": json.loads(event["data"])["message_id"]}]
        kept = archive.SummaryArchive(config)
        for role in ("worker", "auditor", "worker"):  # the last is a retry
            scene.note("archive", kept.save("desk", summary(role, f"for-{role}", source_refs=cited)))
        for role, count in (("worker", 1), ("auditor", 0), ("planner", 0)):
            page = scene.note("archive page", kept.page_for(Agent(conn, config, role)))
            assert len(page["items"]) == count, role

        thread = conversations.create(conn, config, title="Format", **both)["conversation_id"]
        for index, text in enumerate(TEXTS):
            say(conn, config, thread, text, sender=("planner", "worker")[index % 2])
        scene.note("dirty", derived.dirty(conn, config, "alpha"))
        published = build_graph(conn, config, thread, scene.base)
        scene.note("published", {name: published[name] for name in ("created", "versions", "covered_through_seq")})
        scene.note("dirty", derived.dirty(conn, config, "alpha"))

    async def reads(call: Caller) -> None:
        here = {"conversation_id": thread}
        graph = await call("worker", "read_graph", **here, state="all")
        assert [strand["id"] for strand in graph["items"]] == ["S1", "S2"]
        opened = {**here, "snapshot_id": graph["snapshot_id"]}
        await call("worker", "read_graph_strand", **opened, strand_id="S1")
        await call("worker", "read_graph_statement", **opened, statement_id="4-1")
        assert len((await call("worker", "read_artifacts", **here))["artifacts"]) == 1
        assert (await call("worker", "read_context", **here))["covered_through_seq"] == 5
        await call.refused("graph_unavailable", "auditor", "read_graph", **here)
        assert (await call("auditor", "read_artifacts", **here))["artifacts"] == []
        await call.refused("not_a_participant", "auditor", "read_context", **here)

    scene.serve(reads)


def disabled(scene: Scene) -> None:
    """An account that ended: a revoked login, and a mapped alias whose role left or no longer acts."""
    config, tokens = scene.host.config, scene.host.config.tokens
    scene.owner(aliases.arm_enrol, config, "worker")
    acting = {}

    async def enrol(call: Caller) -> None:
        await call("planner", "send_message", to="worker", text="Kept for the worker")
        mapped = await call("worker", "claim_alias", name="worker", passphrase="a worker's phrase")
        acting["token"] = mapped["binding_token"]
        assert (await call("guest", "read_messages", limit=1, **acting))["messages"]

    scene.serve(enrol)
    rows = scene.rows()
    auth.revoke_token(config, "auditor")

    async def ended(call: Caller) -> None:
        await call.refused("invalid_token", "auditor", "list_conversations")
        await call.refused("invalid_token", "worker", "read_messages")
        await call.refused("forbidden", "guest", "read_messages", **acting)
        if "worker" not in scene.host.config.roles:
            await call.refused("unknown_role", "planner", "send_message", to="worker", text="Are you there?")

    without = {name: role for name, role in config.roles.items() if name != "worker"}
    for roles in (without, {**without, "worker": Role(name="worker", display_only=True)}):
        live = tuple(entry for entry in tokens if entry.role != "worker")
        scene.host.config = replace(config, roles=roles, tokens=live)
        scene.serve(ended)
        with scene.connection() as conn:
            shown = attempt(
                archive.SummaryArchive(scene.host.config).page_for, Agent(conn, scene.host.config, "worker")
            )
        assert scene.note("archive page", shown)["error"] == "forbidden"
        assert scene.rows() == rows

    # The binding was refused, not spent: the role finds its place as it left it once it is back.
    scene.host.config = config

    async def returned(call: Caller) -> None:
        assert (await call("guest", "read_messages", after_seq=0, **acting))["messages"]

    scene.serve(returned)


TRACES = (board, guests, documents, workers, background, disabled)


@pytest.mark.parametrize("trace", TRACES, ids=lambda trace: trace.__name__)
def test_a_trace_answers_and_stores_the_same_on_both_engines(
    trace: Callable[[Scene], None], service: Service, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = installed(service)
    transcripts = []
    for engine in ("sqlite", "postgres"):
        base = tmp_path / engine
        base.mkdir(mode=0o700)
        with monkeypatch.context() as patch:
            if engine == "postgres":
                route(patch, runtime)
            scene = Scene(base, patch)
            trace(scene)
            scene.note("rows", scene.rows())
            audit = scene.host.config.audit_path
            scene.note("audit", [json.loads(line) for line in audit.read_text().splitlines()])
        # The PostgreSQL run never fell back to a file.
        assert scene.host.config.db_path.exists() == (engine == "sqlite")
        transcripts.append(scene.lines)
    for expected, found in zip(*transcripts, strict=True):
        assert found == expected


def test_a_restricted_seat_works_on_postgres_and_only_inside_its_policy(
    service: Service, workspace: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real launch: the launcher, the seat's own bridge process and its client, against a host over HTTP."""
    runtime = installed(service)
    route(monkeypatch, runtime)
    north = workspace("north")
    made = as_role(north, "planner", "create_conversation", title="Ferry", participants=["planner", "worker"])
    here = {"conversation_id": made["conversation_id"]}
    asked = as_role(north, "planner", "send_message", **here, text="Which ferry runs?", resolution="open")["message_id"]
    stray = as_role(north, "planner", "send_message", **here, text="An unrelated note")["message_id"]
    narrow = Policy(
        "rules-1",
        tools=["whoami", "get_message", "inspect_open_post", "send_message"],
        send_fields=["reply_to", "references"],
        conversation=here["conversation_id"],
        parents=[asked],
        messages=[asked],
        reviews=[asked],
    )
    review = [{"kind": "review", "message_id": asked}]
    outside = {
        "another parent": ("send_message", {"text": "outside", "reply_to": stray}),
        "a resolution": ("send_message", {"text": "outside", "reply_to": asked, "resolution": "resolve"}),
        "another post": ("get_message", {"message_id": stray}),
        "a tool left out": ("read_history", here),
        "a tool no seat has": ("claim_alias", {"name": "x", "passphrase": "y"}),
    }
    inside = {
        "read": ("get_message", {"message_id": asked}),
        "inspect": ("inspect_open_post", {"message_id": asked, "resolution_seen": asked}),
        "answer": ("send_message", {"text": "The nine o'clock", "reply_to": asked, "references": review}),
    }
    probe, record = Probe(tmp_path / "notes", {"1": {**outside, **inside}}), tmp_path / "record"
    work = {"id": "check-1", "version": 1, "task": "Check the ferry", "targets": [asked]}
    report = launcher.launch(
        north.base,
        north.tokens["guest"],
        workspace="north",
        provider="probe",
        client=probe,
        model="m",
        assignments=assignments_file(tmp_path / "tasks.json", "north", work),
        goal="Answer the open question",
        record=str(record),
        adapter=Supervisor({"check-1": narrow}),
    )
    assert (report["requested"], report["completed"]) == (1, 1)
    answers = probe.note(report["seats"][0]["alias"])["answers"]
    assert all("is_error" in answers[name] for name in outside), answers
    assert answers["read"]["text"] == "Which ferry runs?" and answers["answer"]["created"] is True
    sent = answers["answer"]["message_id"]

    with open_workspace(runtime) as conn:
        posts = conn.execute("SELECT id, alias, reply_to FROM posts WHERE sender = 'guest'").fetchall()
        assert [tuple(post) for post in posts] == [(sent, report["seats"][0]["alias"], asked)]
        looked = conn.execute("SELECT id, kind, post_id FROM post_inspections").fetchall()
        assert [tuple(row) for row in looked] == [(answers["inspect"]["observation_id"], "alias", asked)]
        links = conn.execute("SELECT source_post_id, target_post_id FROM post_references").fetchall()
        assert [tuple(link) for link in links] == [(sent, asked)]
    [seat] = receipts.inspect(record)["seats"]
    [saved] = seat["sends"]
    assert (saved["status"], saved["message_id"]) == ("confirmed", sent)
    question = {"workspace": "north", "seat_alias": seat["alias"], "seat_code": seat["code"]}
    question |= {"request_id": saved["request_id"], "digest": saved["digest"]}
    assert as_role(north, "planner", "reconcile_send", **question)["message_id"] == sent
    assert as_role(north, "auditor", "reconcile_send", **question) == {"status": "unknown"}
    assert not north.config.db_path.exists()
