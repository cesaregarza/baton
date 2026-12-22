# Moving a workspace between SQLite and PostgreSQL

This is the operator's runbook for copying one stopped workspace to PostgreSQL, and for bringing it back with
everything written there since. It is a Python API in `baton/database/transfer.py`. No CLI command, MCP tool or
configuration reaches it, and it never switches a host. SQLite stays the default.

Rehearse the whole runbook on fictional data first. Moving a real installation needs its own authorization and review.

## What it does

| Call | Effect |
| --- | --- |
| `export(checkpoint, source=, target=)` | Copies the source into a private directory, for that target alone. Returns a `Checkpoint` with its `seal` |
| `restore(checkpoint, source=, target=, seal=)` | Fills the unused target from exactly that checkpoint |
| `verify(checkpoint, source=, target=, seal=)` | Reads all three whole and raises unless they are equal. Writes nothing |

The same three calls go either way. A `SqliteWorkspace` is a file, and a `PostgresWorkspace` is an installed workspace
with its owner's login. One side must be each, and both must name the same workspace.

A checkpoint is a directory with `workspace.db`, a complete SQLite database of schema 31, and `checkpoint.json`, which
names both sides and holds every table's row count and digest and the last number each one gave out. The `seal` is the digest
of `checkpoint.json`. Keep it apart from the directory: it is your approval of that copy.

Copied, with their IDs, times and order: every table in the [inventory](postgres.md#inventory). That includes request
IDs and their receipts, sends whose outcome is unknown to their sender, memberships, deliveries, read positions,
inspections, nonces, links, wakes with their leases and attempts, and the change log with its epoch. Numbers that a
deleted or rolled-back row used are not given out again.

Not copied: `schema_version` and `baton_workspace`, which each side has of its own, and the search indexes. A new SQLite
file builds its indexes from the rows. PostgreSQL has none.

## Before the downtime

1. Upgrade SQLite. Start the current Baton once on the existing workspace, so that its database is at schema 31. An
   older one is refused, and the transfer upgrades nothing.
2. Create the two roles and install the workspace, as [PostgreSQL workspaces](postgres.md#install-and-open-one) says.
   Use a new installation for each move, and never open a host on it before the switch.
3. Choose places. The checkpoint and the backup go outside the data directory, under directories that only you or root
   can write. A checkpoint needs about as much space as `baton.db`, and so does the copy on the other side.
4. Protect them. A checkpoint holds everything the workspace does, credential verifiers included, unencrypted. Its
   directory is `0700` and its files `0600`. Do not put it in shared or synchronized storage.

Give the owner's password to libpq in `~/.pgpass`, mode `0600`, and leave it out of the code. For a server on another
machine also give `PostgresTarget` `sslmode="verify-full"` and `sslrootcert`. The host never needs the owner's login.

## Stop everything

**This is yours to ensure, before the first `export`. The code cannot prove it on SQLite.** Stop the MCP host,
dashboard, browser seat, wake dispatcher, graph worker, secretaries, indexers, decision push, swarm launchers and any
`baton` command for this workspace. Disable the services, timers and cron jobs that would start one again. Keep all of
them stopped until the switch or until you give up.

- Let work that has started finish. A send without an answer stays uncertain, as after any stop. Its sender asks with
  the same `request_id` after the move. Do not send it again under another.
- `SELECT role, key, attempts FROM wakes WHERE status = 'pending'` lists wakes without a recorded result. The rows are
  copied as they are, and the transfer sends nothing. The next host treats them as it would after a restart: it retries
  one when its lease ends. Wait for them if a repeated callback would do harm.
- During a call, SQLite's write lock is held. A host that is writing makes the call raise `StoreBusy`, but one that is
  idle is not noticed. If it writes later, `restore` or `verify` refuses.
- On PostgreSQL a call waits up to 30 seconds for every open host to close and is refused after that. While it runs, no
  host can open the workspace, and no other client can write to its tables.

Then record the files that do not move, and back up the data directory with all of `baton.db`, `baton.db-wal`,
`baton.db-shm` and `baton.db-journal` that are there. `/srv/baton-move` stands for a private directory that you have
made. Run this from the data directory:

```sh
umask 077
find . -maxdepth 1 -type f ! -name 'baton.db*' ! -name 'baton-return.db*' -print0 | sort -z \
  | xargs -0 sha256sum > /srv/baton-move/beside.sha256
cp -a . /srv/baton-move/backup
```

The audit log, OAuth and revoked-token files, `openai-mcp-events.json`, locks and other files in the data directory
stay where they are, on either database. So do secretary state, graph worker state, the shared wiki layers, and swarm
records, receipts and queues. Those are outside the data directory, so the commands above miss them: back them up too.
The transfer reads and writes none of them, and nothing in them is to be run or sent again because of a move.

From here until `verify` has returned, do not move, rename or replace the source, the checkpoint or the target by hand.
A checkpoint names its source and target by path or installation, and every call reads the source again.

## Move to PostgreSQL

`installation_id` is what `install_workspace` returned. Run this as the user that owns the data directory:

```python
from pathlib import Path

from baton.database.postgres import PostgresTarget
from baton.database.postgres_workspace import WorkspaceOwner
from baton.database.transfer import PostgresWorkspace, SqliteWorkspace, export, restore, verify

here = SqliteWorkspace(workspace="example", path=Path("/srv/baton/workspaces/example/baton.db"))
there = PostgresWorkspace(
    owner=WorkspaceOwner(
        workspace="example",
        target=PostgresTarget(host="127.0.0.1", database="example", schema="baton_example", user="example_owner"),
        runtime_role="example_runtime",
    ),
    installation_id="install_0123456789abcdef0123456789abcdef",
)
checkpoint = Path("/srv/baton-move/to-postgres")

saved = export(checkpoint, source=here, target=there)
print(saved.seal, saved.contents.rows)
```

Before you approve the copy, check that it is of the right workspace. **A SQLite file does not record its workspace's
name.** Two things are refused: `workspaces/<name>/baton.db`, or `baton-return.db` beside it, under any name but that
one, and a source with an inspection that has no name or another one. A wrong file at any other path is copied without
complaint under the name you gave:

- `source.path` in `checkpoint.json` must be the `baton.db` that the host being moved uses. With the host's config still
  on SQLite, `baton.config.load("north.toml").store` gives that path for your own config file.
- `target` there must name the database, schema and `installation_id` that you installed for this move.
- The row counts must be what you expect.

Then approve it by its seal:

```python
seal = "the seal printed above"
restore(checkpoint, source=here, target=there, seal=seal)
verify(checkpoint, source=here, target=there, seal=seal)
```

Check the other files again, from the data directory, with `sha256sum -c /srv/baton-move/beside.sha256`.

### Give up, or switch

**Until a host or background process has started on the target, giving up costs nothing.** The SQLite file still has every
row. Undo any step of the switch that you have taken, then start the old host again. Once it has written, the PostgreSQL
copy is stale. `verify` refuses it, and the next attempt needs a new checkpoint and a new installation. No call empties
a target. Drop the unused schema yourself, as its owner, once you are sure which it is.

To switch, directly after `verify` and with everything still stopped, go on with step 4 of the
[routing guide](postgres-routing.md#switch-an-existing-workspace). It moves `baton.db` and any `-wal`, `-shm` and
`-journal` file out of the data directory together, gives the host its runtime login, binds the directory with
`bind_workspace`, which writes `postgres.json`, and starts one host. Then compare what a few roles read in known threads
and topics with what they read before.

**Starting any host or background process on PostgreSQL is the point of no simple return.** Assume that it has written
at once, before any client calls: claiming a wake is a write. From then on the old `baton.db` lacks something. Do not
start a host on it again: both stores would continue the same change log and mailbox numbers in different ways. If you
doubt whether something ran, treat it as if it had. Come back only as follows.

## Return to SQLite

Stop everything as above, and record and back up the other files again, under new names. Always export afresh: an older
checkpoint lacks what was written since. Export from PostgreSQL into a new directory and restore to a file that does not
exist yet. Do not name it `baton.db` in the data directory: `restore` refuses that name there while `postgres.json` says
that the workspace is on PostgreSQL, and looks for that file again just before it gives a new `baton.db` its name. Leave
`postgres.json` where it is until `verify` has returned.

```python
back = SqliteWorkspace(workspace="example", path=Path("/srv/baton/workspaces/example/baton-return.db"))
checkpoint = Path("/srv/baton-move/to-sqlite")

saved = export(checkpoint, source=there, target=back)
print(saved.seal, saved.contents.rows)
```

```python
seal = "the seal printed above"
restore(checkpoint, source=there, target=back, seal=seal)
verify(checkpoint, source=there, target=back, seal=seal)
```

Then go on with step 3 of the [routing guide](postgres-routing.md#return-to-sqlite-after-new-writes): move
`postgres.json` away, rename `baton-return.db` to `baton.db`, remove the host's PostgreSQL table and start the host. No
`baton.db`, `-wal`, `-shm` or `-journal` may be there before the rename. Until a host or background process starts on
SQLite you can undo those steps and go on with PostgreSQL. After that the PostgreSQL installation is the stale one, and
another move there needs a new installation.

## When something goes wrong

Nothing is repaired or retried by itself. Each call can be repeated with the same arguments, and changes nothing that is
already right.

| What happened | What is there | What to do |
| --- | --- | --- |
| `export` was interrupted | An unfinished checkpoint with whole tables | Repeat it. It continues with the first missing table |
| `restore` to PostgreSQL was interrupted | Nothing: it is one transaction | Repeat it |
| The connection was lost at the COMMIT | All of it or nothing | Repeat it. A target that is already right is only checked |
| `restore` to SQLite was interrupted | A file `.baton-return.db.….partial`, and no `baton-return.db` | Repeat it. It continues |
| "the source has changed since the checkpoint" | The target is as it was before the call | Find what is still running, stop it, and export into a new directory |
| "begun from other rows" | An old or foreign checkpoint | Export into a new directory |
| "the checkpoint is damaged" | An altered copy | Export into a new directory. Find out what altered it |
| "the unfinished copy is damaged" | An altered `.partial` file, left as it is | [Move it away](#a-file-that-is-refused) and repeat the call. A new export of the same rows leads to the same file |
| "says that this workspace is on PostgreSQL" | `postgres.json`, and no new `baton.db`. If it was written during the call, also a `.partial` file | Export for `baton-return.db` and restore to that. Do not move `postgres.json` to get past this |
| "has a second name" | One file under two names. An interruption at the end of a call leaves its `.partial` name too | Repeat the `export` or `restore` that made the file, which removes that name. If it is refused again, find the other name with `find DIRECTORY -samefile FILE` and remove that one |
| "was left by another database, or by a host" | A `-wal`, `-shm` or `-journal` file beside the file named | If a host has this file open, stop it, and take the target as [written to](#give-up-or-switch). If none has, move the side file to the backup of the database it belongs to. Then repeat |
| "the search index … does not match its rows" | A finished file that was altered. A source's own stale index is never refused, since indexes are not copied | [Move it away](#a-file-that-is-refused) and repeat the call |
| "is not as this version of Baton makes it" | A file that was altered, or made by another Baton or with a SQLite that differs in FTS5 | Use the same installation for every call. If you did, [move the file away](#a-file-that-is-refused) and repeat the call |
| "not the checkpoint that this seal approves" | Another manifest than you approved | Do not use it |
| "not a workspace just installed" | A target with rows, used numbers or a changed log epoch of its own, unchanged | Install a new workspace, and export for it |
| "already holds something else" | A file at the target's path, unchanged | Choose a new path, and export for it |
| "in use or being changed", `StoreBusy` | A host is still open | Stop it, then repeat |
| A table or column is named | A foreign, changed or damaged source | Do not edit the live database. Investigate on a copy of the backup |

An error names tables, columns and files, and never a stored value. Digests and row counts say something about private
rows, so keep `checkpoint.json` and the printed counts private too.

If PostgreSQL itself is lost after the switch, a checkpoint has only what was there when it was made. Back up the
installation with PostgreSQL's own tools, as the owner. A new SQLite file is made only from a source that can be read
and compared.

Delete checkpoints and unfinished `.partial` files once the backups that you mean to keep are confirmed.

### A file that is refused

The error names the file, or says that it is the unfinished one. What to do depends on which it is:

- **The target, such as `baton-return.db`**: if no host or background process has ever opened it, move it out of the
  data directory and repeat `restore`, which makes a new one. If one has, it may hold writes that nothing else has. Keep
  it and find out what happened first.
- **An unfinished `.….partial` file**: move it out of its directory, together with any `-wal`, `-shm` and `-journal` file
  that begins with its whole name, and repeat the same call. It starts again from the first table.
- **`workspace.db` in a checkpoint**: export into a new directory.

Never move a source, or `postgres.json`, because of one of these errors.

## Limits

- **Downtime** covers the export, the restore and the verification. Each reads both sides several times, so measure it
  in a rehearsal of the same size. No figure from the fictional test data applies.
- **Memory** holds up to 200 whole rows at a time, and a digest of every row of the table being read until that table is
  done. So it grows with the number of rows in the largest table. A digest is 32 bytes, and Python needs more than that
  to keep one. No size has been measured: watch the peak in a rehearsal with as many rows as the real workspace.
- **A NUL character in text**, or a value of another type than its column, stops an export from SQLite, since
  PostgreSQL cannot hold it. The error names the column. There is no option to change or skip a row.
- **`posts.post_key` and `wiki_pages.id`** go on from the highest row in a SQLite file that a host made, which records no
  more than that. A checkpoint and a file made by a return declare both `AUTOINCREMENT`, so they do remember a higher
  number that PostgreSQL gave out. Nothing else in their schema differs.
- **Optional tables** are all in a file made by a return, and empty if unused. A table being there enables nothing.
- **A workspace's name** is not in a SQLite file. For `baton.db` and `baton-return.db` in a directory
  `workspaces/<name>`, the name you give must be that one. At any other path it is your word.
- **Inspections** are the only rows that name their workspace, and every one must have the name you give. A source with
  even one that names another workspace or none is refused whole, and nothing is renamed or left out. So a workspace
  that was inspected before it was renamed, or on a host without `[workspace]`, cannot be moved.
- **Another Baton version** refuses a checkpoint if its schemas or its manifest format differ. Finish a move with the
  version that began it.
- The digests show loss, damage and mistakes. They are no protection from somebody who can write to your files.

`tests/test_postgres_transfer.py`, `test_postgres_watermarks.py` and `test_postgres_cutover.py` rehearse this on fictional
workspaces, in both directions. `tests/test_postgres_checkpoint.py` covers the file that a return makes: unfinished and
damaged ones, search indexes, second names and a data directory that is bound to PostgreSQL. It needs no server.
