"""MCP registration order, access groups and shared schema descriptions."""

from typing import Annotated

from pydantic import Field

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
AUDITED_IDS = (
    "to",
    "conversation_id",
    "snapshot_id",
    "strand_id",
    "statement_id",
    "participant",
    "topic",
    "job_id",
    "reply_to",
    "request_id",
    "to_state",
    "expected_revision",
)
