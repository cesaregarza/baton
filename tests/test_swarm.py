"""`baton swarm launch` against real local hosts, with a fake `codex` that speaks MCP to the seat's own bridge.

Everything is synthetic: throwaway tokens, temporary workspaces, and model clients that are small scripts.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
import uvicorn
from conftest import Host, free_port
from server_support import running_server
from topic_backing import back_topics

from baton import auth, config, remote
from baton.app import create_app
from baton.cli.main import main
from baton.database import connection
from baton.errors import BatonError, Forbidden
from baton.swarm import launcher
from baton.swarm.providers import PROVIDERS, Codex, Turn

OFFERED = {
    "whoami",
    "list_conversations",
    "read_history",
    "search",
    "send_message",
    "read_wiki",
    "list_wiki",
    "search_wiki",
    "edit_wiki",
}
# A stand-in for the Codex CLI. It reads its MCP server from the same `-c` overrides the real client takes,
# does what the last line of its prompt says, and prints Codex's JSON events.
FAKE_CODEX = r"""
import json, os, sys, time, tomllib
from pathlib import Path

here = Path(__file__).parent
prompt = sys.stdin.read()
goal = prompt.rstrip().rsplit("\n", 1)[-1]
argv = sys.argv[1:]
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
if goal == "fail":
    emit(type="turn.failed", error={"message": "synthetic refusal"})
    sys.exit(1)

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
        listed = value(await baton.call_tool("list_conversations", {}))
        thread = (listed["conversations"] if isinstance(listed, dict) else listed)[0]["conversation_id"]
        posts = value(await baton.call_tool("read_history", {"conversation_id": thread}))["messages"]
        text = me["alias"] + " read " + str(len(posts)) + " earlier posts"
        sent = value(await baton.call_tool("send_message", {"conversation_id": thread, "text": text}))
        page = {"path": me["alias"], "body": "shared by " + me["alias"], "expected_revision": 0, "layer": "general"}
        return {
            "alias": me["alias"],
            "workspace": me["workspace"],
            "tools": sorted(tools),
            "proof_arguments": sorted(name for name, schema in tools.items() if "token" in schema["properties"]),
            "earlier": [post["text"] for post in posts],
            "sent": sent.get("created"),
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
    "cwd_files": os.listdir("."),
}
with open(here / "seats.jsonl", "a") as log:
    log.write(json.dumps(record) + "\n")
emit(type="item.completed", item={"type": "agent_message", "text": "done"})
emit(type="turn.completed", usage={})
"""


@pytest.fixture
def workspace(tmp_path):
    """Start a real host serving one named workspace under a shared root; it stops when the test ends."""
    from contextlib import ExitStack

    servers = ExitStack()

    def start(name: str, **aliases: int) -> Host:
        port = free_port()
        made = {role: auth.new_token() for role in ("planner", "worker", "guest")}
        cfg = config.parse(
            {
                "host": {"public_url": f"http://127.0.0.1:{port}", "listen_port": port},
                "workspace": {"root": "lab", "name": name},
                "roles": {
                    "planner": {"can_create_conversations": True},
                    "worker": {},
                    "guest": {"can_view_all_conversations": True},
                },
                "auth": {"tokens": [{"role": role, "sha256": entry[1]} for role, entry in made.items()]},
                "conversations": {"enabled": True},
                "search": {"enabled": True},
                "wiki": {"enabled": True},
                "aliases": aliases,
            },
            base=tmp_path,
        )
        server = uvicorn.Server(uvicorn.Config(create_app(cfg), host="127.0.0.1", port=port, log_level="warning"))
        servers.enter_context(running_server(server))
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


def alias_count(host: Host) -> int:
    with connection(host.config.db_path) as db:
        return db.execute("SELECT COUNT(*) FROM aliases").fetchone()[0]


def test_two_seats_build_on_earlier_work_as_themselves_and_the_other_workspace_is_untouched(
    workspace, fake_codex, monkeypatch, capsys
):
    north, south = workspace("north"), workspace("south")
    back_topics(north.config.db_path, "restaurants")
    thread = as_role(
        north, "planner", "create_conversation", title="Open?", participants=["planner", "worker"], topic="restaurants"
    )["conversation_id"]
    as_role(north, "planner", "send_message", conversation_id=thread, text="Two places left to check")
    as_role(north, "planner", "edit_wiki", path="notes", body="North's own notes", expected_revision=0)
    as_role(north, "planner", "edit_wiki", path="notes", body="Operator canary", expected_revision=0, layer="operator")
    monkeypatch.setenv(remote.TOKEN_ENV, north.tokens["guest"])
    monkeypatch.setenv("BATON_ROLE", "")  # nothing of Baton's may reach a model client
    command = ["--host", north.base, "swarm", "launch", "--workspace", "north", "--provider", "codex"]

    assert main([*command, "--model", "gpt-6-luna", "--agents", "2", "--goal", "post"]) == 0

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
    for seat in seats:
        assert seat["workspace"] == "north" and seat["sent"]
        assert seat["earlier"][0] == "Two places left to check"
        assert set(seat["tools"]) == OFFERED and seat["proof_arguments"] == []
        assert seat["local_page"] == "North's own notes" and seat["shared_edit"] == 1
        assert seat["operator_page"]["error"] == "forbidden" and "canary" not in json.dumps(seat)
        assert "not offered" in seat["not_offered"]["is_error"]
        # No credential is in what the client or the model was given, the output, or left behind afterwards.
        assert not seat["leaked"] and seat["seat_file_mode"] == "0o600" and seat["cwd_files"] == []
        assert not Path(seat["seat_file"]).parent.exists()
        assert not any(name.startswith("BATON") for name in seat["environment"])
        assert seat["argv"][:2] == ["exec", "--ephemeral"] and seat["argv"][-1] == "-"
    assert north.tokens["guest"] not in printed and "binding" not in printed

    # The general page is shared, and nothing else of the run exists in the other workspace.
    shared = as_role(south, "planner", "read_wiki", path=seats[0]["alias"], layer="general")
    assert shared["author"]["workspace"] == "north"
    with pytest.raises(BatonError) as local:
        as_role(south, "planner", "read_wiki", path="notes")
    assert local.value.code == "unknown_wiki_page"
    assert not remote_conversations(south) and alias_count(south) == 0 and alias_count(north) == 2


def remote_conversations(host: Host) -> list:
    listed = as_role(host, "planner", "list_conversations")
    return listed["conversations"] if isinstance(listed, dict) else listed


def test_a_bad_request_is_refused_before_any_seat_is_bound_or_any_client_runs(
    workspace, fake_codex, monkeypatch, capsys
):
    north = workspace("north")
    good = {"workspace": "north", "provider": "codex", "model": "gpt-6-luna", "agents": 2, "goal": "post"}
    refusals = {
        "unknown provider": ({"provider": "gemini"}, "guest", "invalid_request"),
        "no agents": ({"agents": 0}, "guest", "invalid_request"),
        "too many agents": ({"agents": launcher.MAX_AGENTS + 1}, "guest", "invalid_request"),
        "too wide": ({"concurrency": launcher.MAX_CONCURRENCY + 1}, "guest", "invalid_request"),
        "no deadline": ({"timeout": 0}, "guest", "invalid_request"),
        "empty goal": ({"goal": "  "}, "guest", "invalid_request"),
        "a flag for a model": ({"model": "--oss"}, "guest", "invalid_request"),
        "another workspace": ({"workspace": "south"}, "guest", "forbidden"),
        "an operator login": ({}, "planner", "forbidden"),
    }
    for name, (change, role, code) in refusals.items():
        with pytest.raises(BatonError) as refused:
            launcher.launch(north.base, north.tokens[role], **{**good, **change})
        assert refused.value.code == code, name
    with pytest.raises(BatonError) as refused:
        launcher.launch(north.base, "not-a-token", **good)
    assert refused.value.code == "unauthorized"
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


class Scripted:
    """A provider that is not Codex: each run takes the next line of a script, by claiming a numbered file."""

    SCRIPT = (
        "import os, sys, time\n"
        "steps = sys.argv[2:]\n"
        "for number, step in enumerate(steps):\n"
        "    try:\n"
        "        os.close(os.open(os.path.join(sys.argv[1], str(number)), os.O_CREAT | os.O_EXCL))\n"
        "    except FileExistsError:\n"
        "        continue\n"
        "    open(os.path.join(sys.argv[1], 'pid-' + str(number)), 'w').write(str(os.getpid()))\n"
        "    running = [name for name in os.listdir(sys.argv[1]) if name.startswith('pid-')]\n"
        "    open(os.path.join(sys.argv[1], 'seen-' + str(number)), 'w').write(str(len(running)))\n"
        "    if step == 'hang': time.sleep(600)\n"
        "    time.sleep(0.4)\n"
        "    os.remove(os.path.join(sys.argv[1], 'pid-' + str(number)))\n"
        "    print(step); sys.exit(3 if step == 'crash' else 0)\n"
    )

    def __init__(self, directory: Path, *steps: str) -> None:
        directory.mkdir()
        self.directory, self.steps = directory, steps

    def ready(self) -> None:
        pass

    def turn(self, model: str, prompt: str, mcp_server: list[str]) -> Turn:
        argv = [sys.executable, "-c", self.SCRIPT, str(self.directory), *self.steps]
        return Turn(argv, {}, prompt.encode())

    def failure(self, returncode: int | None, stdout: bytes) -> str | None:
        return None if returncode == 0 and stdout.strip() == b"ok" else f"scripted run ended {returncode}"


def test_every_requested_seat_gets_an_honest_receipt_and_no_turn_is_retried(workspace, tmp_path, monkeypatch):
    north = workspace("north", max_claims_per_credential_per_hour=3)
    double = Scripted(tmp_path / "runs", "ok", "crash", "hang")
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
        timeout=1.5,
    )

    assert [seat["outcome"] for seat in report["seats"]] == ["completed", "failed", "timed_out", "refused"]
    assert (report["requested"], report["completed"]) == (4, 1)
    assert report["seats"][1]["detail"] == "scripted run ended 3"
    assert report["seats"][3]["detail"].startswith("limit_exceeded") and report["seats"][3]["alias"] is None
    assert all(seat["alias"] and seat["code"] for seat in report["seats"][:3])
    assert sorted(name for name in os.listdir(double.directory) if name.isdigit()) == ["0", "1", "2"]
    hung = int((double.directory / "pid-2").read_text())
    with pytest.raises(ProcessLookupError):  # the hung client was killed and reaped, not left behind
        os.kill(hung, 0)


def test_no_more_seats_run_at_once_than_the_concurrency_limit(workspace, tmp_path, monkeypatch):
    north = workspace("north")
    double = Scripted(tmp_path / "runs", *["ok"] * 5)
    monkeypatch.setitem(PROVIDERS, "double", double)

    report = launcher.launch(
        north.base,
        north.tokens["guest"],
        workspace="north",
        provider="double",
        model="any",
        agents=5,
        goal="anything",
        concurrency=2,
    )

    assert report["completed"] == 5
    assert max(int((double.directory / f"seen-{number}").read_text()) for number in range(5)) == 2


def test_an_interrupt_stops_the_running_client_and_reports_the_seats_that_never_finished(workspace, fake_codex):
    north = workspace("north")
    env = {**os.environ, remote.TOKEN_ENV: north.tokens["guest"]}
    command = [sys.executable, "-m", "baton.cli", "--host", north.base, "swarm", "launch", "--workspace", "north"]
    command += ["--provider", "codex", "--model", "gpt-6-luna", "--agents", "2", "--concurrency", "1", "--goal", "hang"]
    process = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 30
        while not (fake_codex / "hung").exists():
            assert process.poll() is None and time.monotonic() < deadline, "the client never started"
            time.sleep(0.05)
        process.send_signal(signal.SIGINT)
        output, _ = process.communicate(timeout=30)
    finally:
        process.kill()

    report = json.loads(output)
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
    assert codex.failure(0, events({"type": "turn.started"})) == "codex reported no completed turn"
    assert codex.failure(2, events(done)) == "codex exited with status 2"
    failed = events({"type": "turn.failed", "error": {"message": "usage limit"}}, done)
    assert codex.failure(0, failed) == "turn.failed: usage limit"
    assert codex.failure(1, b"not json\n" + events({"type": "error", "message": "stream closed"})) == (
        "error: stream closed"
    )
