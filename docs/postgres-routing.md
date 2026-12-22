# Serve a workspace from PostgreSQL

A host keeps its workspace in SQLite unless its operator chooses otherwise. This guide is for an operator who puts one
named workspace on PostgreSQL. Nothing selects it for you: no command, tool or environment variable does, and starting a
host never copies data.

Read [PostgreSQL workspaces](postgres.md) first. It covers the two roles, installation and what each check refuses.
[Moving a workspace](postgres-transfer.md) covers copying existing data and verifying the copy.

## Before you start

- **The browser seat does not run on PostgreSQL.** A config with both is refused. `seat.lock` is a file in the data
  directory. It cannot keep out a host elsewhere that opens the same workspace, and such a host could free the place of
  a send that is still in flight.
- **Run one `baton serve` for each workspace.** Nothing stops a second one with another data directory. It would have
  OAuth state, revocations, event subscriptions, an audit log and rate limits of its own, and could push the same
  decision again.
- Everything outside `baton.db` stays in the data directory and is still needed: the audit log, OAuth state, revoked
  tokens, subscriptions, integration and secretary state. The shared `general` and `operator` wiki layers stay in SQLite
  under the root, and so do swarm records and graph worker state wherever you keep them.

## Settings

Install `baton[postgres]` and the workspace, and keep the `installation_id` that installing returns. Then add one table
to the host's config. The name under `[workspace]` must be the one the workspace was installed with.

```toml
[workspace]
root = "/srv/baton"
name = "north"

[workspace.postgres]
installation_id = "install_0123456789abcdef0123456789abcdef"
host = "127.0.0.1"
port = 5432                          # the default
database = "example"
user = "example_runtime"             # the runtime role, never the owner
schema = "baton_north"
password_file = "/etc/baton-north/password"
```

`password_file` holds the runtime role's password on one line. A relative path starts at the config file's directory.
Give it a directory of its own, outside the data directory so that backups of one do not hold the other. If the host
runs as `baton`, an administrator can make them with:

```sh
install -d -o baton -m 700 /etc/baton-north
install -o baton -m 600 /dev/null /etc/baton-north/password   # then write the password with an editor
```

The user that runs Baton must own the directory and every file in it, with no group or other permissions and no
symlink. Its parents get the same checks as the [data directory's](../SECURITY.md#the-data-directory). Baton reads the
file at every open, so a new password needs no restart.

- There is no setting for a password or a URL, and an error about these settings does not repeat a value.
- Only this file is used. An empty one is refused, so `~/.pgpass` is never asked. If any of libpq's own variables is
  set, such as `PGHOSTADDR`, `PGSERVICE` or `PGPASSWORD`, every open is refused until it is unset.
- `127.0.0.1`, `::1`, `localhost` and an absolute Unix socket directory are this machine. Any other `host` is reached
  only over TLS with a verified certificate and host name. `ca_file` names your own certificate authority. Without it
  the system's are used.

## Bind the data directory

The settings alone open nothing. You also bind the host's data directory to the installation, once, with every Baton
process of the workspace stopped. The directory is `workspaces/<name>` under `workspace.root`. It must already exist,
private to the user that runs Baton. For a new workspace, an administrator can make it with:

```sh
install -d -o baton -m 700 /srv/baton/workspaces /srv/baton/workspaces/north
```

For a workspace that was served before, first look into the directory: it must hold that host's own `audit.jsonl`, and
its `revoked_tokens.json` and `oauth.json` if it had them. Then run this as the user that runs Baton. A relative
`workspace.root` starts at the config file's directory, so load the very file that the host will use:

```python
from baton import config
from baton.config import PostgresStore
from baton.database.route import bind_workspace

store = config.load("north.toml").store
assert isinstance(store, PostgresStore)
bind_workspace(store)
```

It opens the workspace with the host's own settings and makes every check below except for the binding. Only then does
it write `postgres.json`, with the workspace name and `installation_id`. It refuses a directory that is missing, holds
a SQLite database or is bound to another installation. Repeating it is harmless.

**No host and no command ever binds a directory, for reading or for writing.** A directory without `postgres.json` may
be a mount that is missing, a relative `workspace.root` that now leads elsewhere or a second, empty directory. Serving
from it would accept revoked tokens again and start another audit log. So put the right directory back, and bind only
one that you have checked. Baton cannot tell a copy of a bound directory from the original: never serve one.

With `postgres.json` present, a host whose `[workspace.postgres]` is missing refuses to start instead of making an empty
`baton.db`.

## What every open checks

The server, its loops, the dashboard, a secretary, telemetry and each CLI command open connections of their own, and
all go through the same checks:

1. The data directory exists, is private and holds no `baton.db`, `-wal`, `-shm` or `-journal`.
2. Its `postgres.json` names this workspace and `installation_id`.
3. The password file is private, and no libpq variable is set.
4. The login acts as itself and is this workspace's runtime role.
5. The workspace name, `installation_id`, version, schema and rights are exactly as installed.

Any failure refuses that open with `store_unavailable`. `baton serve` then does not start, and a CLI command exits with
status 2. Nothing is repaired, no SQLite file is made and no other store is tried. A read-only command also asks the
server to refuse writes in its session.

An error never repeats the driver's own text, which can name the server, its roles and stored values. It gives the kind
of error, such as `OperationalError`, and the server's log has the rest. If the database fails after a CLI command has
opened it, the command reports `store_failed` in the same way and exits with status 1.

These checks run once for each connection, so each call costs more round trips than on SQLite. Keep the server close,
and allow more connections than the calls you expect at once: a waiting `wait` holds one for up to 30 seconds.

### Revoked tokens

The list of revoked bearer tokens and the OAuth state are local files. Every use of them makes checks 1 and 2 by itself
and asks no server: checking a configured token or an OAuth grant, registering a client, issuing or refreshing a grant,
`baton token revoke` and `baton oauth revoke-all`. So you can revoke either kind while the server is down. In a missing,
unbound or wrong directory both commands are refused and nothing was revoked: put the right directory back and run the
command again. A running host refuses there too, even a grant that it had already loaded. A client whose token cannot be
checked gets a server error, not a 401.

## Switch an existing workspace

Rehearse this on fictional data first. The host is down from step 1 to step 7.

1. **Quiesce, before anything else.** Stop `baton serve` and every other producer: CLI and cron jobs, secretary workers,
   indexers, the graph worker and swarm launchers. Also disable the services and timers that would start one again.
   Baton cannot see all of them, so this is yours to make sure of. Keep them stopped until step 7.
2. **Back up** the whole root, the config file and the password's directory, the last one separately. The root has the
   database and the host's local files: OAuth state, revoked tokens, the audit log and event subscriptions. Also back
   up what you keep outside the root: secretary state, graph worker state, and swarm records and queues.
3. **Copy and verify** the database into a newly installed, empty workspace with the
   [offline transfer](postgres-transfer.md). Stop if verification does. Do not move or rename any file by hand until
   `verify` has returned.
4. **Retire the SQLite files.** Move `baton.db`, and `baton.db-wal`, `baton.db-shm` and `baton.db-journal` if present,
   out of the data directory together and under the same names. SQLite may need them to read the backup. Leave every
   other file where it is.
5. **Add `[workspace.postgres]`** and set `seat.enabled = false`.
6. **Bind** [the data directory](#bind-the-data-directory), the same one that the host has used until now. This writes
   `postgres.json`.
7. **Check, then serve.** `baton --config north.toml index changes --limit 1` opens the store read-only. Start
   `baton serve` once it answers, and the other producers after it.

**Before step 7 starts `baton serve` or any other producer, you can abort.** Remove the table, move `postgres.json` out
of the data directory, and move the SQLite files back together. Then start the host.

**Once any of them has started, assume that it has written**, even if no client has called: the background loops write
too. The SQLite backup is then out of date. Putting it back could lose writes, wake agents and push decisions again. If
you are in any doubt whether something ran, do not put it back. Return with a fresh copy as below.

For a new workspace, install it, add the table, make and bind its data directory, and start the host.

## Return to SQLite after new writes

1. Quiesce and back up as above, and back up the PostgreSQL schema.
2. Use the [transfer](postgres-transfer.md#return-to-sqlite) to write a new SQLite file at a fresh path, and verify it.
   A copy from before the host last served is not enough.
3. Only now move `postgres.json` out of the data directory, and keep it with the backup. Leave the host's other files
   where they are.
4. Check that the data directory has no `baton.db`, `-wal`, `-shm` or `-journal`: SQLite would apply an old one to the
   new file. Then rename the verified file to `baton.db`, private to the user that runs Baton.
5. Remove `[workspace.postgres]`. Then start the host. From here on the PostgreSQL workspace is the one out of date.

Keep the PostgreSQL workspace unchanged until you are satisfied, and never serve both.

## When something fails

| You see | What to do |
| --- | --- |
| `could not be reached, refused the login or failed a check` | Read the server's log, then restore the server or the password. The host needs no restart: its loops try again, and its next call opens a new connection |
| `is not bound` | The directory has no `postgres.json`. Check `workspace.root` and its mount before anything else. The server and the CLI make a missing data directory, empty, so a missing mount can look like this too. Bind only [a directory you have checked](#bind-the-data-directory) |
| `does not exist` | The data directory is missing. Check `workspace.root` and its mount |
| `still holds baton.db` | Two stores are present. Find out which one is current before you move either |
| `names another installation` | The config and `postgres.json` disagree. After you deliberately restore into a new installation, stop the host, move `postgres.json` aside, set the new `installation_id` and bind again |
| `store_failed` from a CLI command | The database failed after it was opened. The command may have stored its write: see below |
| `this workspace is on PostgreSQL` | The config lost `[workspace.postgres]`. Put it back |
| `has changed since Baton installed or upgraded it`, or a complaint about rights | Someone changed the schema or a grant. Undo that change as the owner |

**A call cut off by an outage may have been stored.** The client gets an MCP error that names no server, and never a
refusal, because a refusal would say that nothing was stored. Repeat a write only with the same `request_id`, or read
the state first. Baton never repeats started work by itself. An integration that cannot open the store when the host
starts is off until the next start.

**Backups.** Back up the schema with PostgreSQL's own tools as the owner or with `pg_read_all_data`, and the data
directory with it, while the host is stopped. The two belong together: cursors and receipts in the files refer to rows
in the database.
