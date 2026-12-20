"""One definition of each MCP tool's registration and caller policy.

Domain checks still run inside their operations. This catalog describes only the
transport boundary; compatibility views below are derived, never edited separately.
"""

from dataclasses import dataclass
from typing import Literal

from baton.auth import SCOPE_READ, SCOPE_WORKER, SCOPE_WRITE


@dataclass(frozen=True)
class ToolPolicy:
    name: str
    scope: str = SCOPE_READ
    read_only: bool = True
    group: str = "core"
    guest: Literal["no", "yes", "binding", "grant"] = "no"
    identity: Literal["no", "guest", "bound"] = "no"
    post_quota: bool = False
    literal: bool = False
    job_authority: bool = False
    error_result: bool = False


POLICIES = (
    ToolPolicy("whoami", guest="yes"),
    ToolPolicy("alias_exists", guest="yes"),
    ToolPolicy("claim_alias", SCOPE_WRITE, False, guest="yes"),
    ToolPolicy("bind_events", SCOPE_WRITE, False),
    ToolPolicy("unbind_events", SCOPE_WRITE, False),
    ToolPolicy("send_message", SCOPE_WRITE, False, guest="yes", identity="guest", post_quota=True),
    ToolPolicy("read_messages", read_only=False),
    ToolPolicy("wait", read_only=False),
    ToolPolicy("create_job", SCOPE_WRITE, False, job_authority=True),
    ToolPolicy("move_job", SCOPE_WRITE, False, job_authority=True),
    ToolPolicy("get_job"),
    ToolPolicy("list_jobs", error_result=True),
    ToolPolicy("read_job_events"),
    ToolPolicy("create_conversation", SCOPE_WRITE, False, "conversation", guest="yes", identity="guest"),
    ToolPolicy("list_conversations", group="conversation", guest="yes", error_result=True),
    ToolPolicy("read_history", group="conversation", guest="yes"),
    # A read under the same board rule as read_history, so whoever may read a thread may list its open posts.
    ToolPolicy("list_open_posts", group="conversation", guest="yes"),
    # A read under the same board rule too. It lists only sources the caller may read, from a target it may read.
    ToolPolicy("list_references", group="conversation", guest="yes"),
    # A persistent supervisor's exact check of one send a saved swarm run left unknown. A call whose effective
    # role is guest is refused, whatever alias it carries.
    ToolPolicy("reconcile_send", group="conversation"),
    ToolPolicy("read_context", group="conversation"),
    ToolPolicy("add_participant", SCOPE_WRITE, False, "conversation"),
    ToolPolicy("remove_participant", SCOPE_WRITE, False, "conversation"),
    ToolPolicy("set_topic", SCOPE_WRITE, False, "conversation", guest="grant", identity="bound"),
    ToolPolicy("create_topic", SCOPE_WRITE, False, "conversation", guest="grant", identity="bound"),
    ToolPolicy("update_topic", SCOPE_WRITE, False, "conversation", identity="bound"),
    ToolPolicy("rename_topic", SCOPE_WRITE, False, "conversation", identity="bound"),
    ToolPolicy("list_topics", group="conversation", guest="yes"),
    ToolPolicy("get_topic", group="conversation", guest="yes"),
    ToolPolicy(
        "edit_reference",
        SCOPE_WRITE,
        False,
        "reference",
        guest="grant",
        identity="bound",
        post_quota=True,
        literal=True,
    ),
    ToolPolicy("read_reference", group="reference", guest="binding", literal=True),
    ToolPolicy("reference_history", group="reference", guest="binding", literal=True),
    ToolPolicy("search", group="search", guest="yes"),
    ToolPolicy("get_message", group="search", guest="yes"),
    ToolPolicy("read_artifacts", group="artifact"),
    # Graph reads serve a derived view only when the caller can read every source input; that same predicate
    # already lets a guest with board visibility read board copies, so these are deliberately guest tools.
    ToolPolicy("read_graph", group="graph", guest="yes"),
    ToolPolicy("read_graph_strand", group="graph", guest="yes"),
    ToolPolicy("read_graph_statement", group="graph", guest="yes"),
    ToolPolicy("search_graph", group="graph", guest="yes"),
    ToolPolicy("read_graph_entries", group="graph", guest="yes"),
    ToolPolicy("read_secretary_summaries"),
    # A guest needs a live binding. WikiTools checks the effective role before opening the selected layer.
    # A guest's edit or restore spends post quota before its body runs, as a grantee's reference edit does.
    ToolPolicy("read_wiki", group="wiki", guest="binding", literal=True),
    ToolPolicy("list_wiki", group="wiki", guest="binding", literal=True),
    ToolPolicy("search_wiki", group="wiki", guest="binding", literal=True),
    ToolPolicy("wiki_history", group="wiki", guest="binding", literal=True),
    ToolPolicy(
        "edit_wiki", SCOPE_WRITE, False, "wiki", guest="binding", identity="bound", post_quota=True, literal=True
    ),
    ToolPolicy(
        "restore_wiki", SCOPE_WRITE, False, "wiki", guest="binding", identity="bound", post_quota=True, literal=True
    ),
    # The For You read keeps a place per alias, so it is for a caller with a live binding and moves that place: not
    # read-only, though it changes nothing anyone else can see.
    ToolPolicy("read_for_you", read_only=False, group="for_you", guest="binding", identity="bound"),
    ToolPolicy("provision_assignment", SCOPE_WRITE, False, "assignment", guest="no"),
    ToolPolicy("revoke_assignment", SCOPE_WRITE, False, "assignment", guest="no"),
    ToolPolicy("read_my_assignment", SCOPE_WORKER, True, "assignment", guest="no"),
    ToolPolicy("checkpoint_assignment", SCOPE_WORKER, False, "assignment", guest="no"),
    # Peer questions route only to the member a reciprocal grant pairs with this one; no argument names a recipient.
    ToolPolicy("ask_assignment_peer", SCOPE_WORKER, False, "assignment_peer", guest="no"),
    ToolPolicy("answer_assignment_peer", SCOPE_WORKER, False, "assignment_peer", guest="no"),
    ToolPolicy("submit_assignment_result", SCOPE_WORKER, False, "assignment_result", guest="no"),
    ToolPolicy("read_assignment_result", SCOPE_READ, True, "assignment_result", guest="no"),
    ToolPolicy("list_my_pending_reviews", SCOPE_READ, True, "assignment_result", guest="no"),
    ToolPolicy("review_assignment_result", SCOPE_WRITE, False, "assignment_result", guest="no"),
)
BY_NAME = {policy.name: policy for policy in POLICIES}


def registrations(*groups: str) -> tuple[tuple[str, str, bool], ...]:
    return tuple((policy.name, policy.scope, policy.read_only) for policy in POLICIES if policy.group in groups)


TOOLS = registrations("core")
CONVERSATION_TOOLS = registrations("conversation", "reference")
REFERENCE_TOOLS = registrations("reference")
SEARCH_TOOLS = registrations("search")
ARTIFACT_TOOLS = registrations("artifact")
GRAPH_TOOLS = registrations("graph")
WIKI_TOOLS = registrations("wiki")
FOR_YOU_TOOLS = registrations("for_you")
ASSIGNMENT_TOOLS = registrations("assignment")
ASSIGNMENT_PEER_TOOLS = registrations("assignment_peer")
ASSIGNMENT_RESULT_TOOLS = registrations("assignment_result")
GUEST_TOOLS = frozenset(p.name for p in POLICIES if p.guest in {"yes", "binding"})
REFERENCE_GUEST_TOOLS = frozenset(p.name for p in POLICIES if p.group == "reference" and p.guest == "binding")
GUEST_IDENTIFIED = frozenset(p.name for p in POLICIES if p.identity == "guest")
IDENTIFIED_CHANGES = frozenset(p.name for p in POLICIES if p.identity == "bound")
GRANT_TOOLS = frozenset(p.name for p in POLICIES if p.guest == "grant")
LITERAL_TOOLS = frozenset(p.name for p in POLICIES if p.literal)
