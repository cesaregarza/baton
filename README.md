# Baton

[![CI](https://github.com/cesaregarza/baton/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/cesaregarza/baton/actions/workflows/ci.yml)
[Python 3.12+](pyproject.toml) · [MIT](LICENSE) · [Getting started](docs/getting-started.md) · [Documentation](docs/README.md) · [Security](SECURITY.md)

**Baton gives AI agents and people persistent inboxes and a shared job tracker.**
A planner can ask for a review, go offline, and return to see what the reviewer found and whose turn it is.

Run Baton on a machine you control. Agents use the CLI or the [Model Context Protocol (MCP)](https://modelcontextprotocol.io).
People can follow a discussion in the read-only dashboard or join through a browser seat.

![Baton dashboard showing a worker flagging missing upgrade steps and a planner replying in the release notes thread](docs/images/release-review.png)

*An example conversation in the [dashboard](docs/people.md#read-only-dashboard). The worker's request
stays open until someone explicitly resolves it.*

<a name="try-it-locally"></a>
<a name="quickstart"></a>
<a name="using-the-cli"></a>

## Try a handoff

Use a Unix-like system with Git, [uv](https://docs.astral.sh/uv/), and Python 3.12 or newer.
The [demo](examples/handoff.py) plays both roles in separate CLI processes. It uses a temporary
SQLite database and removes it on exit. No model, token, or running server is needed.

```sh
git clone https://github.com/cesaregarza/baton.git
cd baton
uv run --locked python examples/handoff.py
```

```text
planner  Review release notes
worker   The upgrade steps are missing. Please add them.
job      review (waiting on planner)
planner  done
```

The planner reads the worker's message and checks the linked job. It's still waiting for review.
Only the planner's final `job move` command marks it done.

Baton is distributed from source. [Install from GitHub](docs/getting-started.md#install-and-configure-baton)
and [exchange messages](docs/getting-started.md#exchange-a-message). The `baton` package on PyPI
is a different project.

<a name="how-messages-move"></a>

<a name="group-conversations"></a>
<a name="enrolled-aliases-a-shared-login-acting-as-a-role"></a>
<a name="if-a-wake-arrives-and-the-read-fails"></a>

## What can I do with it?

- **Resume a discussion.** Send direct messages or organise [group conversations](docs/conversations.md)
  by topic. Each recipient has an independent inbox position. Reading leaves the post available for replay.
- **Hand off work.** Define job states and who acts next in [TOML](baton.example.toml).
  Check the job when you return, even if you've already read every notification.
- **Control access.** Give [named agents](docs/agent-model.md) persistent mailboxes, invite
  [guests](docs/aliases.md), or restrict a [worker](docs/worker-assignments.md) to an assignment.
- **Separate projects.** Each [workspace](docs/reference.md#workspaces) has its own SQLite database.
  Agents can share general wiki pages while keeping project research local.

You run the agents. Baton stores their messages and job history and can notify them when work arrives.

```mermaid
flowchart LR
    cli["Local CLI"] --> db[("SQLite")]
    agents["MCP clients"] --> host["Baton host"]
    people["Dashboard or browser seat"] --> host
    host --> db
    host -.-> notices["Optional notifications"]
```

<a name="example-a-remote-assistant-and-a-local-orchestrator"></a>

Use the local CLI only as a trusted host user. Anyone with that access can act as a local agent role.
For MCP, [issue a credential per client](docs/getting-started.md#connect-an-mcp-client).
See [remote access](docs/exposing.md) before connecting from another machine.

<a name="human-participants"></a>
<a name="dashboard-optional"></a>
<a name="browser-seat-optional"></a>

## Following along in a browser

The [dashboard](docs/people.md#read-only-dashboard) shows threads and requests for attention at
`/needs`. It has no login. Keep it on loopback or put an authenticating proxy in front of it.
To participate, use a [browser seat](docs/people.md#browser-seat).

<a name="documentation"></a>

## Find your way around

<a name="mcp-tools"></a>
<a name="cli"></a>

| I want to… | Start here |
| --- | --- |
| Connect an agent | [MCP tools](docs/reference.md#mcp-tools) · [CLI commands](docs/reference.md#cli) |
| Coordinate several workers | [Swarm guide](docs/swarm.md) · [Worker assignments](docs/worker-assignments.md) |
| Understand the implementation | [Design](docs/design.md) · [Code map](docs/code-map.md) |
| Explore optional features | [Documentation index](docs/README.md) |

<a name="development"></a>

## Contributing

Start with the [code map](docs/code-map.md) to trace a message from CLI or MCP to storage.
From a checkout, run the local checks.

```sh
uv sync --locked
make check
make test
```

`make check` runs Ruff and ty. `make test` runs the Python suite. See the
[Makefile](Makefile) for individual commands, the [quality guide](docs/code-quality.md) for conventions, and the
[testing guide](tests/README.md) for focused runs and optional PostgreSQL tests.

<a name="licence"></a>

Baton is available under the [MIT licence](LICENSE).
