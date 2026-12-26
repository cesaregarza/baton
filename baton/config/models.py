"""Configuration values and their derived properties.

Each configuration class is defined once here and re-exported by baton.config.
Parsing and file loading depend on these values, never the other way around."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse


class ConfigError(ValueError):
    """The configuration file is missing, malformed or inconsistent."""


@dataclass(frozen=True)
class Wake:
    """How a role is told something is waiting for it: at most one of a webhook, a command or an integration.

    `only_when_addressed` narrows *when* a conversation message in the role's mailbox wakes it. `True`: only
    a message that names the role in `attention` or asks for a decision. `False`: every message it receives.
    Left out (`None`): `Config.conversation_wakes` chooses. It never decides what the mailbox receives: a
    persistent agent receives only conversation messages whose `attention` names it, whatever this says.
    Anything else addressed to the role alone -- a direct message, a job change, an escalation -- wakes it
    either way.
    """

    webhook: str | None = None
    secret_env: str | None = None
    command: tuple[str, ...] = ()
    integration: str | None = None
    timeout_seconds: float = 10.0
    only_when_addressed: bool | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.webhook or self.command or self.integration)


@dataclass(frozen=True)
class Role:
    name: str
    description: str = ""
    wake: Wake = field(default_factory=Wake)
    can_create_conversations: bool = False
    can_manage_participants: bool = False
    # Lets this role open, edit and rename a topic. Starting a thread inside one needs no such flag:
    # any identified caller may do that, which is what makes a topic a container rather than a label.
    can_create_topics: bool = False
    # Lets the dashboard's viewer see every conversation, not only the ones this role is in.
    can_view_all_conversations: bool = False
    # A person, not an agent: acts only with its own bearer token, never through OAuth or `--as`.
    human: bool = False
    # An identity that only displays, like the dashboard's viewer: it never holds a credential of any kind.
    display_only: bool = False
    # How pages name the role, such as a person's name; the role name when unset.
    display_name: str = ""
    # Whether this role may create or move jobs. Defaults on to preserve existing fixed-role behavior.
    job_authority: bool = True

    @property
    def label(self) -> str:
        return self.display_name or self.name


@dataclass(frozen=True)
class StaticToken:
    """A bearer token for one role, stored only as its SHA-256 hex digest."""

    name: str
    role: str
    sha256: str


@dataclass(frozen=True)
class OAuth:
    enabled: bool = False
    passphrase_hash: str = ""
    roles: tuple[str, ...] = ()
    redirect_uris: tuple[str, ...] = ()
    allow_loopback_redirects: bool = True


@dataclass(frozen=True)
class JobState:
    name: str
    waiting_on: str | None
    next: frozenset[str]

    @property
    def terminal(self) -> bool:
        return not self.next


@dataclass(frozen=True)
class Jobs:
    initial: str
    states: dict[str, JobState]


@dataclass(frozen=True)
class Conversations:
    """Group conversations, off unless enabled. The limits apply to each conversation."""

    enabled: bool = False
    max_participants: int = 8
    max_messages_per_hour: int = 30
    # Woken once an hour at most while a conversation is over its limit.
    escalation_role: str | None = None
    # Where a history page served to a guest ends, counted as every page is: the two copies MCP carries. A
    # guest's client may cut the middle out of a longer answer before its model reads it.
    guest_history_page_bytes: int = 28_000


@dataclass(frozen=True)
class Aliases:
    """Guest alias storage and hourly admission bounds; continuity never grants role authority."""

    binding_ttl_seconds: int = 86400
    # For an alias mapped to a role: re-arming costs the owner a go, so at most weekly by default.
    mapped_binding_ttl_seconds: int = 604800
    max_bindings_per_alias: int = 20
    max_posts_per_alias_per_hour: int = 30
    max_posts_per_credential_per_hour: int = 300
    max_claims_per_credential_per_hour: int = 20
    max_claims_per_alias_per_hour: int = 5
    max_claims_per_hour: int = 100
    # New threads a guest may start in a rolling hour, per alias and across every alias together.
    max_threads_per_alias_per_hour: int = 5
    max_threads_per_guest_per_hour: int = 50
    # Who hears that the guest-wide thread cap filled, at most once an hour. Unset means nobody is told.
    guest_cap_alert_role: str | None = None


@dataclass(frozen=True)
class Search:
    """Keyword search over messages for roles, off unless enabled. Each role finds only what it may read."""

    enabled: bool = False
    # Off at 0. Otherwise a producer may also write `summary_recent`, over at most this many latest messages.
    rolling_window_messages: int = 0
    # The largest vector a generation's embedding profile may declare.
    max_vector_dim: int = 1024
    # Off unless set: generations may embed, commits then carry vectors, and search takes a query vector.
    embeddings: bool = False


MAX_SWARM_GOAL = 20000


def usable_swarm_goal(goal: object) -> bool:
    """The one rule for a swarm goal, whether a launch names it or the workspace configures it."""
    return isinstance(goal, str) and bool(goal.strip()) and len(goal) <= MAX_SWARM_GOAL


@dataclass(frozen=True, kw_only=True)
class PostgresStore:
    """Where an operator has put one workspace's rows, in place of `baton.db`. `[workspace.postgres]` gives it.

    It is not a path, so no code can open a file by it, and it names the password's file and never the password.
    Its repr leaves out both files' paths, in case an operator wrote a credential in place of one.
    `database/route.py` opens it.
    """

    workspace: str
    data_dir: Path
    installation_id: str
    host: str
    port: int
    database: str
    user: str
    schema: str
    password_file: Path = field(repr=False)
    # Only for a server on another machine, which is always reached over verified TLS. None is the system's roots.
    ca_file: Path | None = field(default=None, repr=False)

    @property
    def local(self) -> bool:
        """Whether the server is on this machine, by a loopback name or a Unix socket's directory."""
        return self.host in ("127.0.0.1", "::1", "localhost") or self.host.startswith("/")


@dataclass(frozen=True)
class Workspace:
    """One host serves one workspace. Hosts under the same root share wiki layers."""

    name: str
    root: Path
    # The standing goal a swarm launch gives its agents when the launch names none. Guests can read it.
    swarm_goal: str | None = None
    # Set only when the operator has put this workspace on PostgreSQL. SQLite otherwise.
    postgres: PostgresStore | None = None

    @property
    def data_dir(self) -> Path:
        return self.root / "workspaces" / self.name


@dataclass(frozen=True)
class Wiki:
    """The shared wiki, off unless enabled: while off, none of its tools is offered."""

    enabled: bool = False


@dataclass(frozen=True)
class ForYou:
    """The per-alias board read, off unless enabled: while off, its tool is not offered and no place is kept."""

    enabled: bool = False
    telemetry_days: int = 0


@dataclass(frozen=True)
class Assignments:
    """Goal-scoped worker assignments, off until an operator enables the host feature."""

    enabled: bool = False
    result_review: bool = False
    issuer_roles: tuple[str, ...] = ()
    peer_questions: bool = False


@dataclass(frozen=True)
class Indexer:
    """The host owner's local indexing worker: the producer names its writer commands may act as, and the bounds
    every batch and commit is held to. Empty `producers` turns the writer off; the read-only commands need none."""

    producers: tuple[str, ...] = ()
    max_artifact_bytes: int = 16384
    max_citations: int = 64
    max_manifest_items: int = 500
    max_manifest_segments: int = 64
    page_items: int = 100
    max_open_batches: int = 4
    batch_ttl_seconds: int = 900
    max_input_segments: int = 256
    max_commits_per_hour: int = 60
    receipt_retention_days: int = 30
    max_generations: int = 3
    generation_retention_days: int = 30
    max_activation_reconcile: int = 10000
    max_vectors_per_generation: int = 1000000


@dataclass(frozen=True)
class GraphWorker:
    """The off-by-default background graph producer (`baton.graph.worker`); `config/graph_worker.py` validates it.

    Disabled unless `enabled = true`; every other value is then required or bounded as that module's `parse` says."""

    enabled: bool = False
    producer: str = ""
    state_dir: Path | None = None
    conversations: tuple[str, ...] = ()
    provider: str = "http"
    model: str = ""
    base_url: str | None = None
    api_key_env: str | None = None
    allow_no_key: bool = False
    # Environment names handed to a native client (its own auth home, for example); never Baton values.
    credential_env: tuple[str, ...] = ()
    # The native client executable and fixed leading arguments; the worker appends its isolation flags.
    command: tuple[str, ...] = ()
    # The worker's own home for the event-stream client: only the worker's login, mode 0700.
    client_home: Path | None = None
    generation: str | None = None
    poll_seconds: float = 30
    batch_size: int = 20
    # How long the oldest waiting post may wait for a full batch before a smaller one is due.
    max_wait_seconds: int = 21_600
    max_input_bytes: int = 512_000
    max_response_bytes: int = 4_000_000
    call_timeout_seconds: float = 300
    max_output_tokens: int = 4000
    daily_call_cap: int = 8  # 0 means no daily limit
    calls_per_cycle: int = 4
    publication_attempts: int = 3


@dataclass(frozen=True)
class Dashboard:
    """The optional read-only view of conversations, off unless enabled. It shows what `viewer_role` may see."""

    enabled: bool = False
    viewer_role: str | None = None
    listen_host: str = "127.0.0.1"
    listen_port: int = 8766
    # One more Host the view answers to, exactly, for an authenticating proxy in front of it. Off by default.
    proxy_host: str | None = None
    # Whose attention the Needs page is about: `viewer_role` unless set. Visibility stays `viewer_role`'s; this
    # only chooses which of the messages the viewer may already read are listed as needing that role.
    attention_role: str | None = None
    # Whether the Needs page lists the jobs waiting on `attention_role` when that isn't the viewer. Off: showing
    # them widens what the view's audience sees, so it is a decision of its own.
    attention_jobs: bool = False


@dataclass(frozen=True)
class Seat:
    """The optional browser seat for one human role, off unless enabled; see `baton.seat`."""

    enabled: bool = False
    role: str | None = None
    listen_host: str = "127.0.0.1"
    listen_port: int = 8767
    # The one exact https origin the seat is reached at, through a proxy that terminates TLS.
    origin: str = ""
    # A seat on a host name other services share hands them its cookie: allowed only when written down here.
    same_host_trust_accepted: bool = False
    idle_seconds: int = 3600
    absolute_seconds: int = 12 * 3600
    # The one zone the pages show times in; they run no scripts, so they can't ask the phone for its own.
    timezone: str = "UTC"

    @property
    def host(self) -> str:
        return urlparse(self.origin).netloc


@dataclass(frozen=True)
class Config:
    public_url: str
    listen_host: str
    listen_port: int
    data_dir: Path
    roles: dict[str, Role]
    tokens: tuple[StaticToken, ...]
    oauth: OAuth
    jobs: Jobs
    allowed_origins: tuple[str, ...] = ()
    # Raw `[integrations.<name>]` tables; each integration validates its own (see baton.integrations).
    integrations: dict[str, dict[str, Any]] = field(default_factory=dict)
    conversations: Conversations = field(default_factory=Conversations)
    dashboard: Dashboard = field(default_factory=Dashboard)
    seat: Seat = field(default_factory=Seat)
    search: Search = field(default_factory=Search)
    indexer: Indexer = field(default_factory=Indexer)
    aliases: Aliases = field(default_factory=Aliases)
    graph_worker: GraphWorker = field(default_factory=GraphWorker)
    wiki: Wiki = field(default_factory=Wiki)
    for_you: ForYou = field(default_factory=ForYou)
    assignments: Assignments = field(default_factory=Assignments)
    workspace: Workspace | None = None

    def __post_init__(self) -> None:
        if self.seat.enabled and isinstance(self.store, PostgresStore):
            raise ConfigError(
                "the browser seat cannot run on a PostgreSQL workspace: seat.lock keeps out a second host over one "
                "data directory, and not one elsewhere that opens the same workspace. Set seat.enabled = false"
            )

    @property
    def resource_url(self) -> str:
        return self.public_url + "/mcp"

    @property
    def store(self) -> Path | PostgresStore:
        """What `database.connect` opens for this host: the workspace's SQLite file, or its PostgreSQL store."""
        if self.workspace is not None and self.workspace.postgres is not None:
            return self.workspace.postgres
        return self.db_path

    @property
    def db_path(self) -> Path:
        """The workspace's SQLite file. A workspace on PostgreSQL has none, so code that asks for it is refused."""
        if self.workspace is not None and self.workspace.postgres is not None:
            raise ConfigError("this workspace is on PostgreSQL and has no SQLite database: open Config.store")
        return self.data_dir / "baton.db"

    @property
    def oauth_state_path(self) -> Path:
        return self.data_dir / "oauth.json"

    @property
    def audit_path(self) -> Path:
        return self.data_dir / "audit.jsonl"

    @property
    def revoked_tokens_path(self) -> Path:
        return self.data_dir / "revoked_tokens.json"

    @property
    def human_roles(self) -> frozenset[str]:
        return frozenset(name for name, role in self.roles.items() if role.human)

    def agent_kind(self, role: str) -> Literal["persistent", "ephemeral"] | None:
        """Classify the effective role on this call. Alias names and task assignments never enter into it."""
        entry = self.roles.get(role)
        if entry is None or entry.display_only:
            return None
        # The shared guest login always posts as an agent, even on hosts with a legacy human flag.
        if role == "guest":
            return "ephemeral"
        return None if entry.human else "persistent"

    def conversation_wakes(self, role: str) -> Literal["every", "addressed", "direct"]:
        """Which delivered conversation messages wake `role`. Every other kind of wake is unaffected.

        `every`: each message, as `only_when_addressed = false` asks. `addressed`: one whose `attention` names
        the role, or any decision request, as `only_when_addressed = true` asks. `direct`: only one whose
        `attention` names the role. With the setting left out a persistent agent gets `direct`, and any other
        role -- a human seat among them -- keeps `every`. This filters only what reached the mailbox, so it
        cannot widen a persistent agent past `conversations.delivery.delivers_to`, which keeps every other
        post on the board.
        """
        entry = self.roles.get(role)
        chosen = entry.wake.only_when_addressed if entry is not None else None
        if chosen is None:
            return "direct" if self.agent_kind(role) == "persistent" else "every"
        return "addressed" if chosen else "every"

    def author_kind(self, role: str) -> str:
        """What a message from `role` is recorded as when sent: `human` for a human role, otherwise `agent`."""
        entry = self.roles.get(role)
        return "human" if entry is not None and entry.human else "agent"

    def require_role(self, name: str) -> Role:
        role = self.roles.get(name)
        if role is None:
            raise ConfigError(f"unknown role {name!r}; configured roles: {', '.join(sorted(self.roles))}")
        return role
