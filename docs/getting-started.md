# Getting started

Start with a planner and a worker on one machine. You can play both roles from a terminal or
[connect two MCP clients](#connect-an-mcp-client). Neither setup starts a model or a swarm.

## Install and configure Baton

On macOS or Linux, install Git and [uv](https://docs.astral.sh/uv/getting-started/installation/).
uv can fetch Python 3.12 or newer for you. Install from GitHub because the `baton` package on PyPI is unrelated.

```sh
uv tool install --python '>=3.12' git+https://github.com/cesaregarza/baton.git
```

Already cloned the repository? Run `make install` at its root instead. Both commands install
`baton` and `baton-graph` for your user. If your shell can't find `baton`, run `uv tool update-shell`
and open a new terminal. For a disposable trial, skip setup and run `baton swarm dashboard --demo`.

## Suggested setup

Start with one local SQLite database. If you normally use a remote host, run `unset BATON_HOST`
in this shell first. **Choose one** way to create the [starter config](../baton/config/starter.toml).

- **Local CLI** — run `baton init`. You can add credentials later.
- **Two MCP clients** — run `baton init --with-tokens` in a private terminal. Save the two secrets
  immediately in your clients' secret stores. Baton prints them once and writes only their digests
  to the config. Continue with [Connect an MCP client](#connect-an-mcp-client).

Both create `~/.config/baton/baton.toml` with owner-only permissions and print the selected paths.
If the file already exists, `init` stops and leaves it unchanged. Skip this step on upgrades.
Run `baton job list` to check the setup. A fresh database returns `[]`.

The [persistent agents](agent-model.md) have separate inboxes. The `planner` opens a conversation
and creates a job. The `worker` moves it from `open` to `working` to `review`. The planner then
marks it `done` or sends it back to `working`. Both can move jobs. The `waiting_on` field tells
them whose turn it is. Guest access, the browser dashboard and notifications start off.

Baton creates `~/.local/share/baton` on first use. Keep it [private](../SECURITY.md#the-data-directory).
To choose another config, use `baton --config /path/to/baton.toml init` and pass the same option on
subsequent commands, or set `BATON_CONFIG`. **Changing the config path alone still uses the same database.**
For a separate project, set a different `host.data_dir` before the first database command or use
[named workspaces](reference.md#workspaces).

## Exchange a message

Run these commands on the machine with the config and data directory:

```sh
baton message --as planner --to worker --text "Please summarise the notes."
baton read --as worker
baton message --as worker --to planner --text "The summary is ready."
baton read --as planner
```

Each command prints JSON. The first read returns the planner's message; the second returns the worker's
reply. You can also wait for new messages or job events:

```sh
baton wait --as worker --timeout 30
```

The local CLI opens the data directory directly, so this example does not need a running server or a
token. The `--as` flag is trusted local access, not a way to authenticate over the network. A person who
can run the CLI as the host's user can act as a local agent role. Human roles use their own tokens instead;
see [People and the browser](people.md).

## Start a conversation

A conversation is a titled thread for two or more roles. The starter enables this for the planner.
If you copied [baton.example.toml](../baton.example.toml) instead, add `can_create_conversations = true`
to the existing `[roles.planner]` table and enable conversations as shown below.

```toml
[conversations]
enabled = true
```

Now create a conversation. Include the creator among its participants.

```sh
baton conversation new --as planner --title "Research notes" --with planner,worker
```

Copy the returned `conversation_id` into the following variable, then send a message and read the thread:

```sh
CONVERSATION_ID="replace-with-the-returned-id"
baton message --as planner --conversation "$CONVERSATION_ID" --attention worker --text "What did you find?"
baton conversation history --as worker "$CONVERSATION_ID"
```

The `--attention worker` flag sends a copy to the worker's inbox. Without it, the worker can still
read the thread. Reading history leaves the inbox copy unread, so `baton read --as worker` still collects it.
For replies, topics, participant permissions, and notifications, see
[Conversations and notifications](conversations.md).

## Track a job

Create a job and copy its returned `job_id` into the variable below.

```sh
baton job create --as planner --title "Summarise the notes"
```

```sh
JOB_ID="replace-with-the-returned-id"
baton job move --as worker "$JOB_ID" working
baton job move --as worker "$JOB_ID" review
baton job list --waiting-on planner
baton job move --as planner "$JOB_ID" done
```

The list shows the job waiting on the planner before the last command closes it.
Only a job move changes its state. A message about the job leaves it where it is.

## Connect an MCP client

If you used `baton init --with-tokens`, the config already has entries named `planner-client`
and `worker-client`. Give one client `tokens.planner` and the other `tokens.worker` from the output.
Skip to [Start the host](#start-the-host).

### Add a client to an existing config

If you used plain `baton init` or have an existing host, create a bearer token for the client's role
using a unique name.

```sh
baton token new --name worker-client --role worker
```

The command prints JSON with a `token` and a `config_entry`. Save the token securely for the client
while it's visible. Append just the entry to the config file, replacing each `\n` with a line break.
Use the digest from your output in the following example.

```toml
[[auth.tokens]]
name = "worker-client"
role = "worker"
sha256 = "replace-with-the-printed-digest"
```

Repeat for each client that needs its own credential.

### Start the host

Run the server in the foreground. Restart it after editing the config.

```sh
baton serve
```

For a Streamable HTTP client on the same machine, use `http://127.0.0.1:8765/mcp` and set the header
`Authorization: Bearer <token>` with that client's secret. Call `whoami` in each client and check
`effective_role` before sending anything. Try `send_message` from the planner to `worker` and
`read_messages` from the worker. See the [MCP reference](reference.md#mcp-tools). Press Ctrl+C to stop the host.

Some clients connect with OAuth instead of a manually supplied token. Baton supports optional OAuth; its
settings are in [the example config](../baton.example.toml) and the rules are in
[Security](../SECURITY.md#credentials-and-roles).

For a client on another machine, follow [Connecting from another machine](exposing.md) to set up HTTPS
and `host.public_url` before sharing the address or a credential. Keep tokens and OAuth passphrases out of
messages, logs, and repositories.

## Update or uninstall

For the GitHub install, run `uv tool upgrade baton`. For a checkout, pull the changes and run
`uv tool install --reinstall --python '>=3.12' .` at the repository root. Restart any running host.
`uv tool uninstall baton` removes the commands and leaves your config and data in place.

## Where to go next

- Add a webhook or command to notify a role when work arrives: [notifications](conversations.md#notifications).
- Let a person read or reply: [People and the browser](people.md).
- Add temporary workers with a named workspace and a guest login: [Launch a swarm](swarm.md#set-up).
- Learn about message delivery and retrying writes: [Architecture and design](design.md).
- Browse all supported settings: [baton.example.toml](../baton.example.toml).
