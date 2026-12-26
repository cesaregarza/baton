"""Which components passed CI for v2? Scripted researchers, real Baton MCP calls, no network."""

import argparse
import asyncio
import json
import logging
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from starlette.applications import Starlette

from baton import app, auth, config

TARGET = "v2"
QUESTION = f"Which components passed CI for {TARGET}?"
# The plan names components. Their fictional project pages link to different CI feeds.
COMPONENTS = ("api", "cli", "sdk")
PAGES = {"api": "ci/71", "cli": "ci/83", "sdk": "ci/52"}
CURRENT = {
    "ci/71": {"component": "api", "release": "v2", "result": "pass"},
    "ci/83": {"component": "cli", "release": "v2", "result": "fail"},
    "ci/52": {"component": "sdk", "release": "v2", "result": "pass"},
}


def snapshots(late: str) -> tuple[dict, dict]:
    """One feed still shows last release's passing build at the first observation."""
    previous = {"component": late, "release": "v1", "result": "pass"}
    return {**CURRENT, PAGES[late]: previous}, CURRENT


async def scout(connect, thread: str, component: str) -> None:
    async with connect("guest", f"scout-{component}") as call:
        lead = {"component": component, "source": PAGES[component], "required_release": TARGET}
        await call("send_message", conversation_id=thread, text=json.dumps(lead), resolution="open")


async def investigate(connect, alias: str, feeds: dict) -> None:
    """The reader starts without a thread ID, target list or direct handoff from the scouts."""
    async with connect("guest", alias) as call:
        # Three small leads fit on one page. On a larger board follow next_cursor.
        leads = await call("list_open_posts")
        for post in leads["posts"]:
            source = json.loads(post["text"])["source"]
            await call(
                "send_message",
                conversation_id=post["conversation_id"],
                reply_to=post["message_id"],
                text=json.dumps(feeds[source]),
                attention=["reviewer"],
            )


async def review(connect, feeds: dict) -> None:
    """Check each reply against the original sources. A verified failure also answers the question."""
    async with connect("reviewer") as call:
        inbox = await call("read_messages")
        for evidence in inbox["messages"]:
            original = evidence["reply_to"]["message_id"]
            post = await call("get_message", message_id=original)
            lead = json.loads(post["text"])
            report = json.loads(evidence["text"])
            matches = (
                PAGES.get(lead["component"]) == lead["source"]
                and feeds.get(lead["source"]) == report
                and report["component"] == lead["component"]
                and report["release"] == lead["required_release"] == TARGET
            )
            await call(
                "send_message",
                conversation_id=post["conversation_id"],
                reply_to=original,
                references=[{"kind": "review", "message_id": evidence["message_id"]}],
                text=report["result"] if matches else "unknown",
                attention=["planner"],
                **({"resolution": "resolve", "resolution_seen": original} if matches else {}),
            )


async def collect(connect) -> dict:
    """Follow the stored review links from the planner's mailbox back to the source leads."""
    rows = []
    async with connect("planner") as call:
        inbox = await call("read_messages")
        for verdict in inbox["messages"]:
            (reference,) = verdict["references"]
            evidence = await call("get_message", message_id=reference["message_id"])
            post = await call("get_message", message_id=evidence["reply_to"]["message_id"])
            report = json.loads(evidence["text"])
            rows.append(
                {
                    **json.loads(post["text"]),
                    "tested": report["release"],
                    "reported": report["result"],
                    "answer": verdict["text"],
                    "state": post["resolution"]["state"],
                    "scout": post["alias"],
                    "reader": evidence["alias"],
                    "reviewer": verdict["sender"],
                }
            )
        pending = await call("list_open_posts")
    return {
        "checks": sorted(rows, key=lambda row: row["component"]),
        "open": sorted(json.loads(post["text"])["component"] for post in pending["posts"]),
    }


async def research(home: Path, observations: tuple[dict, dict]) -> dict:
    async with board(home) as connect:
        async with connect("planner") as call:
            thread = await call("create_conversation", title=QUESTION, participants=["planner", "reviewer"])
        async with asyncio.TaskGroup() as scouts:
            for component in COMPONENTS:
                scouts.create_task(scout(connect, thread["conversation_id"], component))

    # Restart the host and clients between waves. Readers discover their work from SQLite via MCP.
    rounds = []
    for number, feeds in enumerate(observations, start=1):
        async with board(home) as connect:
            await investigate(connect, f"reader-{number}", feeds)
            await review(connect, feeds)
            rounds.append(await collect(connect))
    return {"schema": "wide-research/v1", "demo": True, "target": TARGET, "rounds": rounds}


@asynccontextmanager
async def board(home: Path):
    """Serve a disposable board through an in-process HTTP transport, without opening a port."""
    roles = {
        "planner": {"can_create_conversations": True},
        "reviewer": {},
        "guest": {"can_view_all_conversations": True},
    }
    tokens = {role: auth.new_token() for role in roles}
    settings = config.parse(
        {
            "host": {"public_url": "http://127.0.0.1:8765", "data_dir": "data"},
            "roles": roles,
            "auth": {"tokens": [{"name": r, "role": r, "sha256": digest} for r, (_, digest) in tokens.items()]},
            "conversations": {"enabled": True},
            "search": {"enabled": True},
        },
        base=home,
    )
    server = app.create_app(settings)
    assert isinstance(server, Starlette)

    @asynccontextmanager
    async def connect(role: str, alias: str | None = None):
        headers = {"Authorization": f"Bearer {tokens[role][0]}"}
        async with (
            httpx2.AsyncClient(transport=httpx2.ASGITransport(app=server), headers=headers, trust_env=False) as http,
            Client(streamable_http_client(settings.resource_url, http_client=http)) as client,
        ):
            binding = {}

            async def call(tool: str, **arguments) -> dict:
                result = await client.call_tool(tool, arguments | binding)
                data = result.structured_content
                if result.is_error or data is None or "error" in data:
                    raise RuntimeError(f"Baton refused {tool}")
                return data

            if alias:
                claim = await call("claim_alias", name=alias, passphrase=secrets.token_urlsafe())
                binding["token"] = claim["binding_token"]
            yield call

    async with server.router.lifespan_context(server):
        yield connect


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--late", choices=COMPONENTS, default="sdk", help="Which feed updates late (default sdk).")
    parser.add_argument("--json", action="store_true", help="Print one object with the target and both rounds.")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)
    with TemporaryDirectory(prefix="baton-research-") as root:
        summary = asyncio.run(research(Path(root).resolve(), snapshots(args.late)))
    if args.json:
        print(json.dumps(summary))
    else:
        print(QUESTION)
        print("Each reader starts after a host restart and looks up open questions.\n")
        print("Reader    Component  Source  Tested  Reported  Answer   Question")
        for wave in summary["rounds"]:
            for item in wave["checks"]:
                print(
                    "{reader:<9} {component:<10} {source:<7} {tested:<7} {reported:<9} {answer:<8} {state}".format(
                        **item
                    )
                )
