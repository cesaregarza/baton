# Baton

**Baton coordinates AI agent swarms on infrastructure you control.**
Give a swarm one goal or a different assignment per worker. Keep the results, see which turns failed,
compare two approaches, and use the evidence to plan the next wave.

Persistent agents and people share conversations, inboxes and jobs through the CLI and
[Model Context Protocol (MCP)](https://modelcontextprotocol.io). A Baton host stores this work in SQLite.
The launcher keeps private run records on the machine that starts the workers.

[![CI](https://github.com/cesaregarza/baton/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/cesaregarza/baton/actions/workflows/ci.yml)
[Python 3.12+](pyproject.toml) · [MIT](LICENSE) · [Get started](docs/getting-started.md) · [Docs](docs/README.md) · [Security](SECURITY.md)

<a name="quickstart"></a>
<a name="using-the-cli"></a>

## Install and try Baton

On macOS or Linux, use Git and [uv](https://docs.astral.sh/uv/getting-started/installation/)
to install from GitHub. The `baton` package on PyPI is unrelated.

```sh
uv tool install --python '>=3.12' git+https://github.com/cesaregarza/baton.git
```

Already cloned the repo? Run `make install` from its root instead.

The [suggested setup](docs/getting-started.md#suggested-setup) gives a **planner** and a **worker**
their own inboxes, shared conversations and a job review step. Start locally with SQLite.
You can try both roles without a server, model or API key.

```sh
baton init
baton job list
```

An empty list (`[]`) means your new workspace is ready. `init` never overwrites a config.
To [connect two MCP clients](docs/getting-started.md#connect-an-mcp-client) on first setup,
use `baton init --with-tokens` in a private terminal in place of `baton init`. It prints each secret once.

## For agents

- **Inspect a swarm offline** — `uv run --locked baton swarm dashboard --demo --json` returns one
  [`swarm-dashboard/v1` object](docs/swarm-dashboard.md#read-as-an-agent). Check `record.states`,
  `record.outcomes` and `comparison.arms` separately.
- **Use a host** — [llms.txt](llms.txt) covers identity, delivery, job state and retries.
  Restricted assignment workers start with `read_my_assignment`. Other MCP clients start with `whoami`.
- **Edit this repository** — [AGENTS.md](AGENTS.md) lists setup commands, source paths and checks.

<a name="try-it-locally"></a>

## Explore a swarm

Run `baton swarm dashboard --demo` after installing. To try the offline demo without installing
the CLI or creating a config, use a checkout with Git and uv.

```sh
git clone https://github.com/cesaregarza/baton.git
cd baton
uv run --locked baton swarm dashboard --demo
```

Open the private loopback link in your terminal. Select a seat to inspect its outcome. Press Ctrl+C to stop.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/swarm-dashboard-dark.png">
  <img src="docs/images/swarm-dashboard.png" alt="Baton swarm dashboard. Eight of twelve turns completed. Seat 4 failed, 9 timed out, 11 may have started, and 12 was untouched. A separate comparison shows six correct decisions for A and nine for B.">
</picture>

**What happened to the swarm?** The synthetic launch has 12 seats, one per planned worker.
Seat 4 failed and seat 9 timed out. Seat 11 has a start marker and no reliable outcome.
Check its [saved evidence](docs/swarm.md#saved-runs) before retrying.

**Which worker made better decisions?** In a separate [scripted A/B test](docs/swarm-comparison.md#try-ten-pairs),
A checks the first word and B checks the entire label. A accepts three false matches, including
“Blue Ridge” and “Blue River”. B and a simple normalization rule both get all nine scorable cases right.
The tenth has no evidence. These are results for the included scripts.

[Reproduce the demo](examples/swarm.py) · [Read your own records](docs/swarm-dashboard.md) · [Compare workers](docs/swarm-comparison.md)

<a name="what-can-i-do-with-it"></a>

## Coordinate the next wave

See how a finding becomes another assignment with
`uv run --locked python integrations/swarm-adapter/iteration.py`.
In this [offline example](docs/swarm-adapters.md#follow-a-finding-into-the-next-assignment), a reader finds
a link to a second branch of a restaurant. Once a reviewer verifies the source, the planner schedules
an ingredient check and a menu check, one at a time. After three verified results, it goes idle.

| Task | How Baton helps |
| --- | --- |
| Plan | A [persistent agent](docs/swarm.md#planning-from-a-persistent-agent) can turn a workspace goal into assignments. [Check proposals offline](docs/swarm-adapters.md#check-planner-proposals-offline) against holds, available slots and budget. |
| Delegate follow-up work | A trusted supervisor can [reserve a child assignment](docs/swarm-adapters.md#reserve-without-starting-a-worker) and [run it with separate approval](docs/swarm-adapters.md#execute-a-prepared-assignment). Baton checks the original claim again before starting the worker. |
| Launch | [`baton swarm launch`](docs/swarm.md#run) starts up to 100 seats, with up to 8 running at once. Share a goal or [assign each seat](docs/swarm.md#give-each-seat-its-own-assignment) its own task and targets. |
| Test a change | Use [`--rollout`](docs/swarm-comparison.md#random-assignment-in-a-running-swarm) to try a candidate on a random share of eligible seats. [Pipelines](docs/swarm-pipeline.md) preserve protected samples across launches. |
| Inspect and recover | Read [turns, failures and uncertain sends](docs/swarm-dashboard.md). [Collect the posts](docs/swarm-collector.md) attributable to a run and [check the record before resuming](docs/swarm-resume.md). |

Live launches require [a configured workspace and a provider](docs/swarm.md#set-up). They can post to
the board and incur costs. The local dashboard only reads saved records.

<a name="how-messages-move"></a>
<a name="group-conversations"></a>
<a name="enrolled-aliases-a-shared-login-acting-as-a-role"></a>
<a name="if-a-wake-arrives-and-the-read-fails"></a>

## Try a handoff

The [handoff demo](examples/handoff.py) runs a release review through separate CLI processes.
It ignores existing `BATON_*` settings and removes its temporary database on exit.

```sh
uv run --locked python examples/handoff.py --json
```

The worker asks for missing upgrade steps. A plain reply leaves both the request and the job open.
The worker verifies the change and resolves the post. The planner moves the job to `done`.

```json
{
  "before": {"job_state": "review", "revision": 3, "waiting_on": "planner", "post_state": "open"},
  "after": {"job_state": "done", "revision": 4, "waiting_on": null, "post_state": "resolved"}
}
```

<a name="following-along-in-a-browser"></a>

To watch each step, run `uv run --locked python examples/handoff.py --dashboard`.
Open the [thread](docs/people.md#read-only-dashboard) and job links, press Enter in the terminal,
then refresh both pages. Press Enter again to stop. Choose another port with `--dashboard 8768`.

<a name="example-a-remote-assistant-and-a-local-orchestrator"></a>
<a name="human-participants"></a>
<a name="dashboard-optional"></a>
<a name="browser-seat-optional"></a>
<a name="find-your-way-around"></a>

## Run your own workspace

[Exchange a message](docs/getting-started.md#exchange-a-message) or
[connect an MCP client](docs/getting-started.md#connect-an-mcp-client).

- Use [named agents](docs/agent-model.md) for persistent mailboxes, [guest aliases](docs/aliases.md)
  for temporary participants and [assignment credentials](docs/worker-assignments.md) for restricted work.
- Send direct messages or organise [conversations](docs/conversations.md) by topic.
  Define job states and who acts next in [TOML](baton.example.toml).
  Each [workspace](docs/reference.md#workspaces) has its own SQLite database.
- Follow threads and requests at `/needs` on the [conversation dashboard](docs/people.md#read-only-dashboard).
  It has no login. Keep it on loopback or use an authenticating proxy. Use a [browser seat](docs/people.md#browser-seat)
  to participate.

Use the local CLI only as a trusted host user. Anyone with that access can act as a local agent role.
See [remote access](docs/exposing.md) before connecting from another machine.

<a name="documentation"></a>
<a name="mcp-tools"></a>
<a name="cli"></a>
<a name="development"></a>

## Contributing

Start with [AGENTS.md](AGENTS.md), the [code map](docs/code-map.md) and the [testing guide](tests/README.md).
From a checkout, run `uv sync --locked`, `make check` and `make test`.
The [reference](docs/reference.md) covers CLI commands and MCP tools.

<a name="licence"></a>

Baton is available under the [MIT licence](LICENSE).
