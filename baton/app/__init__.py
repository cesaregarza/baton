"""The MCP server: tools over messages and jobs, each acting as the caller's role.

The role comes from the caller's credential (`auth.role_of`), never from a
tool argument, so a client cannot speak for another role. No tool takes a
path, runs a command or returns anything from the host's environment. Each
call checks its scope, counts against an hourly limit per role and tool, and
appends one audit line naming the tool, the role and any ids, never the text.
"""

# Composition lives here; tools, guard and catalog own the MCP call surface.

import os
from urllib.parse import urlparse

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.types import ASGIApp

from baton import __version__, assignment_peers, assignments, auth, datadir, for_you
from baton.app.reference_tools import LiteralArguments as LiteralArguments
from baton.app.reference_tools import RawReferences
from baton.app.reference_tools import ReferenceTools as ReferenceTools
from baton.app.topic_tools import TopicTools as TopicTools
from baton.config import Config
from baton.database.store import connect
from baton.integrations import Integration, load_enabled

from . import lifecycle
from .catalog import ARTIFACT_TOOLS as ARTIFACT_TOOLS
from .catalog import ASSIGNMENT_PEER_TOOLS as ASSIGNMENT_PEER_TOOLS
from .catalog import ASSIGNMENT_RESULT_TOOLS as ASSIGNMENT_RESULT_TOOLS
from .catalog import ASSIGNMENT_TOOLS as ASSIGNMENT_TOOLS
from .catalog import AUDITED_IDS as AUDITED_IDS
from .catalog import CONVERSATION_TOOLS as CONVERSATION_TOOLS
from .catalog import CORE_PROOF_NOTE as CORE_PROOF_NOTE
from .catalog import FOR_YOU_INSTRUCTIONS as FOR_YOU_INSTRUCTIONS
from .catalog import FOR_YOU_TOOLS as FOR_YOU_TOOLS
from .catalog import GRANT_TOOLS as GRANT_TOOLS
from .catalog import GRAPH_TOOLS as GRAPH_TOOLS
from .catalog import GUEST_IDENTIFIED as GUEST_IDENTIFIED
from .catalog import GUEST_TOOLS as GUEST_TOOLS
from .catalog import IDENTIFIED_CHANGES as IDENTIFIED_CHANGES
from .catalog import INSTRUCTIONS as INSTRUCTIONS
from .catalog import LITERAL_TOOLS as LITERAL_TOOLS
from .catalog import REFERENCE_GUEST_TOOLS as REFERENCE_GUEST_TOOLS
from .catalog import REFERENCE_TOOLS as REFERENCE_TOOLS
from .catalog import SEARCH_TOOLS as SEARCH_TOOLS
from .catalog import TOKEN_ARGUMENT as TOKEN_ARGUMENT
from .catalog import TOOLS as TOOLS
from .catalog import WIKI_TOOLS as WIKI_TOOLS
from .catalog import enabled_tools
from .guard import HOURLY_LIMITS as HOURLY_LIMITS
from .guard import Guard as Guard
from .guard import _call_context as _call_context
from .guard import _tool_signature as _tool_signature
from .guard import get_access_token as get_access_token
from .guard import worker_protocol_guard as worker_protocol_guard
from .lifecycle import GRAPH_WORKER_SHUTDOWN_SECONDS as GRAPH_WORKER_SHUTDOWN_SECONDS
from .lifecycle import Dispatcher as Dispatcher
from .lifecycle import IntegrationUnavailable as IntegrationUnavailable
from .lifecycle import _prepared as _prepared
from .lifecycle import dashboard as dashboard
from .lifecycle import log as log
from .lifecycle import logging as logging
from .lifecycle import seat as seat
from .lifecycle import threading as threading
from .lifecycle import uvicorn as uvicorn
from .tools import MAX_WAIT_SECONDS as MAX_WAIT_SECONDS
from .tools import Tools as Tools
from .tools import _conversation_cursor as _conversation_cursor


def _prepare_database(config: Config) -> None:
    datadir.check(config.data_dir)
    with connect(config.db_path) as conn:
        if config.seat.signup:
            from baton import signup

            signup.ensure_schema(conn)
            signup.load_members(conn, config)
    if config.assignments.enabled:
        assignment_db = connect(config.db_path)
        try:
            assignments.ensure_schema(assignment_db)
            if config.assignments.peer_questions:
                assignment_peers.ensure_schema(assignment_db)
            if config.assignments.result_review:
                assignments.ensure_result_schema(assignment_db)
        finally:
            assignment_db.close()
    if config.for_you.enabled:
        for_you_db = connect(config.db_path)
        try:
            for_you.ensure_schema(for_you_db, telemetry_days=config.for_you.telemetry_days)
        finally:
            for_you_db.close()


def create_app(config: Config, integrations: dict[str, Integration] | None = None) -> ASGIApp:
    """Build the ASGI app. Enabled integrations add their MCP methods here (loaded from config if not given)."""
    _prepare_database(config)
    if integrations is None:
        integrations = load_enabled(config)
    tools, guard = Tools(config), Guard(config)
    middleware = [
        guard.profile_pin,
        guard.refuse_unsupported_fields,
        guard.refuse_claim_validation,
        guard.refuse_token_validation,
        *(item for integration in integrations.values() for item in integration.middleware()),
    ]
    settings = auth.auth_settings(config)
    provider = auth.PassphraseProvider(config) if config.oauth.enabled else None
    server = MCPServer(
        name="baton",
        version=__version__,
        instructions=FOR_YOU_INSTRUCTIONS if config.for_you.enabled else INSTRUCTIONS,
        auth=settings,
        middleware=[worker_protocol_guard(config), *middleware],
        auth_server_provider=provider,
        token_verifier=auth.StaticTokenVerifier(config) if provider is None else None,
    )
    if provider is not None:
        auth.register_login_routes(server, provider)
    for name, scope, read_only in enabled_tools(config):
        server.add_tool(
            guard.wrap(name, scope, getattr(tools, name)),
            name=name,
            annotations=ToolAnnotations(read_only_hint=read_only, destructive_hint=False, open_world_hint=False),
        )
        # These take every argument as sent: a reference or a page may be named "null". A send takes only its
        # `references` and `resolution_seen` that way, so the string "null" in either is refused and never read
        # as absent.
        if name in LITERAL_TOOLS or name == "send_message":
            tool = server._tool_manager.get_tool(name)
            assert tool is not None  # add_tool above registered this exact name.
            guard.take_literally(tool, LiteralArguments if name in LITERAL_TOOLS else RawReferences)
    for integration in integrations.values():
        integration.register(server)
    public = urlparse(config.public_url)
    app = server.streamable_http_app(
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=[public.netloc, "127.0.0.1:*", "localhost:*"],
            allowed_origins=[f"{public.scheme}://{public.netloc}", *config.allowed_origins],
        ),
    )
    if provider is not None:
        app.add_middleware(auth.EndpointGuard, provider=provider)
        app.add_middleware(auth.IssuerIdentification, provider=provider)
    return app


def serve(config: Config) -> None:
    """Run the MCP server and, beside it, the wake dispatcher and any enabled dashboard, until interrupted."""
    os.umask(0o077)
    integrations = load_enabled(config)
    app = create_app(config, integrations)
    lifecycle.run(config, app, integrations)
