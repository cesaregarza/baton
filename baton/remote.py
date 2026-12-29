"""The CLI's remote mode: act through a host's MCP server with a bearer token, from any machine.

This is how a human role takes part: its token is the only way to speak as it.
The token comes from `$BATON_TOKEN`, or from the output of `$BATON_TOKEN_COMMAND`
(argv, no shell), such as a lookup in the OS keychain, so it never has to sit
in a shell history or a file.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from baton.config import ConfigError
from baton.config.profiles import REVISION_HEADER
from baton.errors import BatonError

TOKEN_ENV = "BATON_TOKEN"
TOKEN_COMMAND_ENV = "BATON_TOKEN_COMMAND"
HOST_ENV = "BATON_HOST"


class RemoteRefusal(BatonError):
    """A refusal reported by the host, keeping the host's code."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code


def token() -> str:
    if os.environ.get(TOKEN_ENV):
        return os.environ[TOKEN_ENV]
    command = os.environ.get(TOKEN_COMMAND_ENV)
    if not command:
        raise ConfigError(
            f"remote mode needs a token: set ${TOKEN_ENV}, or ${TOKEN_COMMAND_ENV} to a command "
            "that prints it (for example an OS keychain lookup)"
        )
    try:
        found = subprocess.run(shlex.split(command), capture_output=True, text=True, timeout=30, check=True)
    except (OSError, subprocess.SubprocessError) as error:
        raise ConfigError(f"${TOKEN_COMMAND_ENV} failed: {error}") from None
    value = found.stdout.strip()
    if not value:
        raise ConfigError(f"${TOKEN_COMMAND_ENV} printed no token")
    return value


def mcp_url(host: str) -> str:
    host = host.rstrip("/")
    return host if host.endswith("/mcp") else host + "/mcp"


def call(
    host: str,
    bearer: str,
    tool: str,
    arguments: dict[str, Any],
    *,
    needs: tuple[str, ...] = (),
    profile_revision: str | None = None,
) -> Any:
    """Call one tool as the token's role; a refusal raises with the host's code.

    `needs` names arguments the host must advertise in the tool's input schema. A host from before one of
    them would drop it and act on the rest, so the call is refused here and nothing is sent.
    """
    import anyio  # lazily: the MCP client is slow to import for local commands

    async def run() -> Any:
        async with session(host, bearer, tool, needs=needs, profile_revision=profile_revision) as send:
            return await send(arguments)

    return _decode_result(anyio.run(run))  # read once the session has closed, outside the transport's task group


def call_once(
    host: str,
    bearer: str,
    tool: str,
    arguments: dict[str, Any],
    *,
    needs: tuple[str, ...] = (),
    profile_revision: str | None = None,
) -> Any:
    """Make one call that may write, and return the MCP result as it came. None means the reply was lost.

    A failure before the call is made raises `RemoteRefusal` as `call` does, `needs` included, and nothing was
    sent. After that the host may have acted, so a failure is never reported as a refusal and the call is
    never repeated here. A result that arrived is kept even when the connection then fails to close.
    `profile_revision` pins the swarm profile revision for this call, as `call` does; a host refuses a
    profiled credential's call whose pin is missing or stale, and that refusal is the result returned.
    """
    import anyio  # lazily: the MCP client is slow to import for local commands

    sending = False
    reply: Any = None

    async def run() -> None:
        nonlocal sending, reply
        async with session(host, bearer, tool, needs=needs, profile_revision=profile_revision) as send:
            sending = True
            reply = await send(arguments)

    try:
        anyio.run(run)
    except RemoteRefusal:
        if not sending:
            raise
    return reply


@asynccontextmanager
async def session(
    host: str, bearer: str, tool: str, *, needs: tuple[str, ...] = (), profile_revision: str | None = None
) -> AsyncGenerator[Callable[[dict[str, Any]], Awaitable[Any]]]:
    """One MCP session as the token's role, for one call of a tool or several. `call` is one of these.

    It yields `send(arguments)`, which calls the tool and returns the MCP result as it came, for the caller
    to read. With `needs` the host's tools are listed once, when the session opens, and a host that does not
    offer them is refused then, before anything is sent. Every `send` is its own authorized request. A
    connection that cannot be opened, or that fails under a call or at the close, raises `RemoteRefusal`.
    """
    import httpx2  # lazily: the MCP client is slow to import for local commands
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    statuses: list[int] = []

    async def record(response: Any) -> None:
        statuses.append(response.status_code)

    headers = {"Authorization": f"Bearer {bearer}"}
    if profile_revision is not None:
        headers[REVISION_HEADER] = profile_revision
    supported = True
    try:
        http = httpx2.AsyncClient(headers=headers, timeout=60, event_hooks={"response": [record]})
        async with Client(streamable_http_client(mcp_url(host), http_client=http)) as client:
            if needs:
                offered = {found.name: found for found in (await client.list_tools()).tools}
                known = offered[tool].input_schema.get("properties", {}) if tool in offered else {}
                supported = all(name in known for name in needs)
            if supported:
                yield lambda arguments: client.call_tool(tool, arguments)
    except Exception as error:  # the transport raises inside task groups; report it plainly
        detail = _innermost(error)
        code = "unauthorized" if 401 in statuses else "host_unreachable"
        raise RemoteRefusal(code, f"{mcp_url(host)}: {detail}") from None
    # Raised only once the session has closed, so the transport's task group cannot wrap it on the way out.
    if not supported:
        raise RemoteRefusal(
            "unsupported_by_host",
            f"{mcp_url(host)} does not offer {', '.join(needs)} on {tool}. Nothing was sent. Upgrade the host, "
            f"or repeat the command without {', '.join(needs)}",
        )


def _decode_result(result: Any) -> Any:
    """Decode an MCP response, preserving Baton refusal codes and plain-text tool errors."""
    text = result.content[0].text if result.content else ""
    if result.structured_content is not None:
        value = result.structured_content.get("result", result.structured_content)
    else:
        try:
            value = json.loads(text) if text else None
        except json.JSONDecodeError:
            if result.is_error:
                raise RemoteRefusal("tool_error", text) from None
            raise
    if result.is_error and not isinstance(value, dict):
        raise RemoteRefusal("tool_error", text)
    if isinstance(value, dict) and "error" in value:
        raise RemoteRefusal(str(value["error"]), str(value.get("detail", "")))
    return value


def _innermost(error: BaseException) -> str:
    while isinstance(error, BaseExceptionGroup) and error.exceptions:
        error = error.exceptions[0]
    return f"{type(error).__name__}: {error}"
