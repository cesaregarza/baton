"""The MCP server a swarm seat's client starts: a few of the host's tools, each called as the seat's alias.

    python -m baton.swarm.bridge SEAT_FILE

The seat file holds the host's URL, the guest login and the seat's binding token. This process reads it, so
none of the three is on a command line or in anything the model is given. The model sees the host's own tool
schemas without the proof arguments. A call to a tool that takes a binding carries the seat's own, whatever the
model sent, and goes through the host's ordinary checks, which decide what a bound guest may read or write. A
tool the host has switched off is not offered.

When the launcher records the run, the seat file also names the seat's send log. Each `send_message` is then
saved there before it goes to the host, and the host's answer after it.

When a launch adapter gave the seat a policy, the seat file holds it too. The bridge then offers only the
tools the policy leaves, shows each narrowed tool with only what the policy lets through, and refuses a call
outside that shown schema before anything is saved or forwarded. `baton/swarm/policy.py` holds those rules.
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

from baton.swarm import policy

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


def restricted(hosted: dict[str, types.Tool], limits: policy.Policy | None) -> dict[str, types.Tool]:
    """The host's tools a seat is offered under its policy, as the model sees them. A policy only takes away."""
    shown = {name: offered(tool) for name, tool in hosted.items() if limits is None or limits.offers(name)}
    if limits is None:
        return shown
    narrowed = {name: limits.schema(name, tool.input_schema) for name, tool in shown.items()}
    return {name: tool.model_copy(update={"input_schema": narrowed[name]}) for name, tool in shown.items()}


def permitted(limits: policy.Policy | None, shown: types.Tool, given: dict[str, Any] | None) -> dict[str, Any] | None:
    """The model's arguments as the seat's policy lets them through, judged by the schema the model was shown.

    A call outside the policy raises `policy.Refused`.
    """
    return given if limits is None else limits.call(shown.name, given, shown.input_schema)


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


def _refusal(text: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], is_error=True)


def _answer(result: types.CallToolResult) -> Any:
    """The host's own JSON answer to a tool call, or None when it gave none that can be read."""
    if result.structured_content is not None:
        return result.structured_content.get("result", result.structured_content)
    first = result.content[0] if result.content else None
    try:
        return json.loads(first.text) if isinstance(first, types.TextContent) else None
    except ValueError:
        return None


async def recorded_send(
    host: Any, log: Any, arguments: dict[str, Any], secrets: tuple[str, ...]
) -> types.CallToolResult:
    """Forward one `send_message` on a recorded run: the intent is saved first and the host's answer after.

    A send whose intent cannot be saved is not sent. A send whose answer is lost or cannot be saved stays
    unknown in the record, and the model is told so in place of a success. The answer is scrubbed of the
    seat's credentials before it is read, so an echo of one is never classified, saved or passed on.
    """
    arguments, send = log.intent(arguments)
    if send is None:
        return _refusal("this run's record could not be saved, so the message was not sent")
    try:
        result = scrubbed(await host.call_tool("send_message", arguments), secrets)
    except Exception as error:  # no answer: the host may or may not have stored the post
        log.result(send, None, True, arguments)
        return _refusal(f"the host call failed ({type(error).__name__})")
    if not log.result(send, _answer(result), bool(result.is_error), arguments):
        return _refusal("the host answered, but this run's record could not be saved. Do not send this again")
    return result


async def serve(seat: dict[str, Any]) -> None:
    http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {seat['bearer']}"}, timeout=60)
    log = None
    if "record" in seat:  # the launcher's choice, in the seat file. Nothing the model sends reaches it
        from baton.swarm.receipts import SendLog

        log = SendLog(seat["record"])
    limits = policy.Policy.read(seat.get("policy"))  # the launcher's choice too. A malformed one starts no bridge
    async with Client(streamable_http_client(seat["url"], http_client=http)) as host:
        hosted = {tool.name: tool for tool in (await host.list_tools()).tools if tool.name in TOOLS}
        shown = restricted(hosted, limits)
        hosted = {name: hosted[name] for name in shown}
        tools = list(shown.values())
        secrets = (seat["bearer"], seat["binding"])

        async def list_tools(ctx: Any, params: Any) -> types.ListToolsResult:
            return types.ListToolsResult(tools=tools)

        async def call_tool(ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
            if params.name not in hosted:
                refusal = types.TextContent(type="text", text=f"{params.name} is not offered to a swarm seat")
                return types.CallToolResult(content=[refusal], is_error=True)
            try:
                given = permitted(limits, shown[params.name], params.arguments)
            except policy.Refused as outside:
                return _refusal(str(outside))
            arguments = forwarded(hosted[params.name], given, seat["binding"])
            if log is not None and params.name == "send_message":
                return await recorded_send(host, log, arguments, secrets)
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
