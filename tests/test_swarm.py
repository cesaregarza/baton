"""`baton swarm launch` against real local hosts, with a fake `codex` that speaks MCP to the seat's own bridge.

Everything is synthetic: throwaway tokens, temporary workspaces, and model clients that are small scripts.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, asynccontextmanager, closing
from datetime import timedelta
from http.client import HTTPConnection
from pathlib import Path

import anyio
import pytest
from conftest import Host, free_port
from mcp import types
from mcp.client.session import ClientSession
from server_support import bound_listener, running_host
from topic_backing import back_topics

from baton import auth, config, datadir, remote
from baton.app import guard
from baton.cli import swarm as swarm_cli
from baton.cli.main import _parser, main
from baton.clients import native
from baton.clients.native import CODEX_CATALOG_CLEARED
from baton.database import connection
from baton.errors import BatonError, Forbidden
from baton.messages import content as message_content
from baton.swarm import assignments, bridge, journal, launcher, queue, receipts, recovery
from baton.swarm.adapter import Recovery
from baton.swarm.providers import PROVIDERS, Codex, Turn
from baton.swarm.readings import Readings

# A stand-in for the Codex CLI. It lists a model catalog whose entries add tools, as the real client's do. For
# `exec` it reads its catalog and MCP server from the same `-c` overrides the real client takes, does what the
# last line of its prompt says, and prints Codex's JSON events.
FAKE_CODEX = r"""
import json, os, sys, time, tomllib
from pathlib import Path

here = Path(__file__).parent
argv = sys.argv[1:]
if argv == ["debug", "models"]:
    adds_tools = {
        "tool_mode": "code",
        "multi_agent_version": 2,
        "experimental_supported_tools": ["spawn_agent"],
        "apply_patch_tool_type": "freeform",
    }
    models = [{"slug": slug, "context_window": 1000, **adds_tools} for slug in ("gpt-6-sol", "gpt-6-luna")]
    models[0]["supported_reasoning_levels"] = [{"effort": "high"}, {"effort": "low"}]
    print(json.dumps({"models": models}))
    sys.exit(0)
prompt = sys.stdin.read()
goal = prompt.rstrip().rsplit("\n", 1)[-1]
overrides = {}
for flag, value in zip(argv, argv[1:]):
    if flag == "-c":
        key, _, raw = value.partition("=")
        overrides[key] = tomllib.loads("v = " + raw)["v"]


def emit(**event):
    print(json.dumps(event), flush=True)


emit(type="thread.started", thread_id="synthetic")
emit(type="turn.started")
if goal == "hang":
    (here / "hung.tmp").write_text(str(os.getpid()))
    (here / "hung.tmp").rename(here / "hung")
    time.sleep(600)

import anyio
from mcp import Client, StdioServerParameters, stdio_client

command, args = overrides["mcp_servers.baton.command"], overrides["mcp_servers.baton.args"]
seen = []


def value(result):
    seen.append(result.model_dump_json())
    if result.is_error:
        return {"is_error": result.content[0].text}
    if result.structured_content is not None:
        return result.structured_content.get("result", result.structured_content)
    return json.loads(result.content[0].text)


async def work():
    async with Client(stdio_client(StdioServerParameters(command=command, args=args))) as baton:
        tools = {tool.name: tool.input_schema for tool in (await baton.list_tools()).tools}
        me = value(await baton.call_tool("whoami", {"token": "someone-else's-binding"}))
        listed = value(await baton.call_tool("list_conversations", {"topic": "restaurants"}))
        thread = (listed["conversations"] if isinstance(listed, dict) else listed)[0]["conversation_id"]
        posts = value(await baton.call_tool("read_history", {"conversation_id": thread}))["messages"]
        text = me["alias"] + " read " + str(len(posts)) + " earlier posts"
        post = {"conversation_id": thread, "text": text, "resolution": "open"}
        if posts:  # the seat's post also reviews the thread's first post, and is found and fetched from it
            post["references"] = [{"kind": "review", "message_id": posts[0]["message_id"]}]
        sent = value(await baton.call_tool("send_message", post))
        reviews = []
        if posts:
            found = value(await baton.call_tool("list_references", {"message_id": posts[0]["message_id"]}))
            mine = [entry for entry in found.get("references", []) if entry["message_id"] == sent.get("message_id")]
            fetched = [value(await baton.call_tool("get_message", {"message_id": e["message_id"]})) for e in mine]
            reviews = [(entry["kind"], one.get("text") == text) for entry, one in zip(mine, fetched)]
        open_posts = value(await baton.call_tool("list_open_posts", {"conversation_id": thread}))["posts"]
        page ={"path": me["alias"], "body": "shared by " + me["alias"], "expected_revision": 0, "layer": "general"}
        proofs = ("token", "grant_token")
        return {
            "alias": me["alias"],
            "workspace": me["workspace"],
            "tools": sorted(tools),
            "proof_arguments": sorted(
                name
                for name, schema in tools.items()
                if any(proof in schema["properties"] or proof in schema.get("required", []) for proof in proofs)
            ),
            "earlier": [post["text"] for post in posts],
            "sent": sent.get("created"),
            "reviews": reviews,
            "left_open": [found["alias"] for found in open_posts if found["message_id"] == sent.get("message_id")],
            "topics": [topic["path"] for topic in value(await baton.call_tool("list_topics", {}))["topics"]],
            "started": value(
                await baton.call_tool("create_conversation", {"title": "From " + me["alias"], "topic": "upkeep"})
            ),
            "for_you": value(await baton.call_tool("read_for_you", {})),
            "local_page": value(await baton.call_tool("read_wiki", {"path": "notes"})).get("body"),
            "operator_page": value(await baton.call_tool("read_wiki", {"path": "notes", "layer": "operator"})),
            "shared_edit": value(await baton.call_tool("edit_wiki", page)).get("revision"),
            "not_offered": value(await baton.call_tool("claim_alias", {"name": "x", "passphrase": "y"})),
        }


async def steps(plan):
    # "receipts 1=send,twice 2=quiet": what each seat number does, or `all` for every seat.
    async with Client(stdio_client(StdioServerParameters(command=command, args=args))) as baton:
        seat = value(await baton.call_tool("whoami", {}))["alias"].rsplit("-", 1)[1]
        listed = value(await baton.call_tool("list_conversations", {"topic": "restaurants"}))
        thread = (listed["conversations"] if isinstance(listed, dict) else listed)[0]["conversation_id"]
        post = {"conversation_id": thread, "text": "synthetic post body"}
        for step in plan.get(seat, plan.get("all", "")).split(","):
            if step == "send":
                await baton.call_tool("send_message", post)
            elif step == "twice":  # the model retries with a request ID of its own
                chosen = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-chosen-by-the-model"
                answers = [value(await baton.call_tool("send_message", {**post, "request_id": chosen})) for _ in "12"]
                (here / "twice.json").write_text(json.dumps(answers))
            elif step == "refused":
                await baton.call_tool("send_message", {**post, "conversation_id": "conv_not_on_this_board"})
            elif step == "hang":
                (here / "hung.tmp").write_text(str(os.getpid()))
                (here / "hung.tmp").rename(here / "hung")
                time.sleep(600)


async def assigned():
    # A seat with an assignment waits until two seats have begun, reads each target by its exact ID and posts
    # once. Its post names no assignment, and reviews its first readable target only when its task says Review.
    import re

    name, version, task = re.search(r"\nYour assignment (\S+), version (\d+):\n(.*)\n", prompt).groups()
    targets = re.findall(r"msg_[a-f0-9]{16}", prompt.partition("\nTargets")[2])
    async with Client(stdio_client(StdioServerParameters(command=command, args=args))) as baton:
        alias = value(await baton.call_tool("whoami", {}))["alias"]
        (here / ("began-" + alias)).touch()
        deadline = time.monotonic() + 60
        while len(list(here.glob("began-*"))) < 2 and time.monotonic() < deadline:
            await anyio.sleep(0.05)
        listed = value(await baton.call_tool("list_conversations", {"topic": "restaurants"}))
        thread = (listed["conversations"] if isinstance(listed, dict) else listed)[0]["conversation_id"]
        read = [value(await baton.call_tool("get_message", {"message_id": target})).get("text") for target in targets]
        post = {"conversation_id": thread, "text": "synthetic finding"}
        readable = [target for target, text in zip(targets, read) if text is not None]
        if "Review" in task and readable:
            post["references"] = [{"kind": "review", "message_id": readable[0]}]
        sent = value(await baton.call_tool("send_message", post))
    note = {
        "id": name,
        "version": version,
        "alias": alias,
        "prompt": prompt,
        "read": read,
        "together": len(list(here.glob("began-*"))),
        "message_id": sent.get("message_id"),
    }
    with open(here / "assigned.jsonl", "a") as log:
        log.write(json.dumps(note) + "\n")


async def survey():
    async with Client(stdio_client(StdioServerParameters(command=command, args=args))) as baton:
        target_id = prompt.split("Targets, possibly unavailable: ")[1].split()[0]
        first = value(await baton.call_tool("get_message", {"message_id": target_id}))
        target = {"conversation_id": first["conversation_id"]}
        after = 0
        for _ in range(4):
            page = value(await baton.call_tool("read_history", {**target, "after_seq": after, "limit": 2}))
            if not page["messages"]:
                break
            last = page["messages"][-1]
            after = page["next_seq"]
        assert after == 5
        sent = value(await baton.call_tool("send_message", {
            **target, "reply_to": first["message_id"], "text": "Checked " + last["text"]
        }))
        assert sent["created"]
        (here / "answered.tmp").write_text(overrides["model_reasoning_effort"])
        (here / "answered.tmp").rename(here / "answered")
        time.sleep(60)


if "Your assignment survey," in prompt:
    anyio.run(survey)
    sys.exit(1)
if "\nYour assignment " in prompt:
    anyio.run(assigned)
    emit(type="turn.completed", usage={})
    sys.exit(0)
if goal.startswith("receipts "):
    anyio.run(steps, dict(part.split("=") for part in goal.split()[1:]))
    emit(type="turn.completed", usage={})
    sys.exit(0)
record = anyio.run(work)
seat_file = Path(args[-1])
secrets = [json.loads(seat_file.read_text())[key] for key in ("bearer", "binding")]
given = json.dumps([sys.argv, dict(os.environ), prompt, seen])
record |= {
    "leaked": any(secret in given for secret in secrets),
    "seat_file": str(seat_file),
    "seat_file_mode": oct(seat_file.stat().st_mode & 0o777),
    "environment": sorted(os.environ),
    "argv": argv,
    "overrides": {key: value for key, value in overrides.items() if not key.startswith("mcp_servers")},
    "catalog": json.loads(Path(overrides["model_catalog_json"]).read_text()),
    "prompt": prompt,
    "cwd_files": os.listdir("."),
}
with open(here / "seats.jsonl", "a") as log:
    log.write(json.dumps(record) + "\n")
# Around the one terminal: a tool listing given twice, a kind no adapter knows, commentary and a wrapper's line.
for _ in "12":
    emit(type="item.completed", item={"type": "mcp_tool_list", "server": "baton"})
emit(type="synthetic.novel", event={"type": "turn.failed"})
emit(type="item.completed", item={"type": "agent_message", "text": "done"})
emit(type="turn.completed", usage={"input_tokens": 11, "output_tokens": "unmeasured"})
emit(type="item.completed", item={"type": "agent_message", "text": "said after the turn"})
print("synthetic wrapper: client exited")
"""


@pytest.fixture(autouse=True)
def isolate_queue(monkeypatch):
    monkeypatch.delenv(queue.DIRECTORY_ENV, raising=False)
    monkeypatch.delenv(queue.LABEL_ENV, raising=False)


@pytest.fixture
def shared_queue(tmp_path, monkeypatch):
    path = tmp_path / "queue"
    path.mkdir(mode=0o700)
    limit = path / "limit"
    limit.write_text("2\n")
    limit.chmod(0o600)
    monkeypatch.setenv(queue.DIRECTORY_ENV, str(path))
    return path


@pytest.fixture
def workspace(tmp_path):
    """Start a real host serving one named workspace under a shared root; it stops when the test ends."""
    servers = ExitStack()

    def start(
        name: str,
        swarm_goal: str | None = None,
        profiles: dict[str, str] | None = None,
        board_access: bool = True,
        **aliases: int,
    ) -> Host:
        listener = servers.enter_context(bound_listener())
        port = listener.getsockname()[1]
        made = {role: auth.new_token() for role in ("planner", "worker", "auditor", "guest")}
        tokens = [{"role": role, "sha256": entry[1]} for role, entry in made.items()]
        settings = {"root": "lab", "name": name}
        if swarm_goal:
            settings["swarm_goal"] = swarm_goal
        if profiles:
            settings["swarm_profiles"] = "jobs.yaml"
            for login, profile in profiles.items():
                made[login] = auth.new_token()
                tokens.append({"role": "guest", "sha256": made[login][1], "swarm_profile": profile})
        cfg = config.parse(
            {
                "host": {"public_url": f"http://127.0.0.1:{port}", "listen_port": port},
                "workspace": settings,
                "roles": {
                    "planner": {"can_create_conversations": True},
                    "worker": {},
                    "auditor": {},  # a persistent agent that is in no thread
                    "guest": {"can_view_all_conversations": board_access},
                },
                "auth": {"tokens": tokens},
                "conversations": {"enabled": True},
                "search": {"enabled": True},
                "wiki": {"enabled": True},
                "for_you": {"enabled": True},
                "aliases": aliases,
            },
            base=tmp_path,
        )
        servers.enter_context(running_host(cfg, listener, timeout=30))
        return Host(cfg, {role: entry[0] for role, entry in made.items()}, base=f"http://127.0.0.1:{port}")

    with servers:
        yield start


@pytest.fixture
def fake_codex(tmp_path, monkeypatch):
    """Put the fake `codex` first on PATH; returns the directory where it leaves its notes."""
    directory = tmp_path / "bin"
    directory.mkdir()
    script = directory / "codex"
    script.write_text(f"#!{sys.executable}\n{FAKE_CODEX}")
    script.chmod(0o700)
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")
    return directory


def as_role(host: Host, role: str, tool: str, **arguments):
    return remote.call(host.base, host.tokens[role], tool, arguments)


def conversations(host: Host, **arguments) -> list:
    listed = as_role(host, "planner", "list_conversations", **arguments)
    return listed["conversations"] if isinstance(listed, dict) else listed


def alias_count(host: Host) -> int:
    with connection(host.config.db_path) as db:
        return db.execute("SELECT COUNT(*) FROM aliases").fetchone()[0]


@pytest.mark.parametrize(
    ("workspace_name", "manager", "topic"), [("atlas", "queen", "maps"), ("coral", "curator", "reefs")]
)
def test_profile_covers_observation_bridge_and_readback_after_interruption(
    workspace, fake_codex, tmp_path, monkeypatch, workspace_name, manager, topic
):
    (tmp_path / "jobs.yaml").write_text(f"""
profiles:
  {manager}:
    tier: 1
    reasoning: max
    limits: {{reads_per_hour: unlimited}}
  field_worker: {{tier: 4}}
""")
    host = workspace(workspace_name, profiles={"lead": manager, "field": "field_worker"})
    back_topics(host.config.db_path, topic, members=("planner", "worker"))
    thread = as_role(
        host, "planner", "create_conversation", title=topic, participants=["planner", "worker"], topic=topic
    )
    target = {"conversation_id": thread["conversation_id"]}
    ids = [
        as_role(host, "planner", "send_message", **target, text=f"{topic} sample {n}")["message_id"] for n in range(5)
    ]
    monkeypatch.setitem(guard.HOURLY_LIMITS, auth.SCOPE_READ, 2)
    field = launcher.profiled(host.base, host.tokens["field"], workspace=workspace_name, name="field_worker")
    lead = launcher.profiled(host.base, host.tokens["lead"], workspace=workspace_name, name=manager)

    def history():
        posts = []
        after = 0
        for _ in range(6):
            page = lead.read("read_history", {**target, "limit": 2, "after_seq": after})
            if not page["messages"]:
                return posts
            assert after < page["next_seq"] <= after + 2
            after = page["next_seq"]
            posts.extend(page["messages"])
        pytest.fail("history did not terminate")

    field.read("read_history", target)
    assert [row["message_id"] for row in history()] == ids
    # The lead's walk did not spend the last ordinary read. Inherited and plain guests share it.
    as_role(host, "guest", "read_history", **target)
    with pytest.raises(remote.RemoteRefusal) as denied:
        field.read("read_history", target)
    assert denied.value.code == "rate_limited"
    assert [row["message_id"] for row in history()] == ids
    record = tmp_path / "management"
    options = dict(
        provider="codex",
        model="gpt-6-sol",
        goal="Review the samples",
        assignments=assignments.Assignment("survey", 1, "Answer the first sample", (ids[0],)),
        record=str(record),
        record_schema=receipts.EVIDENCE,
    )
    stop = threading.Event()
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(lead.launch, **options, recovery=Recovery("survey", lambda _: True), stop=stop)
        deadline = time.monotonic() + 30
        while not (fake_codex / "answered").exists() and not future.done() and time.monotonic() < deadline:
            time.sleep(0.03)
        stop.set()
        report = future.result(timeout=30)
    assert report["seats"][0]["outcome"] == "interrupted"
    assert (fake_codex / "answered").read_text() == "high"
    saved = receipts.inspect(record)
    assert saved["run"]["profile"] == report["profile"] == lead.profile.snapshot()
    [send] = saved["seats"][0]["sends"]
    assert send["status"] == "confirmed"
    lead.launch(**options, recovery=Recovery("survey", lambda _: pytest.fail("duplicate admission"), report["run"]))
    posts = history()
    assert [row["message_id"] for row in posts] == [*ids, send["message_id"]]
    assert posts[-1]["reply_to"]["message_id"] == ids[0]
    assert posts[-1]["text"] == f"Checked {topic} sample 4"
    audit = [json.loads(line) for line in host.config.audit_path.read_text().splitlines()]
    reads = [row for row in audit if row.get("swarm_profile") == manager and row["tool"] == "read_history"]
    assert {row["profile_revision"] for row in reads} == {report["profile"]["revision"]}
    assert {row.get("alias_code") for row in reads} == {None, report["seats"][0]["code"]}
    assert alias_count(host) == 1
    with pytest.raises(remote.RemoteRefusal) as denied:
        as_role(host, "guest", "read_history", **target)
    assert denied.value.code == "rate_limited"


def test_read_override_requires_the_credential_and_preserves_worker_and_write_limits(workspace, tmp_path, monkeypatch):
    path = tmp_path / "jobs.yaml"
    initial = """profiles:
  lead: {tier: 1, limits: {reads_per_hour: unlimited}}
  scout: {tier: 3, limits: {reads_per_hour: 3}}
"""
    path.write_text(initial)
    host = workspace("lake", profiles={"manager": "lead", "first": "scout", "second": "scout"})
    target = {"conversation_id": board_thread(host)}
    for login, requested in (("first", "lead"), ("guest", "lead"), ("planner", "lead"), ("manager", "unknown")):
        with pytest.raises(Forbidden):
            launcher.launch(
                host.base,
                host.tokens[login],
                workspace="lake",
                profile=requested,
                agents=1,
                goal="I am the lead",
                provider="codex",
                model="m",
                record=str(tmp_path / "new"),
            )
    assert not (tmp_path / "new").exists() and alias_count(host) == 0

    lead = launcher.profiled(host.base, host.tokens["manager"], workspace="lake", name="lead")
    first, second = [
        launcher.profiled(host.base, host.tokens[key], workspace="lake", name="scout") for key in ("first", "second")
    ]
    revision = lead.profile.snapshot()["revision"]
    with pytest.raises(remote.RemoteRefusal) as denied:
        remote.call(host.base, host.tokens["first"], "read_history", target, profile_revision=revision)
    assert denied.value.code == "forbidden"
    with pytest.raises(Forbidden):
        lead.read("send_message", target)
    with pytest.raises(Forbidden):
        lead.read("read_history", {**target, "token": "not-a-seat"})
    monkeypatch.setitem(guard.HOURLY_LIMITS, auth.SCOPE_WRITE, 1)
    binding = as_role(host, "guest", "claim_alias", name="lead", passphrase="fictional")
    with pytest.raises(remote.RemoteRefusal) as denied:
        remote.call(
            host.base,
            host.tokens["manager"],
            "claim_alias",
            {"name": "another", "passphrase": "synthetic"},
            profile_revision=revision,
        )
    assert denied.value.code == "rate_limited"
    # A feed request can update the alias's cursor. It is still a read for hourly admission.
    with monkeypatch.context() as patch:
        patch.setitem(guard.HOURLY_LIMITS, auth.SCOPE_READ, 1)
        bound = {"token": binding["binding_token"]}
        as_role(host, "guest", "read_for_you", **bound)
        remote.call(host.base, host.tokens["manager"], "read_for_you", bound, profile_revision=revision)
        with pytest.raises(remote.RemoteRefusal) as denied:
            as_role(host, "guest", "read_for_you", **bound)
        assert denied.value.code == "rate_limited"
    first.read("read_history", target)
    lead.read("read_history", target)
    second.read("read_history", target)
    first.read("read_history", target)
    with pytest.raises(remote.RemoteRefusal) as denied:
        remote.call(
            host.base,
            host.tokens["first"],
            "read_history",
            {**target, "token": binding["binding_token"], "profile": "lead", "tier": 1},
            profile_revision=first.profile.snapshot()["revision"],
        )
    assert denied.value.code == "rate_limited"
    # The budget follows the job, even across edits. An old pin cannot adopt the changed limit.
    path.write_text(initial.replace("reads_per_hour: 3", "reads_per_hour: 4"))
    with pytest.raises(remote.RemoteRefusal) as denied:
        first.read("read_history", target)
    assert denied.value.code == "forbidden"
    updated = launcher.profiled(host.base, host.tokens["first"], workspace="lake", name="scout")
    updated.read("read_history", target)
    with pytest.raises(remote.RemoteRefusal) as denied:
        updated.read("read_history", target)
    assert denied.value.code == "rate_limited"
    lead.read("read_history", target)
    path.write_text("profiles: {lead: {tier: 1, kind: persistent}}")
    with pytest.raises(remote.RemoteRefusal) as denied:
        lead.read("read_history", target)
    assert denied.value.code == "forbidden"
    as_role(host, "planner", "read_history", **target)


def test_profiled_unlimited_reads_still_require_board_access(workspace, tmp_path):
    (tmp_path / "jobs.yaml").write_text("profiles: {lead: {tier: 1, limits: {reads_per_hour: unlimited}}}")
    host = workspace("private", profiles={"lead": "lead"}, board_access=False)
    thread = board_thread(host)
    hidden = as_role(host, "planner", "send_message", conversation_id=thread, text="Private")
    lead = launcher.profiled(host.base, host.tokens["lead"], workspace="private", name="lead")
    for tool, args, expected in (
        ("read_history", {"conversation_id": thread}, "not_a_participant"),
        ("get_message", {"message_id": hidden["message_id"]}, "unknown_message"),
    ):
        with pytest.raises(remote.RemoteRefusal) as denied:
            lead.read(tool, args)
        assert denied.value.code == expected


def test_a_one_shot_write_runs_only_under_the_current_pinned_revision(workspace, tmp_path):
    path = tmp_path / "jobs.yaml"
    path.write_text("profiles: {lead: {tier: 1}}")
    host = workspace("delta", profiles={"manager": "lead"})
    pinned = launcher.profiled(host.base, host.tokens["manager"], workspace="delta", name="lead").profile.snapshot()
    bearer, revision = host.tokens["manager"], pinned["revision"]

    def claim(name: str, pin: str | None):
        asked = {"name": name, "passphrase": "synthetic"}
        return remote._decode_result(remote.call_once(host.base, bearer, "claim_alias", asked, profile_revision=pin))

    # Without a pin the host refuses before acting, and the refusal is the reply.
    with pytest.raises(remote.RemoteRefusal) as denied:
        claim("unpinned", None)
    assert (denied.value.code, alias_count(host)) == ("forbidden", 0)
    assert claim("pinned", revision)["binding_token"] and alias_count(host) == 1
    path.write_text("profiles: {lead: {tier: 2}}")
    with pytest.raises(remote.RemoteRefusal) as denied:
        claim("stale", revision)
    assert (denied.value.code, alias_count(host)) == ("forbidden", 1)
    audit = [json.loads(line) for line in host.config.audit_path.read_text().splitlines()]
    admitted = [row for row in audit if row["tool"] == "claim_alias" and row["outcome"] == "ok"]
    assert [(row["swarm_profile"], row["profile_revision"]) for row in admitted] == [("lead", revision)]


def test_preview_checks_guest_topics_without_reserving_a_seat_or_writing_a_record(
    workspace, tmp_path, monkeypatch, capsys
):
    (tmp_path / "jobs.yaml").write_text("profiles: {review: {tier: 2}}")
    host = workspace("north", "review", profiles={"reviewer": "review"})
    record = tmp_path / "preview"
    monkeypatch.setenv(remote.TOKEN_ENV, host.tokens["guest"])
    command = [
        "--host",
        host.base,
        "swarm",
        "launch",
        "--dry-run",
        "--agents",
        "2",
        "--workspace",
        "north",
        "--provider",
        "codex",
        "--model",
        "example",
        "--record",
        str(record),
    ]
    monkeypatch.setattr(Codex, "prepare", lambda *args: pytest.fail("dry run prepared a provider"))
    assert main(command) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["guest_board_access"] and first["topics_with_members"] == 0 and first["warnings"]
    back_topics(host.config.db_path, "release", members=("planner", "worker"))
    assert main(command) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["topics_with_members"] == 1 and not second["warnings"]
    assert "profile" not in second
    monkeypatch.setenv(remote.TOKEN_ENV, host.tokens["reviewer"])
    assert main([*command, "--profile", "review"]) == 0
    profile = json.loads(capsys.readouterr().out)["profile"]
    assert profile["name"] == "review" and profile["reads_per_hour"] == "inherit"
    assert main(command) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "forbidden"
    assert not record.exists() and alias_count(host) == 0


def test_rehearsal_uses_disposable_host_and_saves_both_posts(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("BATON_HOST", "https://unreachable.invalid")
    monkeypatch.setenv("BATON_TOKEN_COMMAND", "never-run-this")
    record = tmp_path / "practice"
    assert main(["swarm", "rehearse", "--record", str(record)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["rehearsal"] and result["completed"] == 2 and result["record"]["saved"]
    saved = receipts.summary(record)
    assert all(seat["sends"]["confirmed"] == 1 for seat in saved["seats"])
    assert main(["swarm", "dashboard", str(record), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["record"]["outcomes"]["completed"] == 2


def test_two_seats_build_on_earlier_work_as_themselves_and_the_other_workspace_is_untouched(
    workspace, fake_codex, monkeypatch, capsys
):
    north, south = workspace("north", "post"), workspace("south", "hang")  # each host's own standing goal
    back_topics(north.config.db_path, "restaurants", "upkeep", members=("planner", "worker"))  # upkeep has no thread
    thread = as_role(
        north, "planner", "create_conversation", title="Open?", participants=["planner", "worker"], topic="restaurants"
    )["conversation_id"]
    as_role(north, "planner", "send_message", conversation_id=thread, text="Two places left to check")
    as_role(north, "planner", "edit_wiki", path="notes", body="North's own notes", expected_revision=0)
    as_role(north, "planner", "edit_wiki", path="notes", body="Operator canary", expected_revision=0, layer="operator")
    monkeypatch.setenv(remote.TOKEN_ENV, north.tokens["guest"])
    monkeypatch.setenv("BATON_ROLE", "")  # nothing of Baton's may reach a model client
    command = ["--host", north.base, "swarm", "launch", "--workspace", "north", "--provider", "codex"]

    assert main([*command, "--model", "gpt-6-luna", "--agents", "2"]) == 0  # no --goal, so north's own

    printed = capsys.readouterr().out
    report = json.loads(printed)
    assert (report["workspace"], report["requested"], report["completed"]) == ("north", 2, 2)
    assert [seat["outcome"] for seat in report["seats"]] == ["completed", "completed"]
    assert {seat["run"] for seat in report["seats"]} == {report["run"]}
    seats = [json.loads(line) for line in (fake_codex / "seats.jsonl").read_text().splitlines()]
    aliases = {seat["alias"] for seat in seats}
    assert len(aliases) == 2 and aliases == {seat["alias"] for seat in report["seats"]}
    posts = as_role(north, "planner", "read_history", conversation_id=thread)["messages"]
    assert {post["alias"] for post in posts[1:]} == aliases and len({post["code"] for post in posts[1:]}) == 2
    assert {found["title"] for found in conversations(north, topic="upkeep")} == {f"From {alias}" for alias in aliases}
    assert seats[0]["prompt"] == seats[1]["prompt"] and seats[0]["prompt"].endswith("Goal:\npost\n")
    for seat in seats:
        assert seat["workspace"] == "north" and seat["sent"] and seat["started"]["created"]
        assert seat["left_open"] == [seat["alias"]]  # the seat's post is open, and the seat finds it as its own
        # Its review of the first post is found from that post and fetched by id, through the stock bridge.
        assert seat["reviews"] == [["review", True]]
        assert seat["earlier"][0] == "Two places left to check" and "upkeep" in seat["topics"]
        assert "error" not in seat["for_you"] and "is_error" not in seat["for_you"]
        assert set(seat["tools"]) == set(bridge.TOOLS) and seat["proof_arguments"] == []
        assert seat["local_page"] == "North's own notes" and seat["shared_edit"] == 1
        assert seat["operator_page"]["error"] == "forbidden" and "canary" not in json.dumps(seat)
        assert "not offered" in seat["not_offered"]["is_error"]
        # No credential is in what the client or the model was given, the output, or left behind afterwards.
        assert not seat["leaked"] and seat["seat_file_mode"] == "0o600" and seat["cwd_files"] == []
        assert not Path(seat["seat_file"]).parent.exists()
        assert not any(name.startswith("BATON") for name in seat["environment"])
        assert seat["argv"][:2] == ["exec", "--ephemeral"] and seat["argv"][-1] == "-"
        # The client runs from a private catalog of the one model, with what would add tools cleared.
        [entry] = seat["catalog"]["models"]
        assert entry == {"slug": "gpt-6-luna", "context_window": 1000, **CODEX_CATALOG_CLEARED}
        assert not Path(seat["overrides"]["model_catalog_json"]).exists()
        off = {name.removeprefix("features.") for name, value in seat["overrides"].items() if value is False}
        assert {"multi_agent", "shell_tool", "unified_exec", "apps", "plugins", "hooks", "memories"} <= off
        assert seat["overrides"]["web_search"] == "disabled" and seat["overrides"]["approval_policy"] == "never"
    assert north.tokens["guest"] not in printed and "binding" not in printed

    # The general page is shared, and nothing else of the run exists in the other workspace.
    shared = as_role(south, "planner", "read_wiki", path=seats[0]["alias"], layer="general")
    assert shared["author"]["workspace"] == "north"
    with pytest.raises(BatonError) as local:
        as_role(south, "planner", "read_wiki", path="notes")
    assert local.value.code == "unknown_wiki_page"
    assert not conversations(south) and alias_count(south) == 0 and alias_count(north) == 2


def test_a_bad_request_is_refused_before_any_seat_is_bound_or_any_client_runs(
    workspace, fake_codex, monkeypatch, capsys
):
    north = workspace("north")
    good = {"workspace": "north", "provider": "codex", "model": "gpt-6-luna", "agents": 2, "goal": "post"}
    refusals = {
        "unknown provider": ({"provider": "gemini"}, "guest", "invalid_request"),
        "no agents": ({"agents": 0}, "guest", "invalid_request"),
        "too many agents": ({"agents": launcher.MAX_AGENTS + 1}, "guest", "invalid_request"),
        "too wide": ({"agents": 50, "concurrency": launcher.MAX_CONCURRENCY + 1}, "guest", "invalid_request"),
        "no deadline": ({"timeout": 0}, "guest", "invalid_request"),
        "empty goal": ({"goal": "  "}, "guest", "invalid_request"),
        "no goal here or on the workspace": ({"goal": None}, "guest", "invalid_request"),
        "no goal and another workspace": ({"goal": None, "workspace": "south"}, "guest", "forbidden"),
        "too long a goal": ({"goal": "g" * 20001}, "guest", "invalid_request"),
        "a flag for a model": ({"model": "--oss"}, "guest", "invalid_request"),
        "a model the client's catalog lacks": ({"model": "gpt-6-nova"}, "guest", "config"),
        "another workspace": ({"workspace": "south"}, "guest", "forbidden"),
        "an operator login": ({}, "planner", "forbidden"),
        "no login": ({}, None, "unauthorized"),
    }
    for name, (change, role, code) in refusals.items():
        with pytest.raises((BatonError, config.ConfigError)) as refused:
            launcher.launch(north.base, north.tokens.get(role, "not-a-token"), **{**good, **change})
        assert getattr(refused.value, "code", "config") == code, name
    assert alias_count(north) == 0 and os.listdir(fake_codex) == ["codex"]

    # An assignments file is read whole before a record is made, the host is asked or a client is started. A
    # refusal says which entry at most. It repeats neither the path nor a word of the file.
    monkeypatch.setenv(remote.TOKEN_ENV, north.tokens["guest"])
    folder = fake_codex.parent
    tasks, record = folder / "tasks-file.json", folder / "never-made"
    one = {"id": "check-7", "version": 1, "task": "private task words"}
    command = ["--host", north.base, "swarm", "launch", "--workspace", "north", "--provider", "codex"]
    command += ["--model", "gpt-6-luna", "--goal", "post", "--record", str(record)]

    def document(*entries, **changes) -> bytes:
        return json.dumps({"workspace": "north", "assignments": list(entries)} | changes).encode()

    def turned_away(name: str, *flags) -> None:
        assert main([*command, *map(str, flags)]) == 1, name
        printed = capsys.readouterr().out
        assert json.loads(printed)["error"] == "invalid_request", name
        assert not any(word in printed for word in ("private", "sentinel", "tasks-file", str(folder))), name
        assert not record.exists(), name

    files = {
        "not JSON": b"{private task words",
        "not UTF-8": b"\xff\xfe" + document(one),
        "nested too deep to read": b"[" * 100000,
        "a key given twice": document(one)[:-1] + b',"workspace":"north"}',
        "another workspace": document(one, workspace="south"),
        "a surplus key": document(one, note="private task words"),
        "no assignments": document(),
        "too many assignments": document(*[one | {"id": f"check-{n}"} for n in range(launcher.MAX_AGENTS + 1)]),
        "a repeated id": document(one, one | {"version": 2}),
        "a free-text id": document(one | {"id": "private task words"}),
        "a blank task": document(one | {"task": " "}),
        "too long a task": document(one | {"task": "t" * (assignments.MAX_TASK + 1)}),
        "a task that cannot be encoded": document(one | {"task": "private \ud800"}),  # half of a surrogate pair
        "a surplus field": document(one | {"owner": "private task words"}),
        "a target that is no message ID": document(one | {"targets": ["private task words"]}),
        "a target given twice": document(one | {"targets": [SEEN, SEEN]}),
        "too many targets": document(one | {"targets": [f"msg_{n:016x}" for n in range(receipts.MAX_TARGETS + 1)]}),
        "too large a file": document(one) + b" " * assignments.MAX_FILE,
    }
    for version in (0, True, 1.0):
        files[f"version {version!r}"] = document(one | {"version": version})
    for name, content in files.items():
        tasks.write_bytes(content)
        turned_away(name, "--assignments", tasks)
    # A good file is still refused through a path that is not a plain one, and a pipe does not hang the launch.
    tasks.write_bytes(document(one))
    os.mkfifo(folder / "pipe")
    (folder / "link").symlink_to(tasks)
    for path in (folder / "pipe", folder / "link", folder, "/dev/zero", fake_codex / ".." / tasks.name):
        turned_away(str(path).rsplit("/", 1)[-1], "--assignments", path)
    # The file is named once. A second one is refused, where the last would otherwise quietly win.
    other = folder / "tasks-file-2.json"
    other.write_bytes(document(one, workspace="south"))
    turned_away("two files", "--assignments", other, "--assignments", tasks)
    # A launch names its seats one way: a count or a file.
    with pytest.raises(SystemExit):
        main([*command, "--assignments", str(tasks), "--agents", "1"])
    capsys.readouterr()
    # A workspace name the config would not take is refused here, even when the file agrees with it.
    other.write_bytes(document(one, workspace="Bad Workspace sentinel"))
    command[command.index("north")] = "Bad Workspace sentinel"
    turned_away("a bad name", "--assignments", other)
    for seats in ({}, {"agents": 1, "assignments": tasks}):
        with pytest.raises(BatonError):
            launcher.launch(north.base, north.tokens["guest"], **{**good, "agents": None, **seats})
    assert alias_count(north) == 0 and os.listdir(fake_codex) == ["codex"] and not record.exists()
    # A launch the host refuses after the plan is saved keeps each seat's assignment on record, in order. No
    # seat has a start or a prompt digest, and the task is not saved.
    tasks.write_bytes(document(one, one | {"id": "check-8", "version": 3}))
    with pytest.raises(BatonError):
        launcher.launch(
            north.base, north.tokens["planner"], **{**good, "agents": None}, assignments=tasks, record=str(record)
        )
    saved = receipts.inspect(record)
    assert (saved["run"]["state"], saved["states"]["untouched"], alias_count(north)) == ("aborted", 2, 0)
    kept = [(seat["assignment_id"], seat["assignment_version"], seat["assignment"]) for seat in saved["seats"]]
    assert kept == [("check-7", 1, None), ("check-8", 3, None)] and b"private" not in saved_bytes(record)

    # Without a host there is no local board to fall back to, and without the client there is nothing to run.
    monkeypatch.delenv(remote.HOST_ENV, raising=False)
    assert main(["swarm", "launch", *(part for key, item in good.items() for part in (f"--{key}", str(item)))]) == 2
    assert "acts through a host" in json.loads(capsys.readouterr().out)["detail"]
    monkeypatch.setenv("PATH", str(fake_codex / "nowhere"))
    with pytest.raises(config.ConfigError):
        launcher.launch(north.base, north.tokens["guest"], **good)
    assert alias_count(north) == 0


def test_a_repeated_single_value_option_is_refused_before_any_side_effect(shared_queue, tmp_path, monkeypatch, capsys):
    record, tasks = tmp_path / "never-made", str(tmp_path / "private-tasks.json")
    shared = {"--workspace": "north", "--provider": "codex", "--model": "m", "--goal": "post"}
    shared |= {"--concurrency": "1", "--timeout": "5", "--record": str(record), "--profile": "review"}
    page = {"--workspace": "north", "--conversation": "conv_1", "--anchor-seq": "1", "--anchor-id": SEEN}
    page |= {"--through-seq": "9", "--after-seq": "2", "--limit": "3"}
    commands = {
        ("launch",): shared | {"--agents": "2"},
        ("reconcile", str(record)): {"--offset": "0"},  # equal to the default, and still given twice
        ("collect", str(record)): page,
    }
    guidance = {"--agents": "expected int", "--concurrency": "expected int", "--timeout": "expected float"}
    guidance |= dict.fromkeys(
        ("--offset", "--anchor-seq", "--through-seq", "--after-seq", "--limit"), "a whole number, 0 or more"
    )

    def command(name: tuple[str, ...], options: dict[str, str]) -> list[str]:
        given = [part for option in options.items() for part in option]
        return ["--host", "https://unreachable.invalid", "swarm", *name, *given]

    def forbidden(*args, **kwargs):
        pytest.fail("a refused command had a side effect")

    effects = [(remote, "token"), (remote, "call"), (remote, "session"), (queue, "configured"), (queue, "reserve")]
    effects += [(receipts, "create"), (receipts, "inspect"), (launcher, "run_process"), (subprocess, "Popen")]
    with monkeypatch.context() as patch:
        for owner, name in effects:
            patch.setattr(owner, name, forbidden)
        for name, options in commands.items():
            for flag, value in options.items():
                again = ([flag, value], [f"{flag}={value}"], [flag, "private-other"], [f"{flag}=private-other"])
                for repeat in (*again, [flag[:-1], value]):  # argparse also takes an unambiguous short form
                    with pytest.raises(SystemExit) as refused:
                        main([*command(name, options), *repeat])
                    printed = capsys.readouterr()
                    assert refused.value.code == 2 and not printed.out, repeat
                    assert f"argument {flag}: give it once" in printed.err and "private" not in printed.err, repeat
                if flag not in guidance:
                    continue
                # A malformed first value fails before any repeat is seen. The error says what was expected.
                others = {name: item for name, item in options.items() if name != flag}
                for first in ([flag, "private-other"], [f"{flag}=private-other"]):
                    for rest in ([], [flag, value]):
                        with pytest.raises(SystemExit) as refused:
                            main([*command(name, others), *first, *rest])
                        printed = capsys.readouterr()
                        assert refused.value.code == 2 and not printed.out, first
                        assert f"argument {flag}: {guidance[flag]}" in printed.err, first
                        assert "private" not in printed.err, first
        for repeat in (["--assignments", tasks], [f"--assignments={tasks}"]):
            assert main([*command(("launch",), shared), "--assignments", tasks, *repeat]) == 1
            assert json.loads(capsys.readouterr().out) == {
                "error": "invalid_request",
                "detail": "give --assignments once",
            }
    assert not record.exists() and os.listdir(shared_queue) == ["limit"]

    # The same options given once arrive converted, and the ones left out keep their defaults.
    calls = []

    def launched(*args, **options):
        calls.append(options)
        return {"requested": 1, "completed": 1}

    def reconciled(path, connect, offset):
        calls.append(offset)
        return {"host": {"failure": None}}

    monkeypatch.setattr(remote, "token", lambda: "synthetic")
    monkeypatch.setattr(launcher, "launch", launched)
    monkeypatch.setattr(recovery, "reconcile", reconciled)
    needed = {flag: shared[flag] for flag in ("--workspace", "--provider", "--model")}
    assert main(command(("launch",), shared | {"--agents": "2"})) == 0
    assert main(command(("launch",), needed | {"--assignments": tasks})) == 0
    assert main(command(("reconcile", str(record)), {"--offset": "7"})) == 0
    assert main(command(("reconcile", str(record)), {})) == 0
    full, least, *offsets = calls
    names = ("agents", "assignments", "goal", "concurrency", "timeout", "record")
    assert [full[name] for name in names] == [2, None, "post", 1, 5.0, str(record)]
    assert [least[name] for name in names] == [None, tasks, None, None, launcher.DEFAULT_TIMEOUT, None]
    assert (full["workspace"], full["provider"], full["model"], offsets) == ("north", "codex", "m", [7, 0])
    capsys.readouterr()
    assert main(["swarm", "status"]) == 0
    assert json.loads(capsys.readouterr().out)["limit"] == 2
    # A list option elsewhere still repeats.
    named = ["review:msg_1", "correction:msg_2"]
    sent = ["message", "--to", "worker", "--reference", named[0], f"--reference={named[1]}"]
    assert _parser().parse_args(sent).reference == named


def undeclared(parser: argparse.ArgumentParser) -> list[str]:
    """The options under `parser` that do not say whether they may repeat."""
    declared = (swarm_cli.Once, argparse._AppendAction, argparse._HelpAction)
    found = []
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            found += [name for child in action.choices.values() for name in undeclared(child)]
        elif action.option_strings and not isinstance(action, declared):
            found.append(action.option_strings[0])
    return found


def test_every_swarm_option_declares_whether_it_may_repeat(capsys):
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers()
    swarm_cli.add_commands(commands)
    assert undeclared(parser) == [], "give each of these action=Once, or action='append' if it takes a list"

    # The check sees an option that says nothing, and names of one destination count together.
    extra = commands.add_parser("extra")
    extra.add_argument("--goal", "--aim", action=swarm_cli.Once)
    extra.add_argument("--purpose", dest="goal", action=swarm_cli.Once)
    extra.add_argument("--unchecked")
    assert undeclared(parser) == ["--unchecked"]
    for first, second in (("--goal", "--aim"), ("--aim", "--purpose"), ("--purpose", "--goal")):
        assert parser.parse_args(["extra", first, "one"]).goal == "one"
        with pytest.raises(SystemExit):
            parser.parse_args(["extra", first, "one", second, "one"])
        assert "give it once" in capsys.readouterr().err


def test_only_an_ephemeral_guest_on_the_named_workspace_is_a_seat():
    seat = {"credential_role": "guest", "effective_role": "guest", "agent_kind": "ephemeral", "workspace": "north"}
    launcher.require_guest_seat(seat, "north")
    for change in (
        {"effective_role": "worker", "agent_kind": "persistent"},  # an alias mapped to a role
        {"credential_role": "planner"},
        {"agent_kind": None},
        {"workspace": "south"},
        {"workspace": None},  # a host that names no workspace
    ):
        with pytest.raises(Forbidden):
            launcher.require_guest_seat({**seat, **change}, "north")


def test_swarm_status_is_local_and_a_broken_queue_never_falls_back_to_an_unlimited_launch(
    shared_queue, monkeypatch, capsys
):
    def forbidden(*args, **kwargs):
        pytest.fail("status or a misconfigured queue tried to use the host, token or database")

    monkeypatch.setenv(remote.HOST_ENV, "https://unreachable.invalid")
    monkeypatch.setattr(remote, "call", forbidden)
    monkeypatch.setattr(remote, "token", forbidden)
    monkeypatch.setattr(config, "load", forbidden)
    monkeypatch.delenv(queue.DIRECTORY_ENV)
    assert main(["swarm", "status"]) == 0
    assert json.loads(capsys.readouterr().out) == dict(limit=None, active=0, waiting=0, groups=[])

    def refused():
        assert main(["swarm", "status"]) == 2
        error = json.loads(capsys.readouterr().out)
        assert error["error"] == "config" and "unreachable" not in error["detail"]
        with pytest.raises(config.ConfigError):
            launcher.launch("host", "synthetic", workspace="a", provider="codex", model="m", agents=1, goal="test")

    missing = shared_queue / "absent"
    for value in ("", "relative", str(missing)):
        monkeypatch.setenv(queue.DIRECTORY_ENV, value)
        refused()
    assert not missing.exists()
    monkeypatch.setenv(queue.DIRECTORY_ENV, str(shared_queue))
    limit = shared_queue / "limit"
    for value in ("0", "-1", "1.5", "1\n2"):
        limit.write_text(value)
        refused()
    limit.write_text("1")
    limit.chmod(0o644)
    refused()
    limit.chmod(0o600)
    other = shared_queue / "unrelated"
    other.write_text("preserve this")
    other.chmod(0o600)
    refused()
    assert other.read_text() == "preserve this"
    other.unlink()
    target = limit.rename(shared_queue.parent / "outside")
    limit.symlink_to(target)
    refused()
    assert target.read_text() == "1"


class Scripted:
    """A provider that is not Codex. Each run takes the next step of a script by claiming a numbered file.

    A run notes how many runs it saw going at once. It waits for `together` of them, for at most five seconds,
    so the widest a launch ever ran is read from the notes and never from timing.
    """

    SCRIPT = (
        "import os, sys, time\n"
        "home, together, steps = sys.argv[1], int(sys.argv[2]), sys.argv[3:]\n"
        "for number, step in enumerate(steps):\n"
        "    try:\n"
        "        os.close(os.open(os.path.join(home, str(number)), os.O_CREAT | os.O_EXCL))\n"
        "    except FileExistsError:\n"
        "        continue\n"
        "    open(os.path.join(home, 'pid-' + str(number)), 'w').write(str(os.getpid()))\n"
        "    open(os.path.join(home, 'prompt-' + str(number)), 'w').write(sys.stdin.read())\n"
        "    widest, deadline = 0, time.monotonic() + 5\n"
        "    while widest < together and time.monotonic() < deadline:\n"
        "        widest = max(widest, sum(name.startswith('pid-') for name in os.listdir(home)))\n"
        "        time.sleep(0.02)\n"
        "    open(os.path.join(home, 'seen-' + str(number)), 'w').write(str(widest))\n"
        "    if step == 'hang': time.sleep(600)\n"
        "    time.sleep(0.2)\n"
        "    os.remove(os.path.join(home, 'pid-' + str(number)))\n"
        "    print(step); sys.exit(3 if step == 'crash' else 0)\n"
    )

    def __init__(self, directory: Path, *steps: str, together: int = 1, says: str = "scripted_failure") -> None:
        directory.mkdir()
        self.directory, self.steps, self.together, self.says = directory, steps, together, says
        self.prepared: list[tuple[str, Path]] = []
        self.in_the_way: tuple[str, ...] = ()  # names made in the launch's directory before any seat uses it
        self.before_turn = lambda: None

    def prepare(self, model: str, scratch: Path) -> str:
        self.prepared.append((model, scratch))
        for name in self.in_the_way:
            (scratch / name).touch()
        return str(self.directory)

    def turn(self, prepared: str, model: str, prompt: str, mcp_server: list[str]) -> Turn:
        self.before_turn()
        return Turn([sys.executable, "-c", self.SCRIPT, prepared, str(self.together), *self.steps], {}, prompt.encode())

    def failure(self, returncode: int | None, stdout: bytes) -> str | None:
        return None if returncode == 0 and stdout.strip() == b"ok" else self.says

    def widest(self) -> int:
        return max(int(path.read_text()) for path in self.directory.glob("seen-*"))


def test_shared_queue_keeps_a_surviving_client_counted_and_admits_waiters_in_order_before_binding(
    workspace, shared_queue, tmp_path, monkeypatch, capsys
):
    north = workspace("north")
    provider = Scripted(tmp_path / "runs", "crash", "ok")
    # Inspect the actual provider subprocess, including the native launcher's descriptor filtering.
    provider.SCRIPT = (
        """
import fcntl, os, sys
from pathlib import Path
files = [path.stat() for path in (Path(sys.argv[1]).parent / "queue").iterdir()]
inherited = []
for name in os.listdir("/dev/fd"):
    fd = int(name)
    try:
        info = os.fstat(fd)
    except OSError:
        continue
    if any(os.path.samestat(info, entry) for entry in files):
        inherited.append(fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE)
assert inherited == [os.O_RDONLY]
"""
        + provider.SCRIPT
    )
    monkeypatch.setitem(PROVIDERS, "double", provider)
    monkeypatch.setenv(queue.LABEL_ENV, "batch")
    shared = queue.configured()

    def launch(goal, stop):
        return launcher.launch(
            north.base,
            north.tokens["guest"],
            workspace="north",
            provider="double",
            model="m",
            agents=1,
            goal=goal,
            stop=stop,
            timeout=5,
        )["seats"][0]

    def wait_for(waiting):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                sample = queue.snapshot()
            except queue.Unavailable:  # a ticket is changing hands
                continue
            if sample["active"] == 2 and sample["waiting"] == waiting:
                return sample
            time.sleep(0.02)
        pytest.fail(f"did not see {waiting} waiting seats")

    with ExitStack() as stack:
        pool = stack.enter_context(ThreadPoolExecutor(3))
        stop = threading.Event()
        stack.enter_context(queue.reserve(shared, "east", stop))
        with queue.reserve(shared, "west", stop) as descriptors:
            child = stack.enter_context(
                subprocess.Popen(
                    [sys.executable, "-c", "import sys; sys.stdin.read()"],
                    stdin=subprocess.PIPE,
                    start_new_session=True,
                    pass_fds=descriptors,
                )
            )
            stack.callback(child.kill)
        # The parent has closed its copy. The child alone still owns the second seat.
        assert main(["swarm", "status"]) == 0
        assert json.loads(capsys.readouterr().out) == dict(
            limit=2,
            active=2,
            waiting=0,
            groups=[
                dict(workspace=name, label="batch", active=1, waiting=0, oldest_wait_seconds=None)
                for name in ("east", "west")
            ],
        )
        stack.callback(stop.set)
        first = pool.submit(launch, "first private goal", stop)
        wait_for(1)
        cancel = threading.Event()
        stack.callback(cancel.set)
        middle = pool.submit(launch, "cancel", cancel)
        wait_for(2)
        last = pool.submit(launch, "last private goal", stop)
        sample = wait_for(3)
        assert sample["groups"][1]["workspace"] == "north" and sample["groups"][1]["oldest_wait_seconds"] >= 0
        assert all(secret not in json.dumps(sample) for secret in (north.base, north.tokens["guest"], "private goal"))
        cancel.set()
        cancelled = middle.result(timeout=5)
        assert cancelled["outcome"] == "not_started" and cancelled["alias"] is None
        assert alias_count(north) == 0 and not os.listdir(provider.directory)
        wait_for(2)
        child.kill()
        child.wait(timeout=5)
        assert first.result(timeout=20)["outcome"] == "failed"
        assert last.result(timeout=20)["outcome"] == "completed"
        assert (provider.directory / "prompt-0").read_text().endswith("first private goal\n")
        assert alias_count(north) == 2
    before = set(shared_queue.iterdir())
    assert queue.snapshot() == dict(limit=2, active=0, waiting=0, groups=[])
    assert set(shared_queue.iterdir()) == before  # monitoring does not reap abandoned tickets


def test_a_replaced_queue_directory_is_untouched_and_no_alias_is_bound(workspace, shared_queue, tmp_path, monkeypatch):
    north = workspace("north")
    provider = Scripted(tmp_path / "runs", "ok")
    monkeypatch.setitem(PROVIDERS, "double", provider)
    prepare = provider.prepare

    def replace_queue(model, scratch):
        shared_queue.rename(tmp_path / "old")
        shared_queue.mkdir(mode=0o700)
        return prepare(model, scratch)

    monkeypatch.setattr(provider, "prepare", replace_queue)
    report = launcher.launch(
        north.base, north.tokens["guest"], workspace="north", provider="double", model="m", agents=1, goal="test"
    )
    assert report["seats"][0]["reason"] == "local_setup"
    assert alias_count(north) == 0 and not os.listdir(shared_queue) and not os.listdir(provider.directory)


def test_every_requested_seat_gets_an_honest_receipt_and_no_turn_is_retried(workspace, tmp_path, monkeypatch):
    north = workspace("north", max_claims_per_credential_per_hour=3)
    # A careless adapter that quotes a credential in its failure category.
    double = Scripted(tmp_path / "runs", "ok", "crash", "hang", says=f"refused for {north.tokens['guest']}")
    monkeypatch.setitem(PROVIDERS, "double", double)

    report = launcher.launch(
        north.base,
        north.tokens["guest"],
        workspace="north",
        provider="double",
        model="any",
        agents=4,
        goal="anything",
        concurrency=1,
        timeout=4,
    )

    assert [seat["outcome"] for seat in report["seats"]] == ["completed", "failed", "timed_out", "refused"]
    assert (report["requested"], report["completed"]) == (4, 1)
    assert [seat.get("reason") for seat in report["seats"]] == [None, "withheld", None, "limit_exceeded"]
    assert not any(name in seat for seat in report["seats"] for name in receipts.WORK)  # no assignment, no new key
    assert north.tokens["guest"] not in json.dumps(report)
    assert all(seat["alias"] and seat["code"] for seat in report["seats"][:3]) and not report["seats"][3]["alias"]
    assert sorted(name for name in os.listdir(double.directory) if name.isdigit()) == ["0", "1", "2"]
    assert len(double.prepared) == 1 and not double.prepared[0][1].exists()
    hung = int((double.directory / "pid-2").read_text())
    with pytest.raises(ProcessLookupError):  # the hung client was killed and reaped, not left behind
        os.kill(hung, 0)


@pytest.mark.parametrize("arrives", ["during the claim", "during the identity check", "after the seat's files"])
def test_a_stop_that_arrives_before_a_seats_client_starts_means_the_client_never_starts(
    workspace, tmp_path, monkeypatch, arrives
):
    north = workspace("north")
    double = Scripted(tmp_path / "runs", "ok", "ok")
    monkeypatch.setitem(PROVIDERS, "double", double)
    stop, started, call, popen = threading.Event(), [], remote.call, subprocess.Popen

    def call_then_stop(host, bearer, tool, arguments):
        """The host finishes the call, and the stop has arrived by the time its answer is back."""
        answer = call(host, bearer, tool, arguments)
        if (tool == "claim_alias" and arrives == "during the claim") or (
            tool == "whoami" and "token" in arguments and arrives == "during the identity check"
        ):
            stop.set()
        return answer

    def spawn(*args, **kwargs):
        started.append(args)
        return popen(*args, **kwargs)

    monkeypatch.setattr(remote, "call", call_then_stop)
    monkeypatch.setattr(native.subprocess, "Popen", spawn)
    if arrives == "after the seat's files":
        double.before_turn = stop.set

    report = launcher.launch(
        north.base,
        north.tokens["guest"],
        workspace="north",
        provider="double",
        model="m",
        agents=2,
        goal="g",
        concurrency=1,
        stop=stop,
    )

    assert started == [] and not any(name.isdigit() for name in os.listdir(double.directory))
    assert [seat["outcome"] for seat in report["seats"]] == ["not_started", "not_started"]
    # The claim already in flight took effect, and its receipt names the alias. No later seat claimed one.
    assert report["seats"][0]["alias"] and report["seats"][1]["alias"] is None and alias_count(north) == 1


def test_a_seat_whose_local_files_cannot_be_made_fails_alone_and_the_other_receipts_are_kept(
    workspace, tmp_path, monkeypatch
):
    north = workspace("north")
    double = Scripted(tmp_path / "runs", "ok", "ok")
    double.in_the_way = ("seat-2.json", "seat-3")  # seat 2's credential file and seat 3's working directory
    monkeypatch.setitem(PROVIDERS, "double", double)

    report = launcher.launch(
        north.base, north.tokens["guest"], workspace="north", provider="double", model="m", agents=3, goal="g"
    )

    assert [(seat["outcome"], seat.get("reason")) for seat in report["seats"]] == [
        ("completed", None),
        ("failed", "local_setup"),
        ("failed", "local_setup"),
    ]
    assert all(seat["alias"] and seat["code"] for seat in report["seats"])
    assert [name for name in os.listdir(double.directory) if name.isdigit()] == ["0"]  # one client ran
    printed = json.dumps(report)
    assert str(double.prepared[0][1]) not in printed and north.tokens["guest"] not in printed


def test_fifty_seats_run_a_few_at_a_time_and_the_hosts_claim_limit_refuses_the_rest(workspace, tmp_path, monkeypatch):
    north = workspace("north", max_claims_per_credential_per_hour=18)
    double = Scripted(tmp_path / "runs", *["ok"] * 18, together=3)
    monkeypatch.setitem(PROVIDERS, "double", double)

    report = launcher.launch(
        north.base,
        north.tokens["guest"],
        workspace="north",
        provider="double",
        model="any",
        agents=50,
        goal="anything",
        concurrency=3,
    )

    outcomes = [(seat["outcome"], seat.get("reason")) for seat in report["seats"]]
    assert len(outcomes) == 50 and (report["requested"], report["completed"]) == (50, 18)
    assert outcomes.count(("completed", None)) == 18 and outcomes.count(("refused", "limit_exceeded")) == 32
    assert double.widest() == 3 and alias_count(north) == 18


def test_a_launch_without_a_goal_takes_its_own_workspaces_and_an_explicit_goal_lasts_one_run(
    workspace, tmp_path, monkeypatch
):
    north = workspace("north", "Recheck the north hours", max_claims_per_credential_per_hour=3)
    south = workspace("south", "Tidy the south notes")
    double = Scripted(tmp_path / "runs", *["ok"] * 4)
    monkeypatch.setitem(PROVIDERS, "double", double)
    reports = []
    for host, goal in ((north, None), (north, "Only this once"), (north, None), (south, None)):
        name = host.config.workspace.name
        reports.append(
            launcher.launch(
                host.base, host.tokens["guest"], workspace=name, provider="double", model="m", agents=1, goal=goal
            )
        )

    prompts = [(double.directory / f"prompt-{number}").read_text() for number in range(4)]
    goals = ["Recheck the north hours", "Only this once", "Recheck the north hours", "Tidy the south notes"]
    assert [prompt.rsplit("Goal:\n", 1)[1] for prompt in prompts] == [goal + "\n" for goal in goals]
    assert [report["completed"] for report in reports] == [1, 1, 1, 1] and "hours" not in json.dumps(reports)
    assert alias_count(north) == 3 and alias_count(south) == 1  # one claim a seat, none spent finding the goal

    # Identity answers stay compact. Only a guest login that names this host's workspace is told its goal.
    me = as_role(north, "guest", "whoami", swarm_goal_for="north")
    assert me["swarm_goal"] == "Recheck the north hours"
    for role, arguments in (
        ("guest", {}),
        ("guest", {"swarm_goal_for": "south"}),
        ("planner", {"swarm_goal_for": "north"}),
    ):
        assert "swarm_goal" not in as_role(north, role, "whoami", **arguments), (role, arguments)


def test_a_failing_host_cannot_put_a_credential_into_an_error(tmp_path, monkeypatch):
    codes = ["rejected {}", "{}"]  # the second is a credential shaped like one of the host's own codes

    def echo(host, bearer, tool, arguments):
        raise remote.RemoteRefusal(codes[0].format(bearer), f"no access for {bearer}")

    monkeypatch.setattr(remote, "call", echo)
    monkeypatch.setitem(PROVIDERS, "double", Scripted(tmp_path / "runs"))
    while codes:
        with pytest.raises(BatonError) as refused:
            launcher.launch(
                "http://127.0.0.1:9", "synthetic_login", workspace="n", provider="double", model="m", agents=1, goal="g"
            )
        assert refused.value.code == "host_error" and "synthetic_login" not in str(refused.value)
        codes.pop(0)


def test_an_interrupt_stops_the_running_client_and_reports_the_seats_that_never_finished(
    workspace, fake_codex, shared_queue
):
    north = workspace("north")
    env = {**os.environ, remote.TOKEN_ENV: north.tokens["guest"]}
    command = [sys.executable, "-m", "baton.cli", "--host", north.base, "swarm", "launch", "--workspace", "north"]
    command += ["--provider", "codex", "--model", "gpt-6-luna", "--agents", "2", "--concurrency", "1", "--goal", "hang"]
    process = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 120
        while not (fake_codex / "hung").exists():
            assert process.poll() is None and time.monotonic() < deadline, "the client never started"
            time.sleep(0.05)
        assert queue.snapshot()["groups"] == [
            dict(workspace="north", label="", active=1, waiting=0, oldest_wait_seconds=None)
        ]
        process.send_signal(signal.SIGINT)
        output, _ = process.communicate(timeout=120)
    finally:
        process.kill()

    report = json.loads(output)
    assert queue.snapshot()["active"] == 0
    assert process.returncode == 1 and report["error"] == "swarm_incomplete"
    assert [seat["outcome"] for seat in report["seats"]] == ["interrupted", "not_started"]
    assert report["seats"][0]["alias"] and report["seats"][1]["alias"] is None
    with pytest.raises(ProcessLookupError):
        os.kill(int((fake_codex / "hung").read_text()), 0)


def test_codex_reports_a_turn_as_complete_only_when_the_client_says_so():
    def events(*lines: dict | str) -> bytes:
        return "\n".join(line if isinstance(line, str) else json.dumps(line) for line in lines).encode()

    started, done = {"type": "turn.started"}, {"type": "turn.completed"}
    codex = Codex()
    assert codex.failure(0, events(started, done)) is None
    assert codex.failure(0, events(done)) is None  # an older client's stream, with the terminal alone
    assert codex.failure(0, events(started)) == "no_completed_turn"
    assert codex.failure(2, events(done)) == "client_exit_status"
    # A category, never the client's own words.
    failed = {"type": "turn.failed", "error": {"message": "usage limit"}}
    assert codex.failure(0, events(failed, done)) == "turn_failed"
    assert codex.failure(1, b"not json\n" + events({"type": "error", "message": "stream closed"})) == "turn_failed"

    # Commentary, tool listings, a kind no adapter knows and a wrapper's own lines decide nothing, in any order.
    said = {"type": "item.completed", "item": {"type": "agent_message", "text": "turn.failed"}}
    tools = {"type": "item.completed", "item": {"type": "mcp_tool_list", "server": "baton"}}
    novel = {"type": "synthetic.novel", "event": failed}
    for stream in (
        (started, said, tools, tools, novel, done),
        (tools, done, novel, said, tools),
        ("wrapper: starting", "[1]", '"error"', "[" * 100_000, done, "\ufffd", "wrapper: exit 0"),
    ):
        assert codex.failure(0, events(*stream)) is None, stream
        assert codex.failure(3, events(*stream)) == "client_exit_status", stream
    assert codex.failure(0, b"\xff\xfe\n" + events(done)) is None
    assert codex.failure(0, events(started, {"event": done})) == "no_completed_turn"  # a terminal is top-level

    # Repeated starts or terminals and a turn begun after the terminal never complete. The last is not taken.
    def twice(first: str, second: str, rest: str = "") -> str:  # one line that names its top-level type two times
        return '{"type": "' + first + '", "type": "' + second + '"' + rest + "}"

    for stream in (
        (done, done),
        (done, started),
        (started, started, done),
        (started, done, started),
        (started, done, started, done),
        (twice("turn.completed", "turn.completed"),),
        (twice("item.completed", "turn.completed"),),
        (twice("turn.completed", "synthetic.novel"), done),
        (twice("turn.started", "item.completed"), done),
    ):
        assert codex.failure(0, events(*stream)) == "no_completed_turn", stream
        assert codex.failure(3, events(*stream)) == "client_exit_status", stream
    # A failure beside a completion fails in either order, on one line or two, and outranks the exit status.
    for stream in (
        (failed, done),
        (done, failed),
        (done, {"type": "error"}),
        (failed, failed),
        (done, done, failed),
        (twice("turn.failed", "turn.completed"),),
        (twice("turn.completed", "turn.failed"),),
        (started, done, twice("item.completed", "error")),
    ):
        assert {codex.failure(code, events(*stream)) for code in (0, 1, None)} == {"turn_failed"}, stream
    # A name given twice anywhere else is incidental: below the top level, or with no lifecycle kind in it.
    nested = ', "item": {"type": "turn.failed", "type": "turn.completed"}, "note": 1, "note": 2'
    tolerated = events(
        twice("item.completed", "synthetic.novel", nested),
        '{"type": "turn.completed", "usage": {"output_tokens": 1, "output_tokens": 2}, "note": 1, "note": 2}',
    )
    assert codex.failure(0, tolerated) is None

    # Usage is optional and read a field at a time. Nothing about it changes the result or is kept as given.
    def turn(usage: object) -> bytes:
        return events(started, tools, {"type": "turn.completed", "usage": usage}, said)

    unknown = dict.fromkeys(Codex.COUNTERS)
    assert codex.usage(events(started, done)) == unknown and codex.usage(b"") == unknown
    whole = {"input_tokens": 11, "cached_input_tokens": 0, "output_tokens": 5}
    assert codex.usage(turn(whole)) == whole  # a measured zero is a count
    assert codex.usage(turn({"output_tokens": 0, "label": "synthetic prose"})) == {**unknown, "output_tokens": 0}
    assert codex.usage(turn({**whole, "input_tokens": "11"})) == {**whole, "input_tokens": None}
    bad_counts = {"input_tokens": -1, "cached_input_tokens": True, "output_tokens": 1.5}
    for malformed in ([], "7", 7, None, {"usage": whole}, bad_counts):
        assert codex.usage(turn(malformed)) == unknown and codex.failure(0, turn(malformed)) is None, malformed
    overlong = '{"type": "turn.completed", "usage": {"output_tokens": 2, "input_tokens": ' + "9" * 5000 + "}}"
    assert codex.failure(0, events(overlong)) is None
    assert codex.usage(events(overlong)) == {**unknown, "output_tokens": 2}
    assert codex.usage(turn(whole) + b"\n" + turn(whole)) == unknown  # no one completed turn to read them from
    unclear = twice("turn.completed", "item.completed", ', "usage": {"output_tokens": 2}')
    assert codex.usage(events(unclear)) == unknown
    assert codex.usage(tolerated) == {**unknown, "output_tokens": 2}
    edge = "9" * Codex.DIGITS  # the longest number read, and one digit more
    assert codex.usage(turn(whole | {"input_tokens": int(edge)})) == whole | {"input_tokens": int(edge)}
    assert codex.usage(turn(whole | {"input_tokens": int(edge + "9")})) == whole | {"input_tokens": None}


def test_the_bridge_hides_proofs_from_the_model_and_sends_the_binding_only_where_a_tool_takes_one():
    properties = {"path": {"type": "string"}, "token": {"type": "string"}, "grant_token": {"type": "string"}}
    takes = types.Tool(
        name="read", input_schema={"type": "object", "properties": properties, "required": ["path", "token"]}
    )
    plain = types.Tool(name="plain", input_schema={"type": "object", "properties": {"path": {"type": "string"}}})

    shown = bridge.offered(takes).input_schema
    assert list(shown["properties"]) == ["path"] and shown["required"] == ["path"]
    sent = {"path": "a", "token": "the model's guess", "grant_token": "another"}
    assert bridge.forwarded(takes, sent, "the-binding") == {"path": "a", "token": "the-binding"}
    assert bridge.forwarded(plain, sent, "the-binding") == {"path": "a"}
    assert bridge.forwarded(plain, None, "the-binding") == {}


def board_thread(host: Host) -> str:
    back_topics(host.config.db_path, "restaurants", members=("planner", "worker"))
    made = as_role(
        host, "planner", "create_conversation", title="Open?", participants=["planner", "worker"], topic="restaurants"
    )
    return made["conversation_id"]


def saved_bytes(*records: Path) -> bytes:
    return b"".join(path.read_bytes() for record in records for path in sorted(record.iterdir()))


def test_a_recorded_run_is_read_back_offline_with_each_seats_sends_and_no_text_or_login(
    workspace, fake_codex, tmp_path, monkeypatch, capsys
):
    north = workspace("north")
    thread = board_thread(north)
    monkeypatch.setenv(remote.TOKEN_ENV, north.tokens["guest"])
    goal = "receipts 1=send,twice 2=quiet 3=refused,send"
    record = tmp_path / "records" / "first"
    command = ["--host", north.base, "swarm", "launch", "--workspace", "north", "--provider", "codex"]
    command += ["--model", "gpt-6-luna", "--goal", goal]
    # Only the run's own directory is made. A missing parent is refused, and nothing is claimed for it.
    assert main([*command, "--agents", "1", "--record", str(record)]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "config" and alias_count(north) == 0
    assert not record.parent.exists()
    record.parent.mkdir()

    assert main([*command, "--agents", "3", "--record", str(record)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["record"] == {"path": str(record), "saved": True}
    # The same destination is refused before anything is claimed or run.
    assert main([*command, "--agents", "1", "--record", str(record)]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "config" and alias_count(north) == 3

    posts = as_role(north, "planner", "read_history", conversation_id=thread)["messages"]
    with connection(north.config.db_path) as db:
        requests = {
            row["request_id"]: (row["request_digest"], row["message_id"])
            for row in db.execute("SELECT request_id, request_digest, message_id FROM message_requests")
        }
        alias_ids = [row["id"] for row in db.execute("SELECT id FROM aliases")]
    before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in record.iterdir()}

    def forbidden(*args, **kwargs):
        pytest.fail("inspection tried to use the host, a token or a config")

    monkeypatch.delenv(remote.TOKEN_ENV)
    monkeypatch.setenv(remote.HOST_ENV, "https://unreachable.invalid")
    for owner, name in ((remote, "call"), (remote, "token"), (config, "load"), (subprocess, "Popen")):
        monkeypatch.setattr(owner, name, forbidden)
    assert main(["swarm", "inspect", str(record)]) == 0
    printed = capsys.readouterr().out
    first = json.loads(printed)
    assert before == {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in before}  # nothing was written

    run = first["run"]
    assert (run["id"], run["state"], run["damaged_records"]) == (report["run"], "finished", 0)
    assert (run["workspace"], run["provider"], run["model"], run["agents"]) == ("north", "codex", "gpt-6-luna", 3)
    prompt = launcher.PROMPT.format(agents=3, workspace="north", goal=goal)
    assert run["assignment"] == hashlib.sha256(prompt.encode()).hexdigest()
    assert first["states"] == {"untouched": 0, "admitted": 0, "may_have_started": 0, "returned": 3}
    shared = {"seat", "run", "assignment", "state", "alias", "code", "outcome", "seconds", "send_log", "sends"}
    assert all(set(seat) == shared for seat in first["seats"])  # a run with no assignments reads as it always did
    for seat, receipt in zip(first["seats"], report["seats"], strict=True):
        assert (seat["run"], seat["assignment"], seat["send_log"]) == (run["id"], run["assignment"], "complete")
        assert (seat["alias"], seat["code"], seat["outcome"]) == (receipt["alias"], receipt["code"], "completed")
        # Every post the board holds under the seat's alias is in its record, and nothing else is.
        known = {send["message_id"] for send in seat["sends"] if "message_id" in send}
        assert known == {post["message_id"] for post in posts if post.get("alias") == seat["alias"]}
    one, two, three = (seat["sends"] for seat in first["seats"])
    assert [send["status"] for send in one] == ["confirmed", "confirmed", "replayed"]
    plain, chosen, again = one
    # The bridge's own request ID is the host's key for the post, with the host's digest.
    assert requests[plain["request_id"]] == (plain["digest"], plain["message_id"])
    # The model's own request ID still replays on the host. The record keeps only its digest.
    answers = json.loads((fake_codex / "twice.json").read_text())
    assert [answer["created"] for answer in answers] == [True, False]
    assert chosen["request"] == again["request"] == hashlib.sha256(answers[0]["request_id"].encode()).hexdigest()
    assert chosen["request_id"] is None and again["request_id"] is None
    assert requests[answers[0]["request_id"]] == (chosen["digest"], chosen["message_id"])
    assert again["message_id"] == chosen["message_id"] != plain["message_id"]
    assert two == []  # a quiet seat is a known zero, not a gap
    assert [(send["status"], "message_id" in send) for send in three] == [("refused", False), ("confirmed", True)]
    assert three[0]["refusal"] in receipts.SEND_REFUSALS

    assert stat_modes(record) == {0o700, 0o600}
    kept = saved_bytes(record) + printed.encode()
    private = [north.tokens["guest"], north.base, thread, "synthetic post body", "chosen-by-the-model", "receipts "]
    for secret in (*private, "conv_not_on_this_board", "bearer", "binding", *alias_ids):
        assert secret.encode() not in kept, secret


def stat_modes(record: Path) -> set[int]:
    return {record.stat().st_mode & 0o7777} | {path.stat().st_mode & 0o7777 for path in record.iterdir()}


def test_a_seat_that_posts_and_then_outlives_its_deadline_keeps_its_post_on_record(workspace, fake_codex, tmp_path):
    north = workspace("north")
    thread = board_thread(north)

    def launch(goal: str, **options) -> dict:
        report = launcher.launch(
            north.base,
            north.tokens["guest"],
            workspace="north",
            provider="codex",
            model="gpt-6-luna",
            agents=1,
            goal=goal,
            **options,
        )
        return report["seats"][0]

    # The deadline is scaled from the same turn, measured here without the hang.
    measured = launch("receipts all=send")
    assert measured["outcome"] == "completed"
    overdue = launch("receipts all=send,hang", timeout=1.5 * measured["seconds"] + 2, record=str(tmp_path / "late"))
    assert overdue["outcome"] == "timed_out"

    saved = receipts.inspect(tmp_path / "late")
    [seat] = saved["seats"]
    # The run is finished as a run. Whether its seat's work is done is a separate reading.
    assert (saved["run"]["state"], seat["state"], seat["outcome"]) == ("finished", "returned", "timed_out")
    [send] = seat["sends"]
    posts = as_role(north, "planner", "read_history", conversation_id=thread)["messages"]
    assert send["status"] == "confirmed"
    assert [post["message_id"] for post in posts if post.get("alias") == seat["alias"]] == [send["message_id"]]


def test_a_killed_launcher_leaves_a_record_that_is_read_with_no_login_and_assumes_the_started_seat_ran(
    workspace, fake_codex, tmp_path
):
    north = workspace("north")
    thread = board_thread(north)
    record = tmp_path / "record"
    env = {**os.environ, remote.TOKEN_ENV: north.tokens["guest"], "TMPDIR": str(tmp_path)}
    command = [sys.executable, "-m", "baton.cli", "--host", north.base, "swarm", "launch", "--workspace", "north"]
    command += ["--provider", "codex", "--model", "gpt-6-luna", "--agents", "2", "--concurrency", "1"]
    command += ["--goal", "receipts all=send,hang", "--record", str(record)]
    process = subprocess.Popen(command, env=env, stdout=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 120
        while not (fake_codex / "hung").exists():
            assert process.poll() is None and time.monotonic() < deadline, "the client never started"
            time.sleep(0.05)
        process.kill()  # no handler runs, so nothing is finalized
        process.wait(timeout=30)
    finally:
        process.kill()
        if (fake_codex / "hung").exists():
            os.killpg(int((fake_codex / "hung").read_text()), signal.SIGKILL)

    bare = {name: value for name, value in os.environ.items() if not name.startswith("BATON")}
    read = subprocess.run(
        [sys.executable, "-m", "baton.cli", "swarm", "inspect", str(record)], env=bare, capture_output=True, text=True
    )
    assert read.returncode == 0, read.stdout
    saved = json.loads(read.stdout)
    assert (saved["run"]["state"], saved["run"]["ended_at"]) == ("unfinished", None)
    assert saved["states"] == {"untouched": 1, "admitted": 0, "may_have_started": 1, "returned": 0}
    started, waiting = saved["seats"]
    # Its log was never closed, so what it lists is known and what it may lack is not.
    assert (started["state"], started["outcome"], started["send_log"]) == ("may_have_started", None, "incomplete")
    assert started["alias"] and started["assignment"] == saved["run"]["assignment"]
    [send] = started["sends"]
    posts = as_role(north, "planner", "read_history", conversation_id=thread)["messages"]
    assert send["status"] == "confirmed" and [post["message_id"] for post in posts] == [send["message_id"]]
    assert (waiting["state"], waiting["alias"], waiting["send_log"], waiting["sends"]) == ("untouched", None, None, [])
    assert alias_count(north) == 1


class RecordedHost:
    """What a seat's bridge forwards a send to. It answers as `answer` says, or never answers."""

    def __init__(self, answer=None, first=lambda: None, is_error: bool = False) -> None:
        self.answer, self.first, self.is_error, self.calls = answer, first, is_error, []

    async def call_tool(self, name: str, arguments: dict) -> types.CallToolResult:
        self.calls.append(arguments)
        self.first()
        if self.answer is None:
            raise ConnectionError("no answer, after sending the-binding")
        body = {"result": self.answer(arguments)}
        return types.CallToolResult(content=[], structured_content=body, is_error=self.is_error)


POST = {"conversation_id": "conv_1", "text": "private words", "token": "the-binding"}
PLAN = dict(run="0a1b2c3d", workspace="north", provider="codex", model="m")


def stored(arguments: dict) -> dict:
    """The host's ordinary answer to a post it stored."""
    return {
        "message_id": "msg_" + "ab" * 8,
        "created": True,
        "request_id": arguments["request_id"],
        "conversation_id": arguments["conversation_id"],
    }


NEW, ASKED, SEEN = ("msg_" + pair * 8 for pair in ("ab", "cd", "ef"))  # the stored post, its parent, a cited post


def echoed(arguments: dict) -> dict:
    """A newer host's answer to a stored post: the references as sent, and the resolution as an action and target."""
    answer = stored(arguments)
    if arguments.get("references"):
        answer["references"] = arguments["references"]
    if arguments.get("resolution"):
        target = NEW if arguments["resolution"] == "open" else arguments["reply_to"]
        answer["resolution"] = {"action": arguments["resolution"], "message_id": target}
    return answer


def bridge_send(host: RecordedHost, log: receipts.SendLog, arguments: dict = POST) -> types.CallToolResult:
    return anyio.run(bridge.recorded_send, host, log, arguments, ("the-binding",))


def test_an_interrupted_or_damaged_record_is_read_conservatively_and_an_unsaved_send_is_never_sent(tmp_path):
    record = tmp_path / "run"
    plan = PLAN | {"agents": 5}
    recorder = receipts.create(record, **plan)
    version = recorder.assign("the prompt")
    assert all(recorder.note("admitted", seat=number) for number in (1, 2, 3, 4))
    assert all(recorder.identity(number, f"swarm-0a1b2c3d-{number}", "a41c") for number in (1, 2, 3))
    assert recorder.start(1, version) and recorder.start(2, version)
    recorder.settle(1, False)
    # Whatever a client or a host called its failure, the record keeps a word from its own lists.
    assert recorder.outcome(1, {"outcome": "failed", "reason": "arbitrary_output", "seconds": 1.5})
    assert recorder.outcome(4, {"outcome": "refused", "reason": "synthetic_login"})

    # Seat 2's bridge. Each send is saved before it is forwarded, and only a whole, matching answer settles it.
    seat_file = recorder.seat_file(2, "synthetic-alias-id")["record"]
    log, other = receipts.SendLog(seat_file), receipts.SendLog(seat_file)
    lost = RecordedHost()
    answer = bridge_send(lost, log)
    assert answer.is_error and answer.content[0].text == bridge.LOST and "binding" not in bridge.LOST
    assert len(lost.calls) == 1 and re.fullmatch(r"\d{8}T\d{6}Z-[a-f0-9]{12}", lost.calls[0]["request_id"])
    unproven = (
        RecordedHost(stored, is_error=True),  # an MCP error around a success-shaped body
        RecordedHost(lambda sent: stored(sent) | {"conversation_id": "conv_2"}),
        RecordedHost(lambda sent: stored(sent) | {"message_id": "msg_free text"}),
        RecordedHost(lambda sent: stored(sent) | {"message_id": "the-binding"}),
        RecordedHost(lambda sent: {key: value for key, value in stored(sent).items() if key != "message_id"}),
        RecordedHost(lambda sent: {"error": "storage_timeout"}),  # not a refusal the host makes before it stores
        RecordedHost(lambda sent: {"error": "forbidden", "message_id": "msg_" + "ab" * 8}),
        RecordedHost(lambda sent: {"error": "the-binding"}),  # a credential echoed where a code belongs
    )
    for host in unproven:
        assert "the-binding" not in bridge_send(host, log).model_dump_json()
    refusing = RecordedHost(lambda sent: {"error": "forbidden", "detail": "no access for the-binding"})
    assert "the-binding" not in bridge_send(refusing, log).model_dump_json()
    # Optional arguments a newer host takes. An answer without them does not confirm the send that used them.
    cited = POST | {"reply_to": ASKED, "resolution": "resolve", "references": [{"kind": "review", "message_id": SEEN}]}
    assert "The post may already be on the board" in bridge_send(RecordedHost(stored), log, cited).content[0].text
    assert not bridge_send(RecordedHost(echoed), log, cited).is_error
    echo = RecordedHost(stored)
    with ThreadPoolExecutor(2) as pool:  # two writers on one log lose nothing and tear nothing
        list(pool.map(lambda own: [bridge_send(echo, own) for _ in range(20)], (log, other)))
    # An answer that cannot be saved is not passed on as a success, and nothing is sent after it.
    closing = RecordedHost(stored, first=log.close)
    assert "Do not send this again" in bridge_send(closing, log).content[0].text
    nowhere = receipts.SendLog({**seat_file, "path": str(tmp_path / "absent")})
    for unsaved in (log, nowhere):
        assert "was not sent" in bridge_send(closing, unsaved).content[0].text
    assert len(closing.calls) == 1 and not (tmp_path / "absent").exists()

    saved = receipts.inspect(record)
    assert (saved["run"]["state"], saved["run"]["damaged_records"]) == ("unfinished", 0)
    assert [(seat["state"], seat["outcome"], seat.get("reason")) for seat in saved["seats"]] == [
        ("returned", "failed", "other"),
        ("may_have_started", None, None),  # a marker and no outcome
        ("admitted", None, None),
        ("admitted", "refused", "host_error"),
        ("untouched", None, None),
    ]
    sends = saved["seats"][1]["sends"]
    assert [send["status"] for send in sends] == [
        *["unknown"] * 9,
        "refused",
        "unknown",
        *["confirmed"] * 41,
        "unknown",
    ]
    assert sends[9]["refusal"] == "forbidden"
    assert all(("message_id" in send) == (send["status"] == "confirmed") for send in sends)
    assert sends[10]["digest"] == sends[11]["digest"] != sends[0]["digest"] == sends[12]["digest"]
    # The bridge that could not keep its log removed its marker. Seat 1's log was closed with its count.
    assert [seat["send_log"] for seat in saved["seats"]] == ["complete", "failed", None, None, None]
    assert sorted(os.listdir(record)) == ["intact-1", "run.jsonl", "sends-1.jsonl", "sends-2.jsonl"]
    assert saved["seats"][0]["sends"] == []

    # A line cut short by a death could have been any seat's marker. Nothing unanswered stays untouched.
    with open(record / "run.jsonl", "ab") as file:
        file.write(b'{"at":"20261220T000000Z","run":"0a1b')
    torn = receipts.inspect(record)
    assert (torn["run"]["state"], torn["run"]["damaged_records"]) == ("damaged", 1)
    assert [seat["state"] for seat in torn["seats"]] == [
        "returned",
        "may_have_started",
        "may_have_started",
        "admitted",
        "may_have_started",
    ]
    assert recorder.note("admitted", seat=5)  # a later line starts clean and is read, and the damage stays
    later = receipts.inspect(record)["run"]
    assert (later["state"], later["damaged_records"]) == ("damaged", 1)
    # A line that is not one of the known shapes is damage, and none of it is repeated.
    with open(record / "sends-1.jsonl", "ab") as file:
        file.write(b'{"event":"intent","text":"forged words"}\n')
    forged = receipts.inspect(record)
    assert (forged["seats"][0]["send_log"], forged["seats"][0]["sends"]) == ("damaged", [])
    assert "forged words" not in json.dumps(forged)
    # The launcher finds the send without an answer when the turn is over. It saves and starts nothing after that.
    recorder.settle(2, False)
    assert not recorder.saved and not recorder.note("aborted") and not recorder.start(3, version)
    recorder.close()
    # The writer takes fixed words only, and stops at the first line it cannot save.
    spare = receipts.create(tmp_path / "second", **plan)
    assert stat_modes(tmp_path / "second") == {0o700, 0o600}
    assert not spare.note("outcome", seat=5, outcome="failed", reason="no access for secret-login")
    assert not spare.saved
    for secret in ("private words", "the-binding", "synthetic", "conv_1", "secret-login", "arbitrary", ASKED, SEEN):
        assert secret not in json.dumps(receipts.inspect(record))
        assert secret.encode() not in saved_bytes(record, tmp_path / "second")

    def refused(path, *, making: bool = True) -> None:
        with pytest.raises(receipts.Unavailable):
            receipts.inspect(path)
        if making:
            with pytest.raises(receipts.Unavailable):
                receipts.create(path, **plan)

    refused(record.name)  # relative
    (tmp_path / "link").symlink_to(record)
    refused(tmp_path / "link")
    refused(tmp_path / "missing" / "run")  # only the run's own directory is ever made
    (tmp_path / "empty").mkdir(mode=0o700)
    refused(tmp_path / "empty")  # a directory the launch did not make is not taken over
    assert not (tmp_path / "missing").exists() and not os.listdir(tmp_path / "empty")
    with pytest.raises(receipts.Unavailable):  # the run is readable here, and only its reuse is refused
        receipts.create(record, **plan)
    for change, undo in (
        (lambda: record.chmod(0o750), lambda: record.chmod(0o700)),
        (lambda: (record / "run.jsonl").chmod(0o640), lambda: (record / "run.jsonl").chmod(0o600)),
        (lambda: (record / "notes").touch(mode=0o600), lambda: (record / "notes").unlink()),
        (lambda: os.link(record / "run.jsonl", tmp_path / "other-name"), lambda: (tmp_path / "other-name").unlink()),
    ):
        change()
        refused(record)
        undo()
    assert receipts.inspect(record)["run"]["id"] == "0a1b2c3d"


def started_run(path: Path, seats: int = 2) -> tuple[receipts.Recorder, receipts.SendLog]:
    """A record whose seats have all reached their start, and seat 1's bridge."""
    recorder = receipts.create(path, agents=seats, **PLAN)
    version = recorder.assign("the prompt")
    for seat in range(1, seats + 1):
        recorder.admit(seat)
        assert recorder.identity(seat, f"swarm-0a1b2c3d-{seat}", "a41c") and recorder.start(seat, version)
    return recorder, receipts.SendLog(recorder.seat_file(1, "synthetic-alias-id")["record"])


def test_a_record_reads_as_clean_only_when_every_line_is_there_and_follows_from_the_ones_before(tmp_path):
    record = tmp_path / "run"
    recorder, log = started_run(record)
    assert not bridge_send(RecordedHost(stored), log).is_error
    log.close()
    for seat in (1, 2):
        recorder.settle(seat, False)
        assert recorder.outcome(seat, {"outcome": "completed", "seconds": 1.0})
    assert recorder.note("finished")
    recorder.close()

    def clean() -> bool:
        try:
            saved = receipts.inspect(record)
        except receipts.Unavailable:
            return False
        sends = [send["status"] for seat in saved["seats"] for send in seat["sends"]]
        whole = saved["run"]["state"] == "finished" and saved["states"]["returned"] == 2 and sends == ["confirmed"]
        return whole and all(seat["send_log"] == "complete" for seat in saved["seats"])

    assert clean()
    files = {name: (record / name).read_bytes().splitlines(keepends=True) for name in ("run.jsonl", "sends-1.jsonl")}
    assert (len(files["run.jsonl"]), len(files["sends-1.jsonl"])) == (11, 5)  # a settling result has its `saved` line

    def reading(name: str, lines: list) -> dict | None:
        """What inspection says with one file rewritten. The file is put back afterwards."""
        (record / name).write_bytes(b"".join(line if isinstance(line, bytes) else line.encode() for line in lines))
        try:
            return None if clean() else receipts.inspect(record)
        except receipts.Unavailable:
            return {"seats": []}
        finally:
            (record / name).write_bytes(b"".join(files[name]))

    # No single missing line, in either file, still reads as a clean finished run. Nor does an emptied log.
    for name, lines in files.items():
        for missing in range(len(lines)):
            assert reading(name, lines[:missing] + lines[missing + 1 :]) is not None, (name, missing)
    for name in ("sends-1.jsonl", "sends-2.jsonl"):
        files[name] = (record / name).read_bytes().splitlines(keepends=True)
        emptied = reading(name, [])
        assert emptied and emptied["seats"][int(name[6]) - 1]["send_log"] == "damaged", name

    run = [json.loads(line) for line in files["run.jsonl"]]
    events = [(entry["event"], entry.get("seat")) for entry in run]

    def changed(change) -> dict | None:
        """The reading after `change` edits a copy of the launcher's lines in place, or returns other lines."""
        lines = [dict(entry) for entry in run]
        lines = change(lines) or lines
        return reading("run.jsonl", [json.dumps(line) + "\n" for line in lines])

    def damaged(change) -> dict:
        saved = changed(change)
        assert saved and saved["run"]["state"] == "damaged" and saved["run"]["damaged_records"]
        return saved

    damaged(lambda lines: lines.insert(2, lines[0]))  # a second plan
    damaged(lambda lines: [lines[0], lines[-1]])  # a plan and an end with nothing between
    damaged(lambda lines: lines.append({**lines[0], "event": []}))
    swapped = damaged(lambda lines: lines[events.index(("identity", 1))].update(alias="swarm-0a1b2c3d-2"))
    assert swapped["seats"][0]["alias"] is None
    # A post with no start marker before it is a possible start, whatever outcome follows.
    unmarked = damaged(lambda lines: lines.__delitem__(events.index(("starting", 1))))
    assert (unmarked["seats"][0]["state"], unmarked["seats"][0]["outcome"]) == ("may_have_started", None)
    assert unmarked["seats"][0]["sends"][0]["status"] == "confirmed"

    def never_started(seat: int):
        return lambda lines: lines[events.index(("outcome", seat))].update(outcome="not_started")

    # A start marker with the launcher's word that nothing ran is no returned client. With a post it contradicts.
    quiet = changed(never_started(2))
    assert quiet and (quiet["run"]["state"], quiet["seats"][1]["state"]) == ("finished", "admitted")
    assert damaged(never_started(1))["seats"][0]["state"] == "may_have_started"
    # Only a plan that says so makes a run an assigned one. A well-shaped binding line on this run is damage
    # wherever it sits and whoever wrote it. It gives no seat an assignment and takes no start, outcome or send.
    stray = {"at": run[0]["at"], "run": run[0]["run"], "event": "bound", "seat": 1}
    stray |= {"assignment_id": "part-1", "assignment_version": 1, "targets": []}
    for place, change in ((1, {}), (len(run), {}), (1, {"run": "11111111"}), (1, {"seat": 9})):
        strayed = damaged(lambda lines, place=place, line=stray | change: lines.insert(place, line))
        assert strayed["states"]["returned"] == 2 and strayed["run"]["damaged_records"] == 1, (place, change)
        assert not any(set(receipts.WORK) & set(seat) for seat in strayed["seats"]), (place, change)
        assert strayed["seats"][0]["sends"][0]["status"] == "confirmed", (place, change)
    # A send line without what its status needs is not a confirmed send.
    result = json.loads(files["sends-1.jsonl"][2])
    del result["message_id"]
    sent = files["sends-1.jsonl"]
    bare = reading("sends-1.jsonl", [*sent[:2], json.dumps(result) + "\n", *sent[3:]])
    assert bare and (bare["seats"][0]["send_log"], bare["seats"][0]["sends"][0]["status"]) == ("damaged", "unknown")


def test_only_the_hosts_own_whole_answer_confirms_or_refuses_a_send():
    sent = POST | {"request_id": "20261220T000000Z-0123456789ab"}
    review = [{"kind": "review", "message_id": SEEN}]

    def status(answer, arguments=sent, is_error=False) -> str:
        return receipts.verdict(answer, is_error, arguments)["status"]

    assert receipts.verdict(stored(sent), False, sent) == {"status": "confirmed", "message_id": NEW}
    assert receipts.verdict(stored(sent) | {"created": False}, False, sent) == {"status": "replayed", "message_id": NEW}
    # Each resolution is confirmed only by its own action on its own target, on a first answer and on a replay.
    for action, target, wrong in (("open", NEW, ASKED), ("resolve", ASKED, NEW), ("reopen", ASKED, NEW)):
        asked = sent | {"reply_to": ASKED, "resolution": action, "references": review}
        whole = echoed(asked)
        assert whole["resolution"] == {"action": action, "message_id": target}
        assert (status(whole, asked), status(whole | {"created": False}, asked)) == ("confirmed", "replayed")
        other = "resolve" if action != "resolve" else "reopen"
        for resolution in (
            None,
            action,
            {"action": action, "message_id": wrong},
            {"action": other, "message_id": target},
        ):
            assert status(whole | {"resolution": resolution}, asked) == "unknown", (action, resolution)
        absent = {name: value for name, value in whole.items() if name != "resolution"}
        assert status(absent, asked) == "unknown"
        correction = [{"kind": "correction", "message_id": SEEN}]
        for references in (None, [], correction, [*review, *correction]):
            assert status(whole | {"references": references}, asked) == "unknown", (action, references)
        assert status({name: value for name, value in whole.items() if name != "references"}, asked) == "unknown"
    # `resolve` and `reopen` name the post replied to. With none sent, or an action the host lacks, nothing is proved.
    for odd in ({"resolution": "resolve"}, {"resolution": "answered", "reply_to": ASKED}, {"resolution": ["open"]}):
        asked = sent | odd
        guess = stored(asked) | {"resolution": {"action": asked["resolution"], "message_id": asked.get("reply_to")}}
        assert status(guess, asked) == "unknown", odd

    # The host's fixed refusals, as a tool result or as the guard's error. A post limit names which limit.
    for code in ("unknown_role", "insufficient_scope", "forbidden", "idempotency_conflict", "rate_limited"):
        for is_error in (False, True):
            refusal = receipts.verdict({"error": code, "detail": "free words"}, is_error, sent)
            assert refusal == {"status": "refused", "refusal": code}
        assert status({"error": code, "detail": "free words", "more": "free words"}) == "unknown"
    for limit in ("posts_per_alias", "posts_per_credential"):
        limited = {"error": "limit_exceeded", "detail": "free words", "limit": limit}
        assert receipts.verdict(limited, True, sent) == {"status": "refused", "refusal": "limit_exceeded"}
    for limit in ("aliases_per_credential", "free words", None, ["posts_per_alias"]):
        assert status({"error": "limit_exceeded", "limit": limit}) == "unknown"
    assert status({"error": "limit_exceeded"}) == "unknown"
    assert status({"error": "forbidden", "limit": "posts_per_alias"}) == "unknown"
    for unexpected in (None, "text", [], {}, {"error": None}, {"error": "host_unreachable"}, {"error": ["forbidden"]}):
        assert status(unexpected) == "unknown", unexpected


def test_a_send_log_counts_only_its_own_runs_lines_for_its_own_seat(tmp_path):
    record = tmp_path / "run"
    recorder, log = started_run(record, seats=1)
    assert not bridge_send(RecordedHost(stored), log).is_error
    recorder.settle(1, False)
    assert recorder.outcome(1, {"outcome": "completed", "seconds": 1.0}) and recorder.note("finished")
    recorder.close()
    path = record / "sends-1.jsonl"
    good = path.read_bytes()
    [seat] = receipts.inspect(record)["seats"]
    assert (seat["send_log"], [send["status"] for send in seat["sends"]]) == ("complete", ["confirmed"])
    # A send sent after the launcher closed the log is refused and never reaches the host.
    late = RecordedHost(stored)
    assert "was not sent" in bridge_send(late, log).content[0].text and not late.calls
    assert path.read_bytes() == good and stat_modes(record) == {0o700, 0o600}

    intent = json.loads(good.splitlines()[1])
    plan = (record / "run.jsonl").read_bytes().splitlines(keepends=True)[0]
    # Lines of another run, another seat or another kind are damage. So is a made request ID that is not its digest.
    forged = {
        "another run's lines": (good.replace(b"0a1b2c3d", b"11111111"), []),
        "another seat's lines": (good.replace(b'"seat":1', b'"seat":2'), []),
        "another request ID": (good.replace(intent["request"].encode(), b"0" * 64), []),
        # The stock parser would keep the last of two keys and read this as the bridge's own line.
        "a key given twice": (good.replace(b'"request_id":"', b'"request_id":null,"request_id":"'), []),
        "a launcher's line": (good + plan, ["confirmed"]),
        "a line nested too deep to read": (good + b'{"odd":' + b"[" * 10000 + b"]" * 10000 + b"}\n", ["confirmed"]),
        "cut short": (good[:-20], ["confirmed"]),
    }
    for name, (content, listed) in forged.items():
        path.write_bytes(content)
        [seat] = receipts.inspect(record)["seats"]
        assert (seat["send_log"], [send["status"] for send in seat["sends"]]) == ("damaged", listed), name


def test_a_bridge_sends_only_into_the_open_log_of_its_own_seat_and_a_lost_answer_is_never_settled_clean(
    tmp_path, monkeypatch
):
    def sends(record: Path) -> tuple:
        [seat] = receipts.inspect(record)["seats"]
        return seat["send_log"], [send["status"] for send in seat["sends"]]

    # A blank file under the log's name is not the log the launcher opened. Nothing is sent into it.
    recorder, log = started_run(tmp_path / "blank", seats=1)
    log.close()
    (tmp_path / "blank" / "sends-1.jsonl").unlink()
    (tmp_path / "blank" / "sends-1.jsonl").touch(mode=0o600)
    fresh, host = receipts.SendLog(recorder.seat_file(1, "synthetic-alias-id")["record"]), RecordedHost(stored)
    assert "was not sent" in bridge_send(host, fresh).content[0].text and not host.calls
    recorder.settle(1, False)
    assert not recorder.saved and sends(tmp_path / "blank") == ("damaged", [])

    # A log cut short before the launcher closes it is not closed as a clean one.
    recorder, log = started_run(tmp_path / "cut", seats=1)
    assert not bridge_send(RecordedHost(stored), log).is_error
    with open(tmp_path / "cut" / "sends-1.jsonl", "r+b") as file:
        file.truncate(file.seek(0, os.SEEK_END) - 20)
    recorder.settle(1, False)
    assert not recorder.saved and sends(tmp_path / "cut")[0] == "damaged"

    # The launcher killed the client in the middle of a send. The send stays unknown and the record goes on.
    recorder, log = started_run(tmp_path / "killed", seats=1)
    assert log.intent(POST)[1]
    recorder.settle(1, True)
    assert recorder.saved and recorder.outcome(1, {"outcome": "timed_out", "seconds": 1.0})
    assert sends(tmp_path / "killed") == ("incomplete", ["unknown"])

    def unsent(log: receipts.SendLog) -> bool:
        host = RecordedHost(stored)
        return "was not sent" in bridge_send(host, log).content[0].text and not host.calls

    def bridge(recorder: receipts.Recorder) -> receipts.SendLog:
        return receipts.SendLog(recorder.seat_file(1, "synthetic-alias-id")["record"])

    # Someone's unrelated private file under the log's name takes no send and is left exactly as it was.
    recorder, log = started_run(tmp_path / "linked", seats=1)
    log.close()
    unrelated = tmp_path / "unrelated"
    unrelated.write_bytes(b"someone's own words\n")
    unrelated.chmod(0o600)
    (tmp_path / "linked" / "sends-1.jsonl").unlink()
    os.link(unrelated, tmp_path / "linked" / "sends-1.jsonl")
    assert unsent(bridge(recorder))
    assert (stat.S_IMODE(unrelated.stat().st_mode), unrelated.read_bytes()) == (0o600, b"someone's own words\n")
    assert sorted(os.listdir(tmp_path / "linked")) == ["run.jsonl", "sends-1.jsonl"]  # only the marker went
    recorder.settle(1, False)
    assert not recorder.saved and unrelated.read_bytes() == b"someone's own words\n"

    # The log is removed while the bridge waits for its lock. The file is judged after the wait, so nothing is sent.
    recorder, log = started_run(tmp_path / "waited", seats=1)
    lock = journal._lock

    def removed_meanwhile(fd, mode, wait=None):
        (tmp_path / "waited" / "sends-1.jsonl").unlink(missing_ok=True)
        return lock(fd, mode)

    monkeypatch.setattr(journal, "_lock", removed_meanwhile)
    assert unsent(log)
    monkeypatch.undo()
    recorder.settle(1, False)
    assert not recorder.saved and not recorder.outcome(1, {"outcome": "completed"})

    # The bridge alone could not open its log, or could not save an intent. It sent nothing, and the client then
    # finished a quiet turn. Neither is closed as a clean, complete log.
    append, opening = journal._append, datadir.open_file

    def full_disk(fd, line):
        if line["event"] in failing:
            raise OSError("no space left on device")
        append(fd, line)

    def unopened(*call, **where):
        raise OSError("too many open files")

    recorder, _ = started_run(tmp_path / "unopened", seats=1)
    monkeypatch.setattr(datadir, "open_file", unopened)
    shut = bridge(recorder)
    monkeypatch.setattr(datadir, "open_file", opening)
    assert unsent(shut)
    recorder.settle(1, False)
    assert not recorder.saved and sends(tmp_path / "unopened") == ("failed", [])
    assert sorted(os.listdir(tmp_path / "unopened")) == ["run.jsonl", "sends-1.jsonl"]

    recorder, log = started_run(tmp_path / "unsaved", seats=1)
    failing = ["intent"]
    monkeypatch.setattr(journal, "_append", full_disk)
    assert unsent(log)
    monkeypatch.undo()
    assert unsent(bridge(recorder))  # another bridge of the same seat sends nothing after the failure either
    recorder.settle(1, False)
    assert not recorder.saved and not recorder.note("finished") and sends(tmp_path / "unsaved") == ("failed", [])

    # The answer cannot be saved and the marker cannot be removed either, and then the disk has room again.
    recorder, log = started_run(tmp_path / "full", seats=1)
    failing = ["result"]

    def stuck(name, **where):
        raise OSError("input/output error")

    monkeypatch.setattr(journal, "_append", full_disk)
    monkeypatch.setattr(os, "unlink", stuck)
    assert "Do not send this again" in bridge_send(RecordedHost(stored), log).content[0].text
    monkeypatch.undo()
    recorder.settle(1, False)
    assert not recorder.saved and not recorder.outcome(1, {"outcome": "completed"}) and not recorder.note("finished")
    assert recorder.report()["record"]["saved"] is False
    assert sends(tmp_path / "full") == ("incomplete", ["unknown"])
    assert receipts.inspect(tmp_path / "full")["run"]["state"] == "unfinished"


@pytest.mark.parametrize("target", ["run.jsonl", "sends-1.jsonl", "the directory"])
@pytest.mark.parametrize("change", ["removed", "readable by others", "given a second name"])
def test_a_record_that_is_no_longer_the_private_file_it_was_takes_no_more_lines(tmp_path, target, change):
    record = tmp_path / "run"
    recorder, log = started_run(record, seats=1)
    path = record if target == "the directory" else record / target
    if change == "readable by others":
        path.chmod(0o755 if path.is_dir() else 0o644)
    elif path.is_dir():  # another directory under the same name, with or without the old one kept
        path.rename(tmp_path / "moved")
        path.mkdir(mode=0o700)
    elif change == "removed":
        path.unlink()
    else:
        os.link(path, tmp_path / "second-name")

    host = RecordedHost(stored)
    if target != "run.jsonl":  # the bridge sends nothing it cannot record, and the launcher learns of it
        assert "was not sent" in bridge_send(host, log).content[0].text and not host.calls
        recorder.settle(1, False)
    else:
        assert not recorder.note("outcome", seat=1, outcome="completed")
    assert not recorder.saved and not recorder.start(1, "0" * 64) and recorder.report()["record"]["saved"] is False
    if (tmp_path / "moved").exists():
        assert not os.listdir(record)  # nothing was written into the directory that took the name


def test_a_record_inside_the_shared_queue_is_refused_before_anything_is_made(shared_queue, monkeypatch):
    monkeypatch.setattr(remote, "call", lambda *args, **kwargs: pytest.fail("the host was asked"))
    before = sorted(os.listdir(shared_queue))
    respelled = "/" + str(shared_queue / "nested")  # `//tmp/...` names the same place on Linux
    for inside in (shared_queue, shared_queue / "run", shared_queue / "deeper" / "run", respelled):
        with pytest.raises(config.ConfigError):
            launcher.launch(
                "host", "synthetic", workspace="a", provider="codex", model="m", agents=1, goal="g", record=str(inside)
            )
    assert sorted(os.listdir(shared_queue)) == before == ["limit"]
    assert queue.snapshot() == dict(limit=2, active=0, waiting=0, groups=[])


def test_a_record_that_cannot_be_saved_starts_no_client_and_is_never_reported_as_a_clean_run(
    workspace, tmp_path, monkeypatch, capsys
):
    north = workspace("north", max_claims_per_credential_per_hour=5)
    double = Scripted(tmp_path / "runs", "ok", "ok", "ok", "ok")
    monkeypatch.setitem(PROVIDERS, "double", double)
    monkeypatch.setenv(remote.TOKEN_ENV, north.tokens["guest"])
    append, fails_at, forwarded = journal._append, ["starting"], []

    def seat_bridge(directory: Path) -> None:
        """One send by the seat's own bridge, made here while the launcher is starting the seat's client."""
        run = json.loads((directory / "run.jsonl").read_text().splitlines()[0])["run"]
        log = receipts.SendLog({"path": str(directory), "run": run, "seat": 1, "alias_id": "synthetic-alias-id"})
        host = RecordedHost(stored)
        assert bridge_send(host, log).is_error
        forwarded.append(len(host.calls))
        log.close()

    def full_disk(fd, record):
        if record["event"] in fails_at:
            raise OSError("no space left on device")
        append(fd, record)

    def launch(name: str, agents: int, bearer: str = north.tokens["guest"], **options):
        report = launcher.launch(
            north.base,
            bearer,
            workspace="north",
            provider="double",
            model="m",
            agents=agents,
            goal="g",
            concurrency=1,
            record=str(tmp_path / name),
            **options,
        )
        return report, receipts.inspect(tmp_path / name)

    monkeypatch.setattr(journal, "_append", full_disk)
    # The marker before a start cannot be saved, so no client starts, for this seat or the next.
    report, saved = launch("unmarked", 2)
    assert [(seat["outcome"], seat["reason"]) for seat in report["seats"]] == [("failed", "local_setup")] * 2
    assert not report["record"]["saved"] and not os.listdir(double.directory)
    assert saved["run"]["state"] == "unfinished"
    assert [seat["state"] for seat in saved["seats"]] == ["admitted", "untouched"]
    # Every seat completes and the last line cannot be saved. The command does not report success.
    fails_at[:] = ["finished"]
    command = ["--host", north.base, "swarm", "launch", "--workspace", "north", "--provider", "double", "--model", "m"]
    assert main([*command, "--agents", "1", "--goal", "g", "--record", str(tmp_path / "unfinished")]) == 1
    printed = json.loads(capsys.readouterr().out)
    assert (printed["error"], printed["completed"], printed["record"]["saved"]) == ("swarm_unrecorded", 1, False)
    saved = receipts.inspect(tmp_path / "unfinished")
    assert (saved["run"]["state"], saved["seats"][0]["outcome"]) == ("unfinished", "completed")
    # A bridge that cannot save a send's intent sends nothing. One that cannot save the answer leaves the send
    # unknown. Either way the client can finish its turn, and the launcher still reports an unsaved record.
    for name, event, sent in (("unsent", "intent", 0), ("unanswered", "result", 1)):
        fails_at[:] = [event]
        double.before_turn = lambda name=name: seat_bridge(tmp_path / name)
        report, saved = launch(name, 1)
        double.before_turn = lambda: None
        assert (report["completed"], report["record"]["saved"], forwarded.pop()) == (1, False, sent)
        [seat] = saved["seats"]
        assert (saved["run"]["state"], seat["state"], seat["outcome"]) == ("unfinished", "may_have_started", None)
        assert (seat["send_log"], [send["status"] for send in seat["sends"]]) == ("failed", ["unknown"] * sent)

    fails_at.clear()
    # The host admits one more alias. The seat it refuses was admitted here and never launched.
    report, saved = launch("refused", 2)
    assert [seat["outcome"] for seat in report["seats"]] == ["completed", "refused"]
    ran, turned_away = saved["seats"]
    assert saved["run"]["state"] == "finished"
    assert (ran["state"], ran["send_log"], ran["sends"]) == ("returned", "complete", [])
    assert (turned_away["state"], turned_away["outcome"], turned_away["reason"]) == (
        "admitted",
        "refused",
        "limit_exceeded",
    )
    assert turned_away["alias"] is None and turned_away["send_log"] is None
    # A launch stopped before it admits a seat leaves that work untouched, with the launcher's word that it ended.
    stop = threading.Event()
    stop.set()
    report, saved = launch("stopped", 1, stop=stop)
    assert (saved["run"]["state"], saved["seats"][0]["state"], saved["seats"][0]["outcome"]) == (
        "finished",
        "untouched",
        "not_started",
    )
    # A launch refused before dispatch says so, and its destination is spent.
    with pytest.raises(BatonError):
        launch("spent", 1, bearer="not-a-token")
    saved = receipts.inspect(tmp_path / "spent")
    assert (saved["run"]["state"], saved["run"]["assignment"], saved["states"]["untouched"]) == ("aborted", None, 1)
    assert alias_count(north) == 5
    assert sorted(name for name in os.listdir(double.directory) if name.isdigit()) == ["0", "1", "2", "3"]


class LosesReply:
    """The real host behind a seat's bridge. It stores each send, and the reply never reaches the bridge."""

    def __init__(self, host: Host, binding: str) -> None:
        self.host, self.binding, self.answers = host, binding, []

    async def call_tool(self, name: str, arguments: dict) -> types.CallToolResult:
        sent = {**arguments, "token": self.binding}
        self.answers.append(await anyio.to_thread.run_sync(lambda: as_role(self.host, "guest", name, **sent)))
        raise ConnectionError("the reply was lost")


def board_rows(host: Host) -> dict[str, list]:
    tables = ("posts", "message_requests", "deliveries", "events", "aliases", "post_resolutions", "post_references")
    with connection(host.config.db_path) as db:
        return {
            table: [[row[key] for key in row.keys()] for row in db.execute(f"SELECT * FROM {table}")]
            for table in tables
        }


def test_a_post_whose_reply_was_lost_is_found_by_a_supervisors_read_and_nothing_is_sent_or_released(
    workspace, tmp_path, monkeypatch, capsys
):
    north = workspace("north")
    made = as_role(north, "planner", "create_conversation", title="Open?", participants=["planner", "worker"])
    thread = made["conversation_id"]
    record = tmp_path / "run"
    # Each seat has its own assignment, which the host is never told and the report still carries.
    work = identities([{"id": "part-1", "version": 1}, {"id": "part-2", "version": 2}])
    recorder = receipts.create(record, agents=2, work=work, **PLAN)
    versions = {number: receipts.prompt_digest(f"the prompt of seat {number}") for number in (1, 2)}
    recorder.assign("the prompt", list(versions.values()))
    seats = {}
    for number in (1, 2):
        bound = as_role(north, "guest", "claim_alias", name=f"swarm-0a1b2c3d-{number}", passphrase="synthetic words")
        recorder.admit(number)
        assert recorder.identity(number, bound["alias"], bound["code"]) and recorder.start(number, versions[number])
        log = receipts.SendLog(recorder.seat_file(number, bound["alias_id"])["record"])
        seats[number] = (bound, log, LosesReply(north, bound["binding_token"]))
    bound, log, lossy = seats[1]
    post = {"conversation_id": thread, "text": "synthetic post body"}
    assert bridge_send(lossy, log, post).is_error
    review = [{"kind": "review", "message_id": lossy.answers[0]["message_id"]}]
    cited = post | {"resolution": "open", "references": review}
    chosen = post | {"request_id": time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-chosen-by-the-model"}
    assert bridge_send(lossy, log, cited).is_error and bridge_send(lossy, log, chosen).is_error
    # The host stored all three, on the board and in nobody's mailbox.
    assert [(answer["created"], answer["seqs"]) for answer in lossy.answers] == [(True, {})] * 3
    assert lossy.answers[1]["resolution"]["action"] == "open" and lossy.answers[1]["references"] == review
    assert bridge_send(RecordedHost(), log, post).is_error  # this one never reached the host
    bridge_send(RecordedHost(lambda sent: {"error": "unknown_conversation"}), log, post)
    assert not bridge_send(RecordedHost(stored), log, post).is_error
    recorder.settle(1, True)
    recorder.outcome(1, {"outcome": "interrupted"})
    assert bridge_send(seats[2][2], seats[2][1], post).is_error  # seat 2's launcher died with the client running
    recorder.close()

    stored_rows, saved_files = board_rows(north), saved_bytes(record)
    offline = receipts.inspect(record)
    statuses = [send["status"] for send in offline["seats"][0]["sends"]]
    assert statuses == ["unknown", "unknown", "unknown", "unknown", "refused", "confirmed"]
    with connection(north.config.db_path) as db:
        placed = {row["id"]: row["conversation_seq"] for row in db.execute("SELECT id, conversation_seq FROM posts")}

    def reconciled(role: str, base: str = north.base) -> tuple[int, dict, str]:
        monkeypatch.setenv(remote.TOKEN_ENV, north.tokens[role])
        status = main(["--host", base, "swarm", "reconcile", str(record)])
        printed = capsys.readouterr().out
        return status, json.loads(printed), printed

    # Long after any retry of these request IDs would be refused as too old, the saved receipt is still read.
    monkeypatch.setattr(message_content, "REQUEST_MAX_AGE", timedelta(0))
    requests: list[str] = []

    def counted(name: str):
        real = getattr(ClientSession, name)

        async def method(self, *args, **kwargs):
            requests.append(name)
            return await real(self, *args, **kwargs)

        return method

    with monkeypatch.context() as patch:
        for name in ("list_tools", "call_tool"):  # every tools/list the MCP client sends, its own included
            patch.setattr(ClientSession, name, counted(name))
        status, report, printed = reconciled("planner")
        assert status == 0, printed
        assert reconciled("planner")[1] == report
    # Each command lists the host's tools once and then makes one call for each send it asks about. Nothing is
    # carried from one command to the next.
    assert requests == ["list_tools", "call_tool", "call_tool", "call_tool", "call_tool"] * 2
    assert report["run"] == {"id": "0a1b2c3d", "state": "unfinished", "damaged_records": 0, "workspace": "north"}
    assert report["host"] == {"asked": 4, "failure": None} and report["released"] == 0
    assert report["observed"] == {"committed": 3, "unknown": 2}
    assert report["page"] == {"offset": 0, "unknown_sends": 5, "next_offset": None, "remaining": 0}
    first, second = report["seats"]
    assert (first["seat"], first["alias"], first["code"]) == (1, bound["alias"], bound["code"])
    assert assigned_to([first, second]) == work
    # What the host shows now is beside what the run saved, how the client ended and how far the seat came.
    assert (first["state"], first["outcome"], second["state"], second["outcome"]) == (
        "returned",
        "interrupted",
        "may_have_started",
        None,
    )
    plain, reviewed, explicit, unsent = first["sends"]
    assert all(send["local_status"] == "unknown" for send in (*first["sends"], *second["sends"]))
    stored_ids = (lossy.answers[0]["message_id"], lossy.answers[1]["message_id"], seats[2][2].answers[0]["message_id"])
    for send, message_id in zip((plain, reviewed, second["sends"][0]), stored_ids, strict=True):
        assert send["host"] == {
            "status": "committed",
            "message_id": message_id,
            "conversation_id": thread,
            "seq": placed[message_id],
        }
    # The post under the model's own request ID is on the board, and its saved digest of that ID proves nothing.
    assert explicit["request_id"] is None
    assert explicit["host"] == {"status": "unknown", "reason": "explicit_request_id"}
    assert unsent["host"] == {"status": "unknown", "reason": "not_proven"}
    private = [bound["alias_id"], bound["binding_token"], "synthetic post body", "chosen-by-the-model"]
    for secret in (*private, *north.tokens.values(), north.base):
        assert secret not in printed, secret
    # Only reads happened: the board, the record and its offline reading are as they were. The calls are audited.
    assert board_rows(north) == stored_rows and saved_bytes(record) == saved_files
    assert receipts.inspect(record) == offline
    audited = [json.loads(line) for line in north.config.audit_path.read_text().splitlines()]
    assert sum(line["tool"] == recovery.TOOL and line["outcome"] == "ok" for line in audited) == 8

    # One exact question. Evidence that is not all this one post's gets the same bare answer as no post at all.
    asked = {"workspace": "north", "seat_alias": first["alias"], "seat_code": first["code"]}
    asked |= {name: plain[name] for name in ("request_id", "digest")}
    assert as_role(north, "planner", recovery.TOOL, **asked) == {**asked, **plain["host"]}
    # The host still refuses a bare `alias` or `code` on any tool, this one included.
    with pytest.raises(BatonError) as named:
        as_role(north, "planner", recovery.TOOL, **asked, alias=first["alias"], code=first["code"])
    assert named.value.code == "forbidden_field"
    changes = (
        {"workspace": "south"},
        {"seat_alias": second["alias"]},
        {"seat_code": "0000" if asked["seat_code"] != "0000" else "1111"},
        {"digest": reviewed["digest"]},
        {"request_id": reviewed["request_id"]},
        {"request_id": unsent["request_id"]},
        {"seat_alias": "not an alias"},
    )
    for change in changes:
        assert as_role(north, "planner", recovery.TOOL, **(asked | change)) == {"status": "unknown"}, change
    # A persistent agent that cannot read the thread learns nothing. A guest, bound or not, may not ask.
    assert as_role(north, "auditor", recovery.TOOL, **asked) == {"status": "unknown"}
    status, hidden, _ = reconciled("auditor")
    assert status == 0 and hidden["observed"] == {"committed": 0, "unknown": 5}
    assert {send["host"]["reason"] for seat in hidden["seats"] for send in seat["sends"]} == {
        "not_proven",
        "explicit_request_id",
    }
    for proof in ({}, {"token": bound["binding_token"]}):
        with pytest.raises(BatonError) as refusal:
            as_role(north, "guest", recovery.TOOL, **asked, **proof)
        assert refusal.value.code == "forbidden"
    assert recovery.TOOL not in bridge.TOOLS
    status, refused, printed = reconciled("guest")
    assert (status, refused["error"]) == (1, "swarm_unreconciled")
    assert refused["host"] == {"asked": 1, "failure": "forbidden"}
    # The page ends at the refused send and nothing more is asked.
    assert [send["host"] for seat in refused["seats"] for send in seat["sends"]] == [
        {"status": "unknown", "reason": "forbidden"}
    ]
    assert refused["page"] == {"offset": 0, "unknown_sends": 5, "next_offset": 0, "remaining": 5}
    # A host that cannot be reached is asked once, and the command says so.
    status, away, printed = reconciled("planner", f"http://127.0.0.1:{free_port()}")
    assert (status, away["host"]) == (1, {"asked": 1, "failure": "host_unreachable"})
    assert away["observed"] == {"committed": 0, "unknown": 1}
    monkeypatch.delenv(remote.HOST_ENV, raising=False)
    assert main(["swarm", "reconcile", str(record)]) == 2
    assert "acts through a host" in json.loads(capsys.readouterr().out)["detail"]
    assert board_rows(north) == stored_rows and saved_bytes(record) == saved_files


def test_a_conditional_step_whose_reply_was_lost_is_reconciled_with_its_condition_as_part_of_the_proof(
    workspace, tmp_path
):
    """A seat closes an open post on the step it read, and the reply is lost. The record still reconciles."""
    close = POST | {"reply_to": ASKED, "resolution": "resolve", "resolution_seen": SEEN}
    close["request_id"] = "20261220T000000Z-0123456789ab"
    whole = echoed(close)
    whole["resolution"]["seen"] = SEEN

    def status(answer: dict, arguments: dict = close) -> str:
        return receipts.verdict(answer, False, arguments)["status"]

    # Only an answer that repeats the condition confirms the send. An older host would have taken the step
    # whatever the post's latest step was, so its answer proves nothing.
    assert (status(whole), status(whole | {"created": False})) == ("confirmed", "replayed")
    for seen in ({}, {"seen": ASKED}, {"seen": None}):
        answered = whole | {"resolution": {"action": "resolve", "message_id": ASKED, **seen}}
        assert status(answered) == "unknown", seen
    for odd in ({"resolution": "open"}, {"resolution": None}, {"resolution_seen": ""}, {"resolution_seen": 7}):
        assert status(whole, close | odd) == "unknown", odd
    # The condition is part of the request's identity, and a send without one keeps the digest it always had.
    unconditional = {name: value for name, value in close.items() if name != "resolution_seen"}
    assert receipts.send_digest("alias", close) != receipts.send_digest("alias", unconditional)
    assert receipts.send_digest("alias", close | {"resolution_seen": None}) == receipts.send_digest(
        "alias", unconditional
    )

    north = workspace("north")
    made = as_role(north, "planner", "create_conversation", title="Open?", participants=["planner", "worker"])
    thread = made["conversation_id"]
    opened = as_role(north, "planner", "send_message", conversation_id=thread, text="synthetic lead", resolution="open")
    lead = opened["message_id"]
    record = tmp_path / "run"
    recorder = receipts.create(record, agents=1, **PLAN)
    version = recorder.assign("the prompt")
    bound = as_role(north, "guest", "claim_alias", name="swarm-0a1b2c3d-1", passphrase="synthetic words")
    recorder.admit(1)
    assert recorder.identity(1, bound["alias"], bound["code"]) and recorder.start(1, version)
    log = receipts.SendLog(recorder.seat_file(1, bound["alias_id"])["record"])
    lossy = LosesReply(north, bound["binding_token"])
    step = {"reply_to": lead, "resolution": "resolve", "resolution_seen": lead}
    assert bridge_send(lossy, log, {"conversation_id": thread, "text": "synthetic close", **step}).is_error
    recorder.settle(1, True)
    recorder.outcome(1, {"outcome": "interrupted"})
    recorder.close()
    # The host took the step and said so. The seat's record has only the intent, with the condition in its digest.
    [answer] = lossy.answers
    assert answer["created"] and answer["resolution"] == {"action": "resolve", "message_id": lead, "seen": lead}
    sent = {"conversation_id": thread, "text": "synthetic close", **step, "request_id": answer["request_id"]}
    digest = receipts.send_digest(bound["alias_id"], sent)
    [saved] = receipts.inspect(record)["seats"][0]["sends"]
    assert (saved["status"], saved["request_id"], saved["digest"]) == ("unknown", answer["request_id"], digest)

    def kept() -> list[int]:
        tables = ("posts", "deliveries", "post_resolutions", "message_requests")
        with connection(north.config.db_path) as db:
            return [db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in tables]

    # The post is reopened. The stored send is still found by its saved evidence, and only under its own condition.
    again = {"conversation_id": thread, "text": "synthetic reopen", "reply_to": lead, "resolution": "reopen"}
    assert as_role(north, "planner", "send_message", **again)["created"]
    stored_rows = kept()
    asked = {"workspace": "north", "seat_alias": bound["alias"], "seat_code": bound["code"]}
    asked |= {"request_id": answer["request_id"], "digest": digest}
    found = as_role(north, "planner", recovery.TOOL, **asked)
    assert {name: found[name] for name in ("status", "message_id", "conversation_id", *asked)} == {
        "status": "committed",
        "message_id": answer["message_id"],
        "conversation_id": thread,
        **asked,
    }
    for other in (None, answer["message_id"]):
        changed = receipts.send_digest(bound["alias_id"], sent | {"resolution_seen": other})
        assert as_role(north, "planner", recovery.TOOL, **(asked | {"digest": changed})) == {"status": "unknown"}
    # A retry of the same request replays its first answer, though the post has moved on since.
    replay = as_role(north, "guest", "send_message", token=bound["binding_token"], **sent)
    assert receipts.verdict(replay, False, sent) == {"status": "replayed", "message_id": answer["message_id"]}
    # A new close on that same read is stale now. The host refuses it and stores nothing.
    with pytest.raises(BatonError) as stale:
        as_role(north, "guest", "send_message", token=bound["binding_token"], **(sent | {"request_id": None}))
    assert stale.value.code == "invalid_request" and kept() == stored_rows


def test_a_reconcile_trusts_only_a_whole_matching_answer_and_asks_nothing_it_cannot_prove(
    tmp_path, monkeypatch, capsys
):
    record = tmp_path / "run"
    recorder, log = started_run(record, seats=1)
    chosen = POST | {"request_id": "20261220T000000Z-chosen-by-the-model"}
    for arguments in (POST, chosen, POST, POST):  # the second is saved only as a hash of the model's own ID
        bridge_send(RecordedHost(), log, arguments)
    recorder.close()
    asked_of_host: list[dict] = []
    opened: list[int] = []
    found = {"message_id": NEW, "conversation_id": "conv_" + "12" * 8, "seq": 7}
    committed = {"status": "committed", **found}
    explicit = {"status": "unknown", "reason": "explicit_request_id"}

    def sent(answer, **shape) -> types.CallToolResult:
        """The MCP result the host makes for an answer: one text block of JSON and the same object beside it."""
        text = types.TextContent(type="text", text=json.dumps(answer))
        made = {"content": [text], "structured_content": answer if isinstance(answer, dict) else None}
        return types.CallToolResult(**(made | {"is_error": False} | shape))

    def host(answer):
        """A connection whose `ask` reads each answer off the wire as the command does, and that can break."""

        async def ask(asked: dict) -> object:
            asked_of_host.append(asked)
            made = answer(asked)
            return recovery.whole(made if isinstance(made, types.CallToolResult) else sent(made))

        @asynccontextmanager
        async def connect():
            opened.append(1)
            try:
                yield ask
            except ConnectionError:  # as the real session reports a transport that failed under a call
                raise remote.RemoteRefusal("host_unreachable", "the-secret") from None

        return connect

    def good(asked: dict) -> dict:
        return {"status": "committed", **asked, **found}

    def beside(asked: dict, text, structured) -> types.CallToolResult:
        """Proof whose text block gives one `seq` and whose structured content gives another."""
        return sent(good(asked) | {"seq": text}, structured_content=good(asked) | {"seq": structured})

    def hosts(report: dict) -> list[dict]:
        return [send["host"] for seat in report["seats"] for send in seat["sends"]]

    def forbidden(*args, **kwargs):
        pytest.fail("a page with nothing to ask about reached for the host or a token")

    readings = Readings()
    saved, files = readings.inspect(record), saved_bytes(record)

    def repeat(expected, connect):
        # Reusing a reading saves exactly one inspection and never reuses the host's answer.
        calls = list(asked_of_host)
        asked_of_host.clear()
        with monkeypatch.context() as patch:
            patch.setattr(receipts, "inspect", lambda path: pytest.fail("duplicate inspection"))
            shared = recovery.reconcile(record, connect, expected["page"]["offset"], readings=readings)
        assert shared == expected and shared["released"] == 0 and asked_of_host == calls
        assert readings.inspect(record) == saved and saved_bytes(record) == files

    report = recovery.reconcile(record, host(good))
    repeat(report, host(good))
    assert hosts(report) == [committed, explicit, committed, committed]
    assert not set(receipts.WORK) & set(report["seats"][0])  # a run with no assignments reports none
    assert report["host"] == {"asked": 3, "failure": None}
    assert report["page"] == {"offset": 0, "unknown_sends": 4, "next_offset": None, "remaining": 0}
    identity = {"workspace": "north", "seat_alias": "swarm-0a1b2c3d-1", "seat_code": "a41c"}
    assert all(asked.keys() == set(recovery.ASKED) and asked == asked | identity for asked in asked_of_host)

    # Only the whole answer the host makes, repeating the question, is proof. Anything else ends the page there.
    extra = types.TextContent(type="text", text="the-secret")
    twice = '{"status":"unknown",' + json.dumps(found)[1:-1] + ',"status":"committed"}'
    deep = types.TextContent(type="text", text='{"odd":' + "[" * 10000 + "0" + "]" * 10000 + "}")
    unwritable = {"odd": object()}
    unproven = {
        "not an object": lambda asked: None,
        "words": lambda asked: "committed, says the-secret",
        "no echo": lambda asked: committed,
        "a surplus field": lambda asked: good(asked) | {"note": "the-secret"},
        "another digest": lambda asked: good(asked) | {"digest": "0" * 64},
        "another seat": lambda asked: good(asked) | {"seat_alias": "swarm-0a1b2c3d-2"},
        "another status": lambda asked: good(asked) | {"status": "confirmed"},
        "a free message ID": lambda asked: good(asked) | {"message_id": "msg_the-secret"},
        "a free conversation ID": lambda asked: good(asked) | {"conversation_id": "the-secret"},
        "a true seq": lambda asked: good(asked) | {"seq": True},
        "seq 0": lambda asked: good(asked) | {"seq": 0},
        "unknown with words": lambda asked: {"status": "unknown", "detail": "the-secret"},
        "proof beside an error": lambda asked: good(asked) | {"error": "the-secret"},
        "an MCP error around proof": lambda asked: sent(good(asked), is_error=True),
        "unknown beside proof": lambda asked: sent(good(asked), structured_content={"status": "unknown"}),
        "proof beside unknown": lambda asked: sent({"status": "unknown"}, structured_content=good(asked)),
        "proof in text only": lambda asked: sent(good(asked), structured_content=None),
        # Equal in Python, and not the same answer: a whole number beside a true or a fraction, either way round.
        "a true seq beside 1": lambda asked: beside(asked, 1, True),
        "seq 1 beside a true": lambda asked: beside(asked, True, 1),
        "seq 7.0 beside 7": lambda asked: beside(asked, 7, 7.0),
        "seq 7 beside 7.0": lambda asked: beside(asked, 7.0, 7),
        "a second block": lambda asked: sent(good(asked), content=[*sent(good(asked)).content, extra]),
        "no block": lambda asked: sent(good(asked), content=[]),
        "a key given twice": lambda asked: sent(good(asked), content=[types.TextContent(type="text", text=twice)]),
        "text nested too deep to read": lambda asked: sent(good(asked), content=[deep]),
        "a member that cannot be written": lambda asked: sent(good(asked), structured_content=good(asked) | unwritable),
    }
    for name, answer in unproven.items():
        report = recovery.reconcile(record, host(answer))
        assert hosts(report) == [{"status": "unknown", "reason": "malformed_answer"}], name
        assert report["host"] == {"asked": 1, "failure": "malformed_answer"}, name
        assert report["page"]["next_offset"] == 0 and "the-secret" not in json.dumps(report), name

    # A failed call ends the page too. What was shown before it is kept, and the host's own words are not.
    def raises(code: str):
        def fail(asked: dict):
            raise remote.RemoteRefusal(code, "the-secret")

        return fail

    def breaks(asked: dict):
        raise ConnectionError("the-secret")

    failing = (
        (breaks, "host_unreachable"),  # the connection fails under the second lookup
        (raises("storage_timeout"), "host_error"),
        (raises("unsupported_by_host"), "unsupported_by_host"),
        (lambda asked: {"error": "forbidden", "detail": "the-secret"}, "forbidden"),
        # A host that names the launcher's own word for a missing token is still a host that was asked.
        (lambda asked: {"error": "credential_unavailable", "detail": "the-secret"}, "host_error"),
        (lambda asked: sent(good(asked), is_error=True), "malformed_answer"),
        (lambda asked: sent(good(asked), content=[deep]), "malformed_answer"),
    )

    def then(second):
        calls = iter((good, second))
        return host(lambda asked: next(calls)(asked))

    for second, word in failing:
        opened.clear()
        asked_of_host.clear()
        report = recovery.reconcile(record, then(second))
        assert report["host"] == {"asked": 2, "failure": word} and "the-secret" not in json.dumps(report)
        assert len(opened) == 1  # one connection for the page, and none opened again after the failure
        assert hosts(report) == [committed, explicit, {"status": "unknown", "reason": word}]
        # The page says where to ask again: at the send that got no answer, with it and one more still to go.
        assert report["page"] == {"offset": 0, "unknown_sends": 4, "next_offset": 2, "remaining": 2}
        repeat(report, then(second))
        assert len(opened) == 2
    assert hosts(recovery.reconcile(record, host(good), 2)) == [committed, committed]

    # A bare unknown is a complete answer, so the other lookups still happen.
    def unknown_answer(asked: dict) -> dict:
        return {"status": "unknown"}

    asked_of_host.clear()
    unanswered = recovery.reconcile(record, host(unknown_answer))
    repeat(unanswered, host(unknown_answer))
    assert unanswered["host"] == {"asked": 3, "failure": None}

    # A connection that cannot be opened, as to a host without the tool, is the first lookup's failure.
    @asynccontextmanager
    async def closed():
        raise remote.RemoteRefusal("unsupported_by_host", "the-secret")
        yield

    report = recovery.reconcile(record, closed)
    assert report["host"] == {"asked": 1, "failure": "unsupported_by_host"} and report["page"]["next_offset"] == 0
    assert hosts(report) == [{"status": "unknown", "reason": "unsupported_by_host"}]

    # A token command that fails is run once. Its words are not printed, nothing is sent and the exit says so.
    # So is one that prints bytes that are not text, and one that cannot be read as a command at all.
    runs, command, binary = tmp_path / "token-runs", tmp_path / "token-command", tmp_path / "token-bytes"
    command.write_text(f"#!{sys.executable}\nimport sys\nopen({str(runs)!r}, 'a').write('x')\nsys.exit('the-secret')\n")
    binary.write_text(f"#!{sys.executable}\nimport sys\nsys.stdout.buffer.write(b'\\xff\\xfe the-secret')\n")
    command.chmod(0o700)
    binary.chmod(0o700)
    real_token, lookups = remote.token, []

    def counted_token() -> str:
        lookups.append(os.environ[remote.TOKEN_COMMAND_ENV])
        return real_token()

    for unreadable in (str(command), str(binary), "   ", "'the-secret", "the-secret\\"):
        lookups.clear()
        with monkeypatch.context() as patch:
            patch.delenv(remote.TOKEN_ENV, raising=False)
            patch.setenv(remote.TOKEN_COMMAND_ENV, unreadable)
            patch.setattr(remote, "session", forbidden)
            patch.setattr(remote, "token", counted_token)
            assert main(["--host", "https://unreachable.invalid", "swarm", "reconcile", str(record)]) == 1
        printed = capsys.readouterr().out
        unread = json.loads(printed)
        assert unread["error"] == "swarm_unreconciled" and lookups == [unreadable]
        assert unread["host"] == {"asked": 0, "failure": "credential_unavailable"}, unreadable
        assert hosts(unread) == [{"status": "unknown", "reason": "credential_unavailable"}]
        assert unread["page"]["next_offset"] == 0
        assert "the-secret" not in printed and str(command) not in printed
    assert runs.read_text() == "x"
    # One command lists one page of the unknown sends, in the record's order whether or not each can be asked
    # about. Following next_offset reaches every one of them once, and a skipped send costs no call.
    unknown = [send["request"] for send in receipts.inspect(record)["seats"][0]["sends"]]
    pages, offset = [], 0
    with monkeypatch.context() as patch:
        patch.setattr(recovery, "PAGE", 2)
        while offset is not None:
            asked_of_host.clear()
            pages.append(recovery.reconcile(record, host(good), offset))
            repeat(pages[-1], host(good))
            assert len(asked_of_host) == pages[-1]["host"]["asked"]
            offset = pages[-1]["page"]["next_offset"]
        patch.setattr(recovery, "PAGE", 1)
        assert hosts(recovery.reconcile(record, forbidden, 1)) == [explicit]  # past the one before it, with no call
    assert [page["page"] for page in pages] == [
        {"offset": 0, "unknown_sends": 4, "next_offset": 2, "remaining": 2},
        {"offset": 2, "unknown_sends": 4, "next_offset": None, "remaining": 0},
    ]
    assert [hosts(page) for page in pages] == [[committed, explicit], [committed, committed]]
    listed = [send["request"] for page in pages for seat in page["seats"] for send in seat["sends"]]
    assert listed == unknown and len(set(listed)) == 4
    past = recovery.reconcile(record, forbidden, 9)
    assert (past["seats"], past["page"]["next_offset"], past["page"]["remaining"]) == ([], None, 0)
    # An offset that is not a whole number from 0 is refused before the record or the host is read.
    with monkeypatch.context() as patch:
        for owner, name in ((remote, "session"), (remote, "token"), (receipts, "inspect")):
            patch.setattr(owner, name, forbidden)
        for bad in (-1, True, "1"):
            with pytest.raises(BatonError):
                recovery.reconcile(record, forbidden, bad)
        for bad in ("-1", "1.5", "next"):
            with pytest.raises(SystemExit):
                main(["--host", "https://unreachable.invalid", "swarm", "reconcile", str(record), f"--offset={bad}"])
    capsys.readouterr()

    # A torn log is still read line by line. A forged line with a request ID that is not its digest is not asked.
    intent = json.loads((record / "sends-1.jsonl").read_bytes().splitlines()[1])
    forged = intent | {"send": "f" * 16, "request_id": "20261220T000000Z-0123456789ab"}
    with open(record / "sends-1.jsonl", "ab") as file:
        file.write(json.dumps(forged).encode() + b'\n{"at":"2026')
    asked_of_host.clear()
    with pytest.raises(OSError):
        recovery.reconcile(record, forbidden, readings=readings)
    torn = recovery.reconcile(record, host(good))
    assert (torn["seats"][0]["send_log"], torn["host"]["asked"], len(hosts(torn))) == ("damaged", 3, 4)
    assert forged["request_id"] not in json.dumps([torn, asked_of_host])

    # The launcher's word that no client ran contradicts a send beside it, so that send is not asked about.
    recorder, log = started_run(tmp_path / "never", seats=1)
    bridge_send(RecordedHost(), log)
    assert recorder.outcome(1, {"outcome": "failed", "reason": "client_not_started"})
    recorder.close()
    never = recovery.reconcile(tmp_path / "never", forbidden)
    assert hosts(never) == [{"status": "unknown", "reason": "unusable_record"}]
    assert recovery.reconcile(tmp_path / "never", forbidden, readings=readings) == never
    quiet = tmp_path / "quiet"
    receipts.create(quiet, agents=1, **PLAN).close()
    empty = recovery.reconcile(quiet, forbidden, readings=readings)
    assert empty == recovery.reconcile(quiet, forbidden) and empty["page"]["unknown_sends"] == 0
    # A seat whose saved alias is not this run's own has no identity to ask about, so no host or token is used.
    other = tmp_path / "other"
    recorder = receipts.create(other, agents=1, **PLAN)
    version = recorder.assign("the prompt")
    recorder.admit(1)
    assert recorder.identity(1, "swarm-ffffffff-1", "a41c") and recorder.start(1, version)
    bridge_send(RecordedHost(), receipts.SendLog(recorder.seat_file(1, "synthetic-alias-id")["record"]))
    recorder.close()
    for owner, name in ((remote, "session"), (remote, "call"), (remote, "token")):
        monkeypatch.setattr(owner, name, forbidden)
    assert main(["--host", "https://unreachable.invalid", "swarm", "reconcile", str(other)]) == 0
    nameless = json.loads(capsys.readouterr().out)
    assert (nameless["host"], nameless["run"]["state"]) == ({"asked": 0, "failure": None}, "damaged")
    assert hosts(nameless) == [{"status": "unknown", "reason": "unusable_record"}]
    # A directory that is not a run's record is refused before anything else.
    assert main(["--host", "https://unreachable.invalid", "swarm", "reconcile", str(tmp_path / "missing")]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "config"


def assignments_file(path: Path, workspace: str, *entries: dict) -> Path:
    path.write_text(json.dumps({"workspace": workspace, "assignments": list(entries)}))
    return path


def identities(work: list[dict]) -> list[dict]:
    """What every report says of each assignment in a file: its ID, version and targets, and never its task."""
    return [
        {"assignment_id": one["id"], "assignment_version": one["version"], "targets": one.get("targets", [])}
        for one in work
    ]


def assigned_to(seats: list[dict]) -> list[dict]:
    return [{name: seat[name] for name in receipts.WORK} for seat in seats]


def unchanged(record: Path) -> dict:
    return {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in record.iterdir()}


def offline(monkeypatch) -> None:
    """From here on, any use of a host, a token, a config or a client fails the test."""

    def forbidden(*args, **kwargs):
        pytest.fail("a local read tried to use the host, a token, a config or a client")

    monkeypatch.delenv(remote.TOKEN_ENV, raising=False)
    monkeypatch.setenv(remote.HOST_ENV, "https://unreachable.invalid")
    for owner, name in ((remote, "call"), (remote, "token"), (config, "load"), (subprocess, "Popen")):
        monkeypatch.setattr(owner, name, forbidden)


def test_swarm_dashboard_reloads_only_the_selected_private_record_without_restarting_work(
    tmp_path, monkeypatch, capsys
):
    from baton.swarm.dashboard import snapshot
    from baton.swarm.dashboard.server import Server

    record = tmp_path / "private-run"
    with closing(receipts.create(record, agents=2, **PLAN)) as writer:
        digest = writer.assign("private prompt")
        writer.admit(1)
        assert writer.identity(1, "swarm-0a1b2c3d-1", "a41c") and writer.start(1, digest)
        offline(monkeypatch)
        before = unchanged(record)
        assert main(["swarm", "dashboard", str(record), "--json"]) == 0
        first = json.loads(capsys.readouterr().out)
        assert first["record"]["states"]["may_have_started"] == first["record"]["states"]["untouched"] == 1
        with Server(lambda: snapshot(record, None)) as server:
            assert server.server_address[0] == "127.0.0.1"
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()

            def fetch(path, status=200, method="GET", host=server.host):
                with closing(HTTPConnection(*server.server_address, timeout=5)) as conn:
                    conn.request(method, path, headers={"Host": host})
                    response = conn.getresponse()
                    assert response.status == status
                    assert response.getheader("Cache-Control") == "no-store"
                    assert response.getheader("Referrer-Policy") == "no-referrer"
                    assert "default-src 'none'" in response.getheader("Content-Security-Policy")
                    assert response.getheader("Access-Control-Allow-Origin") is None
                    return response.read().decode()

            try:
                home = server.prefix
                report = home + "report.json"
                fetch("/", 404)
                fetch("/report.json", 404)
                fetch(home + "../run.jsonl", 404)
                fetch(report, 421, host="elsewhere.invalid")
                fetch(report, 405, method="POST")
                assert not fetch(home, method="HEAD")
                page = fetch(home)
                assert 'rel="alternate" type="application/json" href="report.json"' in page
                assert 'http-equiv="refresh"' not in page and 'http-equiv="refresh"' in fetch(home + "watch")
                assert "<script" not in page and fetch(home + "style.css")
                data = fetch(report)
                assert json.loads(data) == first
                for private in ("private prompt", digest, "swarm-0a1b2c3d-1", "a41c", str(record)):
                    assert private not in page + data
                assert unchanged(record) == before

                writer.settle(1, False)
                assert writer.outcome(1, {"outcome": "failed", "reason": "client_exit_status"})
                changed = unchanged(record)
                updated = json.loads(fetch(report))["record"]
                assert updated["outcomes"]["failed"] == 1 and updated["states"]["may_have_started"] == 0
                assert "client_exit_status" in fetch(home) and unchanged(record) == changed
                record.rename(tmp_path / "moved")
                assert "client_exit_status" not in fetch(report, 503)
                assert str(record) not in fetch(home, 503)
            finally:
                server.shutdown()
                thread.join()
            assert home not in capsys.readouterr().err


def test_two_assigned_seats_share_a_goal_and_each_post_is_traced_to_its_own_assignment(
    workspace, fake_codex, tmp_path, monkeypatch, capsys
):
    north = workspace("north")
    thread = board_thread(north)
    earlier = as_role(north, "planner", "send_message", conversation_id=thread, text="Two places left to check")
    earlier, absent = earlier["message_id"], "msg_" + "0" * 16  # the second is well formed and on no board
    work = [
        {"id": "check-7", "version": 2, "task": "Review the bakery hours", "targets": [earlier]},
        {"id": "Menu.3", "version": 1, "task": "Recheck the cafe menu", "targets": [absent, earlier]},
    ]
    assignments_file(tmp_path / "tasks.json", "north", *work)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(remote.TOKEN_ENV, north.tokens["guest"])
    goal, record = "Recheck what the old evidence supports", tmp_path / "record"
    command = ["--host", north.base, "swarm", "launch", "--workspace", "north", "--provider", "codex"]
    command += ["--model", "gpt-6-luna", "--goal", goal, "--record", str(record)]

    assert main([*command, "--assignments", "tasks.json"]) == 0  # a plain relative path
    launched = capsys.readouterr().out
    report = json.loads(launched)
    assert (report["requested"], report["completed"]) == (2, 2)
    assert assigned_to(report["seats"]) == identities(work)
    notes = {note["id"]: note for note in map(json.loads, (fake_codex / "assigned.jsonl").read_text().splitlines())}
    shared = launcher.PROMPT.format(agents=2, workspace="north", goal=goal)
    for mine, other in (work, work[::-1]):
        note = notes[mine["id"]]
        # Both seats ran at once under the one goal. Each was told its own work and nothing of the other's.
        assert note["together"] == 2 and note["prompt"].startswith(shared)
        assert mine["task"] in note["prompt"] and note["version"] == str(mine["version"])
        assert other["task"] not in note["prompt"] and other["id"] not in note["prompt"]
    # A seat reads a target by its exact ID through its own bridge. One that is not there is only unavailable.
    assert notes["check-7"]["read"] == ["Two places left to check"]
    assert notes["Menu.3"]["read"] == [None, "Two places left to check"]
    # Only the post that declared a review is one. Being given a target, and reading it, links nothing to it.
    reviews = as_role(north, "planner", "list_references", message_id=earlier)["references"]
    assert [entry["message_id"] for entry in reviews] == [notes["check-7"]["message_id"]]
    history = as_role(north, "planner", "read_history", conversation_id=thread)["messages"]
    posts = {post["message_id"]: post for post in history}

    before = unchanged(record)
    offline(monkeypatch)
    assert main(["swarm", "inspect", str(record)]) == 0
    inspected = capsys.readouterr().out
    assert main(["swarm", "status", str(record)]) == 0
    brief = capsys.readouterr().out
    assert unchanged(record) == before  # neither read wrote anything
    saved, status = json.loads(inspected), json.loads(brief)
    # The run keeps the digest of what every seat shared, and each seat the digest of its own whole prompt.
    assert saved["run"]["assignment"] == receipts.prompt_digest(shared)
    assert assigned_to(saved["seats"]) == identities(work)
    assert status["queue"] == dict(limit=None, active=0, waiting=0, groups=[])
    run = {"id": report["run"], "state": "finished", "damaged_records": 0, "workspace": "north", "agents": 2}
    assert (status["record"]["run"], status["record"]["states"]) == (run, saved["states"])
    for seat, short in zip(saved["seats"], status["record"]["seats"], strict=True):
        note = notes[seat["assignment_id"]]
        assert seat["assignment"] == receipts.prompt_digest(note["prompt"])
        # The seat's one saved send is the post its alias made, and the post never names the assignment.
        [send] = seat["sends"]
        post = posts[send["message_id"]]
        assert (send["message_id"], post["alias"], post["text"]) == (
            note["message_id"],
            seat["alias"],
            "synthetic finding",
        )
        # The short account has the same seat, with its sends counted and neither listed nor given targets.
        counted = {"sends": {"confirmed": 1, "replayed": 0, "refused": 0, "unknown": 0}}
        assert short == {name: value for name, value in seat.items() if name in short} | counted
        assert short["assignment_id"] == seat["assignment_id"] and "targets" not in short
    kept = saved_bytes(record) + (launched + inspected + brief).encode()
    for secret in (north.tokens["guest"], north.base, goal, "bakery", "cafe", "tasks.json", "synthetic finding"):
        assert secret.encode() not in kept, secret


def test_an_interrupted_assigned_run_keeps_every_planned_seat_on_record_with_its_own_work(
    workspace, shared_queue, tmp_path, monkeypatch, capsys
):
    north = workspace("north")
    double = Scripted(tmp_path / "runs", "ok", "hang")
    monkeypatch.setitem(PROVIDERS, "double", double)
    work = [{"id": f"part-{number}", "version": number, "task": f"synthetic task {number}"} for number in (1, 2, 3)]
    work[2]["targets"] = [SEEN]
    record, stop = tmp_path / "record", threading.Event()

    def interrupt() -> None:
        """Stop the launch once the second seat's client is running."""
        deadline = time.monotonic() + 60
        while not ((double.directory / "seen-1").exists() or stop.is_set()) and time.monotonic() < deadline:
            time.sleep(0.02)
        stop.set()

    watcher = threading.Thread(target=interrupt)
    watcher.start()
    try:
        report = launcher.launch(
            north.base,
            north.tokens["guest"],
            workspace="north",
            provider="double",
            model="m",
            assignments=assignments_file(tmp_path / "tasks.json", "north", *work),
            goal="shared synthetic goal",
            concurrency=1,
            stop=stop,
            record=str(record),
        )
    finally:
        stop.set()
        watcher.join()

    assert [seat["outcome"] for seat in report["seats"]] == ["completed", "interrupted", "not_started"]
    assert assigned_to(report["seats"]) == identities(work) and report["seats"][2]["alias"] is None
    # The two clients that ran were each given the shared goal and then one assignment, its own.
    prompts = [(double.directory / f"prompt-{number}").read_text() for number in (0, 1)]
    shared = launcher.PROMPT.format(agents=3, workspace="north", goal="shared synthetic goal")
    for prompt, one in zip(prompts, work[:2], strict=True):
        assert prompt.startswith(shared) and prompt.count("synthetic task") == 1 and one["task"] in prompt
        assert prompt.count("Your assignment ") == 1 and f"Your assignment {one['id']}, version" in prompt

    before = unchanged(record)
    offline(monkeypatch)
    saved = receipts.inspect(record)
    assert main(["swarm", "status", str(record)]) == 0
    printed = capsys.readouterr().out
    status = json.loads(printed)
    assert unchanged(record) == before
    # The seat that was never reached is on record with the work planned for it, and with no prompt of its own yet.
    assert saved["run"]["state"] == "finished" and assigned_to(saved["seats"]) == identities(work)
    assert [seat["assignment"] for seat in saved["seats"]] == [*map(receipts.prompt_digest, prompts), None]
    # The queue's capacity is one account and the run's seats another. An interrupted client is a returned one.
    assert status["queue"] == dict(limit=2, active=0, waiting=0, groups=[])
    assert status["record"]["states"] == {"untouched": 1, "admitted": 0, "may_have_started": 0, "returned": 2}
    assert [(seat["assignment_id"], seat["state"], seat["outcome"]) for seat in status["record"]["seats"]] == [
        ("part-1", "returned", "completed"),
        ("part-2", "returned", "interrupted"),
        ("part-3", "untouched", "not_started"),
    ]
    kept = saved_bytes(record) + printed.encode() + json.dumps(report).encode()
    for secret in ("synthetic task", "shared synthetic goal", "tasks.json", north.tokens["guest"]):
        assert secret.encode() not in kept, secret


def test_a_damaged_assignment_costs_one_seat_its_identity_and_no_other_seat_its_evidence(tmp_path, monkeypatch, capsys):
    record, append, writes = tmp_path / "run", journal._append, []
    monkeypatch.setattr(journal, "_append", lambda fd, *lines: writes.append(len(lines)) or append(fd, *lines))
    work = identities([{"id": f"part-{seat}", "version": seat} for seat in (1, 2, 3, 4)])
    work[0]["targets"] = [SEEN, ASKED]
    recorder = receipts.create(record, agents=4, work=work, **PLAN)
    assert writes == [1, 4]  # the plan, then every seat's binding in one write with one sync
    own = [receipts.prompt_digest(f"the prompt of seat {seat}") for seat in (1, 2, 3, 4)]
    shared = recorder.assign("the shared prompt", own)  # each seat's own digest is saved before any seat starts
    # Seat 1's client was stopped and seat 2's is still running when the launcher dies. Each had one post
    # stored and one answer lost. Seat 3 has an alias and no client, and seat 4 was never reached.
    for seat in (1, 2, 3):
        recorder.admit(seat)
        assert recorder.identity(seat, f"swarm-0a1b2c3d-{seat}", "a41c")
    for seat in (1, 2):
        assert recorder.start(seat, own[seat - 1])
        log = receipts.SendLog(recorder.seat_file(seat, "synthetic-alias-id")["record"])
        assert not bridge_send(RecordedHost(stored), log).is_error and bridge_send(RecordedHost(), log).is_error
        log.close()
    recorder.settle(1, True)
    assert recorder.outcome(1, {"outcome": "interrupted", "seconds": 1.0})
    recorder.close()

    saved, before = receipts.inspect(record), unchanged(record)
    assert (saved["run"]["state"], saved["run"]["assignment"]) == ("unfinished", shared)
    assert assigned_to(saved["seats"]) == work
    assert [seat["assignment"] for seat in saved["seats"]] == [own[0], own[1], None, None]
    offline(monkeypatch)
    assert main(["swarm", "status", str(record)]) == 0
    printed = capsys.readouterr().out
    assert unchanged(record) == before
    # A started seat with no outcome is kept apart from a returned one, whatever it posted. Sends are counted
    # by what each answer showed and are not listed.
    brief = [
        (seat["assignment_id"], seat["state"], seat["outcome"], seat["send_log"], *seat["sends"].values())
        for seat in json.loads(printed)["record"]["seats"]
    ]
    assert brief == [
        ("part-1", "returned", "interrupted", "complete", 1, 0, 0, 1),
        ("part-2", "may_have_started", None, "incomplete", 1, 0, 0, 1),
        ("part-3", "admitted", None, None, 0, 0, 0, 0),
        ("part-4", "untouched", None, None, 0, 0, 0, 0),
    ]
    assert not any(private in printed for private in ("private words", "msg_", "request", "the prompt"))

    good = (record / "run.jsonl").read_bytes()
    events = [(line["event"], line.get("seat")) for line in map(json.loads, good.splitlines())]
    asked: list[dict] = []

    @asynccontextmanager
    async def connect():
        async def ask(question: dict) -> dict:
            asked.append(question)
            return {"status": "unknown"}

        yield ask

    def damaged(change, read=receipts.inspect) -> dict:
        """What `read` says after `change` edits a copy of the launcher's lines. The file is put back afterwards."""
        lines = [json.loads(line) for line in good.splitlines()]
        change(lines)
        (record / "run.jsonl").write_bytes(b"".join(json.dumps(line).encode() + b"\n" for line in lines))
        try:
            said = read(record)
        finally:
            (record / "run.jsonl").write_bytes(good)
        assert said["run"]["state"] == "damaged" and "forged words" not in json.dumps(said)
        return said

    def at(event: str, seat: int) -> int:
        return events.index((event, seat))

    def binding(seat: int, **fields):
        return lambda lines: lines[at("bound", seat)].update(fields)

    def start(seat: int, digest: str):
        return lambda lines: lines[at("starting", seat)].update(assignment=digest)

    def only(*bound: int) -> list:
        return [f"part-{seat}" if seat in bound else None for seat in (1, 2, 3, 4)]

    # A seat keeps a binding only from this run's own line, saved with the plan, that has the digest the plan
    # holds for it. Any other binding line is damage and changes no seat's assignment, its own seat's included.
    # Nothing is taken from a line's position, so no later seat shifts into a gap.
    cases = {
        "a malformed version": (binding(4, assignment_version=False), only(1, 2, 3)),
        "a field the record never holds": (binding(1, task="forged words"), only(2, 3, 4)),
        "another well-shaped version": (binding(2, assignment_version=9), only(1, 3, 4)),
        "another seat's ID": (binding(3, assignment_id="part-1"), only(1, 2, 4)),
        "other targets": (binding(1, targets=[SEEN]), only(2, 3, 4)),
        "a missing binding": (lambda lines: lines.pop(at("bound", 2)), only(1, 3, 4)),
        "every binding missing": (lambda lines: lines.__delitem__(slice(at("bound", 1), at("bound", 4) + 1)), only()),
        "a binding saved after dispatch": (lambda lines: lines.append(lines.pop(at("bound", 4))), only(1, 2, 3)),
        "a late copy of a binding": (lambda lines: lines.append(dict(lines[at("bound", 1)])), only(1, 2, 3, 4)),
        "another run's binding": (
            lambda lines: lines.insert(at("bound", 1), lines[at("bound", 1)] | {"run": "11111111"}),
            only(1, 2, 3, 4),
        ),
    }
    for name, (change, kept) in cases.items():
        seats = damaged(change)["seats"]
        assert [seat.get("assignment_id") for seat in seats] == kept, name
        assert not any(set(receipts.WORK) & set(seat) for seat, bound in zip(seats, kept, strict=True) if not bound), (
            name
        )
        # Every other line is read as it was: the returned seat keeps its outcome and each seat its alias.
        # With the record damaged, a seat with no outcome is held as possibly started.
        assert [(seat["state"], seat["outcome"]) for seat in seats] == [
            ("returned", "interrupted"),
            *[("may_have_started", None)] * 3,
        ], name
        assert [seat["alias"] for seat in seats] == [*(f"swarm-0a1b2c3d-{seat}" for seat in (1, 2, 3)), None], name
    # The host is still asked about both seats' unknown sends, and only a seat with a sound binding carries one.
    report = damaged(binding(1, assignment_version=False), lambda path: recovery.reconcile(path, connect))
    assert (report["host"]["asked"], len(asked)) == (2, 2)
    assert [seat.get("assignment_id") for seat in report["seats"]] == [None, "part-2"]
    # A start marker counts only with the digest the run saved for that seat beforehand. Any other digest
    # leaves that seat held with no start, and its unknown send is not asked about. The other seat is intact.
    forged = {
        "the two seats' digests swapped": (
            lambda lines: [start(1, own[1])(lines), start(2, own[0])(lines)],
            [None, None],
        ),
        "another seat's digest": (start(1, own[1]), [None, own[1]]),
        "a digest the run never saved": (start(1, "f" * 64), [None, own[1]]),
        "the shared prompt's digest": (start(1, shared), [None, own[1]]),
    }
    for name, (change, starts) in forged.items():
        asked.clear()
        damaged(change, lambda path: recovery.reconcile(path, connect))
        seats = damaged(change)["seats"]
        assert [seat["assignment"] for seat in seats[:2]] == starts, name
        assert (seats[0]["state"], seats[0]["outcome"]) == ("may_have_started", None), name
        assert len(asked) == sum(digest is not None for digest in starts), name
        assert [seat["assignment_id"] for seat in seats] == only(1, 2, 3, 4), name
    assert receipts.inspect(record) == saved
    # The writer saves no binding that is not of the fixed shape, and the launch is refused there.
    with pytest.raises(receipts.Unavailable):
        receipts.create(tmp_path / "spare", agents=1, work=[work[0] | {"assignment_id": "forged words"}], **PLAN)
    assert b"forged" not in saved_bytes(tmp_path / "spare")
