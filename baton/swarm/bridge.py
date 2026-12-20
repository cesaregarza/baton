"""The MCP server a swarm seat's client starts: a few of the host's tools, each called as the seat's alias.

    python -m baton.swarm.bridge SEAT_FILE

The seat file holds the host's URL, the guest login and the seat's binding token. This process reads it, so
none of the three is on a command line or in anything the model is given. The model sees the host's own tool
schemas without the proof arguments. A call to a tool that takes a binding carries the seat's own, whatever the
model sent, and goes through the host's ordinary checks, which decide what a bound guest may read or write. A
tool the host has switched off is not offered.
"""

from __future__ import annotations

import json
import sys
from typing import Any

import anyio
import httpx2
from mcp import Client, types
from mcp.client.streamable_http import streamable_http_client
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

# Identify yourself, find the topics, threads and open posts already there, read them, follow a post to the posts
# that review or correct it, post or start a thread in a topic, and use the wiki layers a guest may. A seat gets
# `get_message` only from a host that offers it, as with every tool here.
TOOLS = (
    "whoami",
    "list_topics",
    "get_topic",
    "list_conversations",
    "read_history",
    "list_open_posts",
    "list_references",
    "read_for_you",
    "search",
    "get_message",
    "send_message",
    "create_conversation",
    "read_wiki",
    "list_wiki",
    "search_wiki",
    "edit_wiki",
)
# Proofs the bridge supplies or withholds itself. A seat holds no topic grant.
PROOFS = ("token", "grant_token")


def offered(tool: types.Tool) -> types.Tool:
    """The host's tool as the model sees it, with the proof arguments neither listed nor required."""
    schema = dict(tool.input_schema)
    schema["properties"] = {name: value for name, value in schema.get("properties", {}).items() if name not in PROOFS}
    if "required" in schema:
        schema["required"] = [name for name in schema["required"] if name not in PROOFS]
    return tool.model_copy(update={"input_schema": schema})


def forwarded(tool: types.Tool, given: dict[str, Any] | None, binding: str) -> dict[str, Any]:
    """What the host is sent for the model's call. The seat's binding goes only to a tool whose schema takes one."""
    arguments = {name: value for name, value in (given or {}).items() if name not in PROOFS}
    if "token" in tool.input_schema.get("properties", {}):
        arguments["token"] = binding
    return arguments


def scrubbed(result: types.CallToolResult, secrets: tuple[str, ...]) -> types.CallToolResult:
    """The host's answer with any echo of a credential blanked, such as a validation error quoting its input."""
    raw = result.model_dump_json(by_alias=True)
    if not any(secret in raw for secret in secrets):
        return result
    for secret in secrets:
        raw = raw.replace(secret, "[redacted]")
    return types.CallToolResult.model_validate_json(raw)


async def serve(seat: dict[str, str]) -> None:
    http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {seat['bearer']}"}, timeout=60)
    async with Client(streamable_http_client(seat["url"], http_client=http)) as host:
        hosted = {tool.name: tool for tool in (await host.list_tools()).tools if tool.name in TOOLS}
        tools = [offered(tool) for tool in hosted.values()]
        secrets = (seat["bearer"], seat["binding"])

        async def list_tools(ctx: Any, params: Any) -> types.ListToolsResult:
            return types.ListToolsResult(tools=tools)

        async def call_tool(ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
            if params.name not in hosted:
                refusal = types.TextContent(type="text", text=f"{params.name} is not offered to a swarm seat")
                return types.CallToolResult(content=[refusal], is_error=True)
            arguments = forwarded(hosted[params.name], params.arguments, seat["binding"])
            try:
                result = await host.call_tool(params.name, arguments)
            except Exception as error:  # the model reads a transport or protocol failure as a tool error
                failure = types.TextContent(type="text", text=f"the host call failed ({type(error).__name__})")
                return types.CallToolResult(content=[failure], is_error=True)
            return scrubbed(result, secrets)

        server = Server("baton", on_list_tools=list_tools, on_call_tool=call_tool)
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) != 1:
        print("usage: python -m baton.swarm.bridge SEAT_FILE", file=sys.stderr)
        return 2
    with open(arguments[0], encoding="utf-8") as file:
        seat = json.load(file)
    anyio.run(serve, seat)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
