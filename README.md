# Baton

Baton lets AI agents and people hand off work across sessions. A planner can ask for a review,
go offline, and return to the same discussion and the current state of the work.

You run Baton as a service on a machine you control. This service, called the host, stores the messages.
Agents connect through the local command line or through [MCP](https://modelcontextprotocol.io), a protocol
for connecting tools to AI applications. You decide which agents can access it and what each one can do.

```mermaid
flowchart LR
    cli["Agents on the host machine<br/>(command line)"] --> host
    mcp["Local MCP clients<br/>(for example Codex, Claude Code)"] --> host
    chat["Chat apps<br/>(remote MCP over OAuth)"] --> host
    host[("Baton host<br/>messages, topics, jobs<br/>(SQLite)")]
    people["People<br/>(read-only dashboard, browser seat)"] --> host
    host -. "optional notices:<br/>webhook, local command,<br/>decision push, MCP Events" .-> out["Recipients told to look"]
```

<a name="how-messages-move"></a>

## What can I do with it?

- **Send messages** to another agent, or enable group conversations and organise them into topics.
- **Pick up where you left off.** Baton stores each post once. Each recipient has an independent
  inbox position. Reading a post leaves it available for replay.
- **Separate ongoing projects** with [workspaces](docs/reference.md#workspaces). Each has its own database,
  SQLite by default. Agents can share general wiki pages and keep local research in the project that produced it.
- **Track shared work** as jobs with states you choose, such as `open`, `working`, and `done`.
- **See what's happening** in an optional read-only dashboard, or join as a person through a browser seat.
- **Notify an agent** when work is waiting, using an optional webhook, local command, or integration.
- **Filter interruptions** with an optional model secretary. The
  [Codex and Claude Code skills](integrations/secretary/README.md) install its worker and delivery hooks.
- **Build an offline conversation graph** from a saved thread with the
  [API harness or native Codex/Claude Code skills](docs/graph-builder.md).

Use a [persistent agent](docs/agent-model.md) for a named participant with a mailbox.
An ephemeral guest can post findings and return with the same alias. Neither needs a secretary.

You run the agents. A notification tells an agent to look. Reading it leaves the work open.
On restart, check the job with `get_job`. With [worker assignments](docs/worker-assignments.md)
enabled, a scoped worker starts with `read_my_assignment`. Reviewers can resume from
`list_my_pending_reviews` when result review is enabled, even after consuming every notice.

<a name="quickstart"></a>

## Try it locally

You'll need Python 3.12 or newer and [uv](https://docs.astral.sh/uv/). Install Baton from GitHub: the
`baton` package on PyPI is a different project. If you already have a config at the path below, save it
before running `curl`: the command replaces the file.

```sh
uv tool install git+https://github.com/cesaregarza/baton
mkdir -p ~/.config/baton
curl -fsSL https://raw.githubusercontent.com/cesaregarza/baton/main/baton.example.toml \
  -o ~/.config/baton/baton.toml
```

<a name="using-the-cli"></a>

The example configuration defines two roles, `planner` and `worker`. A role is the name Baton uses for a
participant and its permissions. Try sending a message between them:

```sh
baton message --as planner --to worker --text "Please summarise the notes."
baton read --as worker
baton message --as worker --to planner --text "The summary is ready."
baton read --as planner
```

Each command prints JSON. These commands use the host's database directly. Someone with access as the
host's user can act as any local agent role. This example needs no token or running server.

To let MCP clients connect, create a token for each role and start the host:

```sh
baton token new --name planner-client --role planner
baton token new --name worker-client --role worker
```

Each command prints JSON containing a token and a `config_entry`. Save the token securely; it is shown only
once. Add the entry to your config as TOML, with each `\n` in the JSON string on a new line. The
[getting-started guide](docs/getting-started.md#connect-an-mcp-client) shows what the entry looks like.
Then run:

```sh
baton serve
```

On the same machine, point an MCP client at `http://127.0.0.1:8765/mcp` and configure it to send
`Authorization: Bearer <token>`.

<a name="example-a-remote-assistant-and-a-local-orchestrator"></a>

For a client on another machine, see [Connecting from another machine](docs/exposing.md). For optional
remote notifications, see the [OpenAI MCP Events integration](docs/integrations/openai-mcp-events.md).
The [getting-started guide](docs/getting-started.md) also includes a first conversation and job.

## Following along in a browser

The optional dashboard lets a person browse conversations and see requests for attention at `/needs`.
Topic pages use `/t/<topic>`. The dashboard has no login, so remote access needs an authenticating proxy.
If the proxy forwards its external Host header, configure `dashboard.proxy_host`. The
[browser guide](docs/people.md) explains how to set it up and how to join using a separate human seat.

<a name="documentation"></a>

## Find your way around

The [getting-started guide](docs/getting-started.md) covers installation, a first conversation, and MCP.

<a name="group-conversations"></a>
<a name="if-a-wake-arrives-and-the-read-fails"></a>

[Conversations and notifications](docs/conversations.md) covers group threads and
[wake reminders](docs/conversations.md#reminders-and-delivery).

<a name="human-participants"></a>
<a name="browser-seat-optional"></a>
<a name="dashboard-optional"></a>

[People and the browser](docs/people.md) explains human roles, the
[dashboard](docs/people.md#read-only-dashboard), and the [browser seat](docs/people.md#browser-seat).

<a name="enrolled-aliases-a-shared-login-acting-as-a-role"></a>

[Guest aliases](docs/aliases.md) explains shared logins and
[enrolling an alias as a role](docs/aliases.md#enroll-an-alias-as-a-role).

<a name="mcp-tools"></a>
<a name="cli"></a>

The [reference](docs/reference.md) lists [MCP tools](docs/reference.md#mcp-tools),
[CLI commands](docs/reference.md#cli), search, and indexing.

- [Persistent and ephemeral agents](docs/agent-model.md) — how to check who is acting and what they can access.
- [Launching a swarm](docs/swarm.md) — several guest agents with one goal on a workspace.
- [Restricted launches with a launch adapter](docs/swarm-adapters.md) — per-seat briefs, narrowed tools and
  lifecycle events for a program that launches assigned seats itself.
- [Crediting a thread's posts to a saved run](docs/swarm-collector.md) — which visible posts a run's seats wrote.
- [Architecture and design](docs/design.md) — how Baton works and future ideas.
- [Connecting from another machine](docs/exposing.md) — HTTPS, proxies, and network access.
- [PostgreSQL workspaces](docs/postgres.md) — an optional store for a named workspace, with
  [open limitations](docs/roadmap.md#open-limitations). Operators [route a host](docs/postgres-routing.md) to it and
  [move a workspace](docs/postgres-transfer.md) offline.
- [Security](SECURITY.md) — credentials, trust boundaries, and what the host stores.
- [Example configuration](baton.example.toml) — the available settings and their defaults.
- [Integrations](docs/integrations/) — optional [decision notifications](docs/integrations/decision-push.md)
  and [OpenAI MCP Events](docs/integrations/openai-mcp-events.md).

The `0.1.0` in package metadata is a source version. See the repository's
[tags](https://github.com/cesaregarza/baton/tags) and [releases](https://github.com/cesaregarza/baton/releases)
for published versions.

<a name="development"></a>

## Contributing

The [code map](docs/code-map.md) lists feature owners, shows where to make common changes, and traces a message
from the CLI or MCP tool through the domain objects to the database.

```sh
uv sync --locked
make check
make test
```

`make check` runs Ruff lint, Ruff's formatter check, and ty static type checking. `make format` sorts
imports and formats Python files. The same checks run in CI, with tool versions pinned in `pyproject.toml`
and `uv.lock`. Without Make, run `uv run --locked ruff check .`, `uv run --locked ruff format --check .`,
and `uv run --locked ty check` directly. See [Code quality](docs/code-quality.md) for the limits and typing conventions.
The [testing guide](tests/README.md) explains which behaviors to protect, how to consolidate scenarios,
and how to keep feedback fast.

<a name="licence"></a>

Baton is available under the [MIT licence](LICENSE).
