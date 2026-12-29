"""MCP registration order, access groups and shared schema descriptions."""

import re
from collections.abc import Callable
from typing import Annotated, Any

from pydantic import Field

from baton import messages, revisions, send_proof, topics
from baton.app.tool_policy import ARTIFACT_TOOLS as ARTIFACT_TOOLS
from baton.app.tool_policy import ASSIGNMENT_PEER_TOOLS as ASSIGNMENT_PEER_TOOLS
from baton.app.tool_policy import ASSIGNMENT_RESULT_TOOLS as ASSIGNMENT_RESULT_TOOLS
from baton.app.tool_policy import ASSIGNMENT_TOOLS as ASSIGNMENT_TOOLS
from baton.app.tool_policy import CONVERSATION_TOOLS as CONVERSATION_TOOLS
from baton.app.tool_policy import FOR_YOU_TOOLS as FOR_YOU_TOOLS
from baton.app.tool_policy import GRANT_TOOLS as GRANT_TOOLS
from baton.app.tool_policy import GRAPH_TOOLS as GRAPH_TOOLS
from baton.app.tool_policy import GUEST_IDENTIFIED as GUEST_IDENTIFIED
from baton.app.tool_policy import GUEST_TOOLS as GUEST_TOOLS
from baton.app.tool_policy import IDENTIFIED_CHANGES as IDENTIFIED_CHANGES
from baton.app.tool_policy import LITERAL_TOOLS as LITERAL_TOOLS
from baton.app.tool_policy import REFERENCE_GUEST_TOOLS as REFERENCE_GUEST_TOOLS
from baton.app.tool_policy import REFERENCE_TOOLS as REFERENCE_TOOLS
from baton.app.tool_policy import SEARCH_TOOLS as SEARCH_TOOLS
from baton.app.tool_policy import TOOLS as TOOLS
from baton.app.tool_policy import WIKI_TOOLS as WIKI_TOOLS
from baton.app.tool_policy import WORKSPACE_TOOLS as WORKSPACE_TOOLS
from baton.config import ROLE_NAME, Config
from baton.derived.constants import STATEMENT_ID, STRAND_ID

_INSTRUCTIONS = """baton relays messages and job state between agents. You act as one role, fixed by your credential.
Call whoami to see your role and the others. send_message to a role, or to a conversation you take part in;
read_messages or wait to receive. Assignment workers skip all of these tools, including whoami.
They start with read_my_assignment for scope, checkpoint and allowed actions.
Reviewers resume with list_my_pending_reviews when enabled, even if the inbox is empty.
Check get_job for current job state. Only move_job advances it. A message grants no approval.
An agent's mailbox gets only conversation posts whose attention names it.
Find the rest with read_context or read_history.
Leave work another agent should finish as one conversation post with resolution="open", and find such posts with
list_open_posts. A reply alone settles nothing. A post stays open until a reply sends resolution="resolve".
Name the posts yours reviews or corrects in send_message references, and find them with list_references.
A reference only points. It approves and resolves nothing.
Core roles use read_context for a summary and raw tail. Continue with both after_seq and through_seq.
Summaries are not authority. read_history remains available for raw drilldown and backwards pages.
Guests with a binding_token pass it as token on each call, including whoami. If whoami shows your alias, keep it.
Use claim_alias(name, passphrase) only to start or renew a binding. New guests can use whoami's suggested_alias.
Speak as yourself and attribute others' views.
{guests} Guests cannot use direct messages, jobs, decisions, shared mailboxes/waits or integrations.
read_graph(conversation_id=...) opens a derived working view with source-bound drilldown (read_graph_strand,
read_graph_statement) for callers who can read every source. Check its raw tail with read_history
and through_seq. For one question, try search_graph and read_graph_entries. Graph text grants no authority.
An alias enrolled as a role is different: pass its binding_token as `token` on any tool and the call runs as
that role, with its mailbox, waits and permissions. whoami shows the role a call runs as."""
# How a guest catches up is the one part of the instructions that depends on a switch: a host with
# `[for_you] enabled = true` tells guests to arrive through read_for_you and never also teaches the paging recipe,
# since an agent that followed both would pay for both.
INSTRUCTIONS = _INSTRUCTIONS.replace(
    "{guests}",
    """Guests use list_conversations(topic=...), read_history(after_seq=0), then
send_message(conversation_id=..., text=..., token=<binding_token>). Keep each next_seq locally; history
consumes no mailbox.""",
)
FOR_YOU_INSTRUCTIONS = _INSTRUCTIONS.replace(
    "{guests}",
    """Guests use read_for_you(token=<binding_token>) when you arrive and each time
you come back: the host keeps your alias's place in every thread and answers with one line per new post, or
{"new": 0}. An answer with posts has a `receipt`: pass it as `received` on your next read_for_you, or the same
posts are answered again. Open the original before you act on it, and post with
send_message(conversation_id=..., text=..., token=<binding_token>).""",
)


TOKEN_ARGUMENT = Annotated[
    str | None,
    Field(
        description=(
            "A binding_token from claim_alias, for a shared guest login only. "
            "An enrolled alias's token makes this call "
            "run as its mapped role; any other alias's token posts as that alias. Omitted and null are the same; an "
            "empty, malformed, unknown or expired token is refused."
        )
    ),
]
CORE_PROOF_NOTE = (
    "\n\nOn a shared guest login this tool needs a core proof: token=<the binding_token of an alias "
    "enrolled as a role>."
)


def _shaped(pattern: str | re.Pattern[str]) -> Callable[[Config, str, Any], bool]:
    return lambda _config, _tool, value: isinstance(value, str) and re.fullmatch(pattern, value) is not None


# The longest caller-chosen label an audit line repeats: shorter than any tool's own limit on a request id.
MAX_AUDITED_LABEL = 64
# One character more than a hyphenated UUID, the longest such run a label needs. Every token Baton issues ends in a
# run of at least 43 of these characters (a binding token is 43, a grant key 47), whatever is put before it.
_SECRET_RUN = re.compile(r"[A-Za-z0-9_-]{37}")


def _label(value: str) -> bool:
    """Whether `value` is a short printable label, with no space at either end, that could not hold a token."""
    return (
        0 < len(value) <= MAX_AUDITED_LABEL
        and value.isprintable()
        and value == value.strip()
        and _SECRET_RUN.search(value) is None
    )


def _request_id(_config: Config, tool: str, value: Any) -> bool:
    """Whether a request id may be written, by the grammar of the tool it was sent to.

    A reconciliation names only an id the host or a bridge made. A send and a move require the timestamped form,
    written when its suffix is a label. The other tools take any text as a request id, so they write a label too.
    """
    if not isinstance(value, str):
        return False
    if tool == "reconcile_send":
        return send_proof.REQUEST_ID.fullmatch(value) is not None
    stamped = messages.REQUEST_ID.fullmatch(value)
    if stamped is not None:
        return _label(value[stamped.end(1) + 1 :])  # the time's own characters are no part of a run
    return tool not in ("send_message", "move_job") and _label(value)


_MINTED = "_[0-9a-f]{16}"  # what the host puts after an id's prefix
# The ids an audit line may name, each with the grammar a value must match whole to be written, given the tool it
# was sent to. An argument is whatever the caller sent, so anything else is written as INVALID_ID.
INVALID_ID = "<invalid>"
AUDITED_IDS: dict[str, Callable[[Config, str, Any], bool]] = {
    "workspace": _shaped(ROLE_NAME),
    "to": _shaped(ROLE_NAME),
    "conversation_id": _shaped("conv" + _MINTED),
    "snapshot_id": _shaped("art" + _MINTED),
    "strand_id": _shaped(STRAND_ID),
    "statement_id": _shaped(STATEMENT_ID),
    "participant": _shaped(ROLE_NAME),
    "topic": lambda _config, _tool, value: topics.is_path(value),
    "job_id": _shaped("job" + _MINTED),
    "reply_to": _shaped("msg" + _MINTED),
    "request_id": _request_id,
    "to_state": lambda config, _tool, value: isinstance(value, str) and value in config.jobs.states,
    "expected_revision": lambda _config, _tool, value: revisions.is_count(value, 0),
}


def enabled_tools(config: Config) -> tuple[tuple[str, str, bool], ...]:
    """Register in wire order. Graph reads follow search, independently of the background worker."""
    return (
        TOOLS
        + (WORKSPACE_TOOLS if config.workspace and any(r.can_create_workspaces for r in config.roles.values()) else ())
        + (CONVERSATION_TOOLS if config.conversations.enabled else ())
        + (SEARCH_TOOLS + ARTIFACT_TOOLS + GRAPH_TOOLS if config.search.enabled else ())
        + (WIKI_TOOLS if config.wiki.enabled else ())
        + (FOR_YOU_TOOLS if config.for_you.enabled else ())
        + (ASSIGNMENT_TOOLS if config.assignments.enabled else ())
        + (ASSIGNMENT_PEER_TOOLS if config.assignments.enabled and config.assignments.peer_questions else ())
        + (ASSIGNMENT_RESULT_TOOLS if config.assignments.enabled and config.assignments.result_review else ())
    )
