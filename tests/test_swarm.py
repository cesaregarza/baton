"""`baton swarm launch` against real local hosts, with a fake `codex` that speaks MCP to the seat's own bridge.

Everything is synthetic: throwaway tokens, temporary workspaces, and model clients that are small scripts.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

import pytest
import uvicorn
from conftest import Host, free_port
from mcp import types
from server_support import running_server
from topic_backing import back_topics

from baton import auth, config, remote
from baton.app import create_app
from baton.cli.main import main
from baton.database import connection
from baton.errors import BatonError, Forbidden
from baton.graph import native
from baton.graph.native import CODEX_CATALOG_CLEARED
from baton.swarm import bridge, launcher, queue
from baton.swarm.providers import PROVIDERS, Codex, Turn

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
        sent = value(await baton.call_tool("send_message", {"conversation_id": thread, "text": text}))
        page = {"path": me["alias"], "body": "shared by " + me["alias"], "expected_revision": 0, "layer": "general"}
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
emit(type="item.completed", item={"type": "agent_message", "text": "done"})
emit(type="turn.completed", usage={})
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

    def start(name: str, swarm_goal: str | None = None, **aliases: int) -> Host:
        port = free_port()
        made = {role: auth.new_token() for role in ("planner", "worker", "guest")}
        cfg = config.parse(
            {
                "host": {"public_url": f"http://127.0.0.1:{port}", "listen_port": port},
                "workspace": {"root": "lab", "name": name} | ({"swarm_goal": swarm_goal} if swarm_goal else {}),
                "roles": {
                    "planner": {"can_create_conversations": True},
                    "worker": {},
                    "guest": {"can_view_all_conversations": True},
                },
                "auth": {"tokens": [{"role": role, "sha256": entry[1]} for role, entry in made.items()]},
                "conversations": {"enabled": True},
                "search": {"enabled": True},
                "wiki": {"enabled": True},
                "for_you": {"enabled": True},
                "aliases": aliases,
            },
            base=tmp_path,
        )
        server = uvicorn.Server(uvicorn.Config(create_app(cfg), host="127.0.0.1", port=port, log_level="warning"))
        servers.enter_context(running_server(server, startup_timeout=30, shutdown_timeout=30))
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

    # Without a host there is no local board to fall back to, and without the client there is nothing to run.
    monkeypatch.delenv(remote.HOST_ENV, raising=False)
    assert main(["swarm", "launch", *(part for key, item in good.items() for part in (f"--{key}", str(item)))]) == 2
    assert "acts through a host" in json.loads(capsys.readouterr().out)["detail"]
    monkeypatch.setenv("PATH", str(fake_codex / "nowhere"))
    with pytest.raises(config.ConfigError):
        launcher.launch(north.base, north.tokens["guest"], **good)
    assert alias_count(north) == 0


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
    def echo(host, bearer, tool, arguments):
        raise remote.RemoteRefusal(f"rejected {bearer}", f"no access for {bearer}")

    monkeypatch.setattr(remote, "call", echo)
    monkeypatch.setitem(PROVIDERS, "double", Scripted(tmp_path / "runs"))
    with pytest.raises(BatonError) as refused:
        launcher.launch(
            "http://127.0.0.1:9", "synthetic-login", workspace="north", provider="double", model="m", agents=1, goal="g"
        )
    assert refused.value.code == "host_error" and "synthetic-login" not in str(refused.value)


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
    def events(*kinds: dict) -> bytes:
        return "\n".join(json.dumps(kind) for kind in kinds).encode()

    done = {"type": "turn.completed"}
    codex = Codex()
    assert codex.failure(0, events({"type": "turn.started"}, done)) is None
    assert codex.failure(0, events({"type": "turn.started"})) == "no_completed_turn"
    assert codex.failure(2, events(done)) == "client_exit_status"
    # A category, never the client's own words.
    assert codex.failure(0, events({"type": "turn.failed", "error": {"message": "usage limit"}}, done)) == "turn_failed"
    assert codex.failure(1, b"not json\n" + events({"type": "error", "message": "stream closed"})) == "turn_failed"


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
