"""One definition of each MCP tool's registration and caller policy.

Domain checks still run inside their operations. This catalog describes only the
transport boundary; compatibility views below are derived, never edited separately.

`effect`, `board` and `seat` are declarations. They enforce nothing at run time. `tests/test_board_reads.py`
holds them to the registrations, the swarm bridge and the shared reader cases, so a new tool fails CI until it
states them.
"""

from dataclasses import dataclass, field
from typing import Literal

from baton.auth import SCOPE_READ, SCOPE_WORKER, SCOPE_WRITE

# What one call does. A `read` returns stored content and moves at most its caller's own place. A `write` stores
# something others can see, or a record the host owner reads. A `launch` starts a process, and a `network` call
# reaches out of the host.
type Effect = Literal["read", "write", "launch", "network"]


@dataclass(frozen=True)
class Exempt:
    """Why one guarantee does not apply to a tool."""

    reason: str


@dataclass(frozen=True)
class BoardRead:
    """What a tool that serves conversation posts, or anything derived from them, guarantees.

    `visibility` is what the caller must be able to read. `posts` applies the board rule to each post, step and
    link. `copies` is the caller's own mailbox, with board evidence only while it can read the board. `threads` is
    the conversations it can read. `sources` needs every post a derived text was made from. `own` is the caller's
    own archive. `size` is `guest_page` when a guest's page ends at `guest_history_page_bytes`. `paging` names what
    continues a page. `views` says whether the tool serves the board as it is now, at a fixed head, or both.

    Each rule left out is reported by the check, so an exemption has to be written down with its reason.
    """

    visibility: Literal["posts", "copies", "threads", "sources", "own"] | None = None
    size: Literal["guest_page"] | Exempt | None = None
    paging: Literal["seq", "head", "cursor"] | Exempt | None = None
    views: tuple[Literal["current", "fixed"], ...] = ()


NO_POST = Exempt("returns no conversation post or link")
CORE_ONLY = Exempt("core roles only")
ONE_POST = Exempt("one exact post")
GRAPH_CAP = Exempt("the graph reader's own 32 KiB cap")

HISTORY = BoardRead("posts", "guest_page", "seq", ("current", "fixed"))
CONTEXT = BoardRead("posts", CORE_ONLY, "head", ("current", "fixed"))
OPEN_POSTS = BoardRead("posts", "guest_page", "cursor", ("current",))
REFERENCES = BoardRead("posts", "guest_page", "seq", ("current",))
EXACT_POST = BoardRead("posts", ONE_POST, ONE_POST, ("current",))
SEARCH = BoardRead(
    "posts", Exempt("at most 50 short snippets"), Exempt("best matches up to limit, with no next page"), ("current",)
)
MAILBOX = BoardRead("copies", CORE_ONLY, "seq", ("current",))
WAIT = BoardRead("copies", CORE_ONLY, Exempt("hands each event over once"), ("current",))
THREADS = BoardRead("threads", Exempt("thread summaries without post text"), "cursor", ("current",))
ARTIFACTS = BoardRead("sources", CORE_ONLY, Exempt("one current version of each kind"), ("current",))
GRAPH_PAGE = BoardRead("sources", GRAPH_CAP, "cursor", ("current", "fixed"))
GRAPH_LINES = BoardRead("sources", GRAPH_CAP, Exempt("names what did not fit"), ("current", "fixed"))
SUMMARIES = BoardRead("own", CORE_ONLY, "seq", ("current",))
FEED = BoardRead("posts", Exempt("at most 50 shortened lines"), Exempt("a receipt moves the place"), ("current",))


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
    # Required, so no tool is registered without saying what it does.
    effect: Effect = field(kw_only=True)
    # Every read declares its board guarantees, or why it has none to give. So does a write that serves a post.
    board: BoardRead | Exempt | None = None
    # Whether the swarm bridge offers the tool. A seat's policy can hold a `pinned` one to exact targets. It can
    # only leave an `offered` one out by name.
    seat: Literal["no", "offered", "pinned"] = "no"
    # Scopes the credential must hold besides `scope`. The hourly limit stays that of `scope`.
    also: tuple[str, ...] = ()


POLICIES = (
    ToolPolicy("whoami", guest="yes", effect="read", board=NO_POST, seat="offered"),
    ToolPolicy("create_workspace", SCOPE_WRITE, False, "workspace", literal=True, effect="write"),
    ToolPolicy("alias_exists", guest="yes", effect="read", board=NO_POST),
    ToolPolicy("claim_alias", SCOPE_WRITE, False, guest="yes", effect="write"),
    ToolPolicy("bind_events", SCOPE_WRITE, False, effect="write"),
    ToolPolicy("unbind_events", SCOPE_WRITE, False, effect="write"),
    ToolPolicy(
        "send_message",
        SCOPE_WRITE,
        False,
        guest="yes",
        identity="guest",
        post_quota=True,
        effect="write",
        seat="pinned",
    ),
    ToolPolicy("read_messages", read_only=False, effect="read", board=MAILBOX),
    ToolPolicy("wait", read_only=False, effect="read", board=WAIT),
    ToolPolicy("create_job", SCOPE_WRITE, False, job_authority=True, effect="write"),
    ToolPolicy("move_job", SCOPE_WRITE, False, job_authority=True, effect="write"),
    ToolPolicy("get_job", effect="read", board=NO_POST),
    ToolPolicy("list_jobs", error_result=True, effect="read", board=NO_POST),
    ToolPolicy("read_job_events", effect="read", board=NO_POST),
    ToolPolicy(
        "create_conversation",
        SCOPE_WRITE,
        False,
        "conversation",
        guest="yes",
        identity="guest",
        effect="write",
        seat="offered",
    ),
    ToolPolicy(
        "list_conversations",
        group="conversation",
        guest="yes",
        error_result=True,
        effect="read",
        board=THREADS,
        seat="offered",
    ),
    ToolPolicy("read_history", group="conversation", guest="yes", effect="read", board=HISTORY, seat="offered"),
    # A read under the same board rule as read_history, so whoever may read a thread may list its open posts.
    ToolPolicy("list_open_posts", group="conversation", guest="yes", effect="read", board=OPEN_POSTS, seat="pinned"),
    # A read under the same board rule too. It lists only sources the caller may read, from a target it may read.
    ToolPolicy("list_references", group="conversation", guest="yes", effect="read", board=REFERENCES, seat="pinned"),
    # One exact open post, served under the same board rule, with a host record that it was served. That record
    # is why it needs the write scope and a live binding from a guest. It returns the post too, so it needs the
    # read scope as well. It spends no post quota. Its arguments are read as sent, so a `conversation_id` of
    # "null" is that string and matches no conversation.
    ToolPolicy(
        "inspect_open_post",
        SCOPE_WRITE,
        False,
        "conversation",
        guest="binding",
        identity="bound",
        literal=True,
        effect="write",
        board=EXACT_POST,
        seat="pinned",
        also=(SCOPE_READ,),
    ),
    # A persistent supervisor's exact check of one send a saved swarm run left unknown. A call whose effective
    # role is guest is refused, whatever alias it carries.
    ToolPolicy("reconcile_send", group="conversation", effect="read", board=EXACT_POST),
    ToolPolicy("read_context", group="conversation", effect="read", board=CONTEXT),
    ToolPolicy("add_participant", SCOPE_WRITE, False, "conversation", effect="write"),
    ToolPolicy("remove_participant", SCOPE_WRITE, False, "conversation", effect="write"),
    ToolPolicy("set_topic", SCOPE_WRITE, False, "conversation", guest="grant", identity="bound", effect="write"),
    ToolPolicy("create_topic", SCOPE_WRITE, False, "conversation", guest="grant", identity="bound", effect="write"),
    ToolPolicy("update_topic", SCOPE_WRITE, False, "conversation", identity="bound", effect="write"),
    ToolPolicy("rename_topic", SCOPE_WRITE, False, "conversation", identity="bound", effect="write"),
    ToolPolicy("list_topics", group="conversation", guest="yes", effect="read", board=NO_POST, seat="offered"),
    ToolPolicy("get_topic", group="conversation", guest="yes", effect="read", board=NO_POST, seat="offered"),
    ToolPolicy(
        "edit_reference",
        SCOPE_WRITE,
        False,
        "reference",
        guest="grant",
        identity="bound",
        post_quota=True,
        literal=True,
        effect="write",
    ),
    ToolPolicy("read_reference", group="reference", guest="binding", literal=True, effect="read", board=NO_POST),
    ToolPolicy("reference_history", group="reference", guest="binding", literal=True, effect="read", board=NO_POST),
    ToolPolicy("search", group="search", guest="yes", effect="read", board=SEARCH, seat="offered"),
    ToolPolicy("get_message", group="search", guest="yes", effect="read", board=EXACT_POST, seat="pinned"),
    ToolPolicy("read_artifacts", group="artifact", effect="read", board=ARTIFACTS),
    # Graph reads serve a derived view only when the caller can read every source input; that same predicate
    # already lets a guest with board visibility read board copies, so these are deliberately guest tools.
    ToolPolicy("read_graph", group="graph", guest="yes", effect="read", board=GRAPH_PAGE),
    ToolPolicy("read_graph_strand", group="graph", guest="yes", effect="read", board=GRAPH_PAGE),
    ToolPolicy("read_graph_statement", group="graph", guest="yes", effect="read", board=GRAPH_PAGE),
    ToolPolicy("search_graph", group="graph", guest="yes", effect="read", board=GRAPH_LINES),
    ToolPolicy("read_graph_entries", group="graph", guest="yes", effect="read", board=GRAPH_LINES),
    ToolPolicy("read_secretary_summaries", effect="read", board=SUMMARIES),
    # A guest needs a live binding. WikiTools checks the effective role before opening the selected layer.
    # A guest's edit or restore spends post quota before its body runs, as a grantee's reference edit does.
    ToolPolicy("read_wiki", group="wiki", guest="binding", literal=True, effect="read", board=NO_POST, seat="offered"),
    ToolPolicy("list_wiki", group="wiki", guest="binding", literal=True, effect="read", board=NO_POST, seat="offered"),
    ToolPolicy(
        "search_wiki", group="wiki", guest="binding", literal=True, effect="read", board=NO_POST, seat="offered"
    ),
    ToolPolicy("wiki_history", group="wiki", guest="binding", literal=True, effect="read", board=NO_POST),
    ToolPolicy(
        "edit_wiki",
        SCOPE_WRITE,
        False,
        "wiki",
        guest="binding",
        identity="bound",
        post_quota=True,
        literal=True,
        effect="write",
        seat="offered",
    ),
    ToolPolicy(
        "restore_wiki",
        SCOPE_WRITE,
        False,
        "wiki",
        guest="binding",
        identity="bound",
        post_quota=True,
        literal=True,
        effect="write",
    ),
    # The For You read keeps a place per alias, so it is for a caller with a live binding and moves that place: not
    # read-only, though it changes nothing anyone else can see.
    ToolPolicy(
        "read_for_you",
        read_only=False,
        group="for_you",
        guest="binding",
        identity="bound",
        effect="read",
        board=FEED,
        seat="offered",
    ),
    ToolPolicy("provision_assignment", SCOPE_WRITE, False, "assignment", guest="no", effect="write"),
    ToolPolicy("revoke_assignment", SCOPE_WRITE, False, "assignment", guest="no", effect="write"),
    ToolPolicy("read_my_assignment", SCOPE_WORKER, True, "assignment", guest="no", effect="read", board=NO_POST),
    ToolPolicy("checkpoint_assignment", SCOPE_WORKER, False, "assignment", guest="no", effect="write"),
    # Peer questions route only to the member a reciprocal grant pairs with this one; no argument names a recipient.
    ToolPolicy("ask_assignment_peer", SCOPE_WORKER, False, "assignment_peer", guest="no", effect="write"),
    ToolPolicy("answer_assignment_peer", SCOPE_WORKER, False, "assignment_peer", guest="no", effect="write"),
    ToolPolicy("submit_assignment_result", SCOPE_WORKER, False, "assignment_result", guest="no", effect="write"),
    ToolPolicy(
        "read_assignment_result", SCOPE_READ, True, "assignment_result", guest="no", effect="read", board=NO_POST
    ),
    ToolPolicy(
        "list_my_pending_reviews", SCOPE_READ, True, "assignment_result", guest="no", effect="read", board=NO_POST
    ),
    ToolPolicy("review_assignment_result", SCOPE_WRITE, False, "assignment_result", guest="no", effect="write"),
)
BY_NAME = {policy.name: policy for policy in POLICIES}


def registrations(*groups: str) -> tuple[tuple[str, str, bool], ...]:
    return tuple((policy.name, policy.scope, policy.read_only) for policy in POLICIES if policy.group in groups)


TOOLS = registrations("core")
WORKSPACE_TOOLS = registrations("workspace")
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
