# PostgreSQL workspaces

**Optional, and chosen by an operator for one named workspace at a time.** SQLite is the default. A host uses PostgreSQL
only when its own `[workspace.postgres]` names an installed workspace, and no workspace moves by itself. The
[roadmap](roadmap.md#postgresql-backend) says what has been tested and which limits are open. Read it before choosing.

This page covers installing a workspace, what each open checks and how the databases differ. Two operator guides cover
the rest:

- [Route a host to PostgreSQL](postgres-routing.md): the settings, the password file and what stops a host from serving.
- [Move a workspace](postgres-transfer.md): the offline copy in either direction, its checks, and recovery.

## Install and open one

Use `baton[postgres]` and PostgreSQL 17, the version CI tests. Baton creates no roles. As an administrator, make one
owner and one runtime role that no other workspace uses. Neither may be a superuser, and the runtime role may hold no
attributes, memberships or `CREATE` on the database:

```sql
CREATE ROLE example_owner LOGIN;
CREATE ROLE example_runtime LOGIN;
GRANT CREATE ON DATABASE example TO example_owner;
```

Set their passwords with `\password`. In your own code, give one to `PostgresTarget(password=...)`, whose repr hides it,
or leave it out and let libpq find it, for example in `~/.pgpass`. A host takes its password only from the private file
that its configuration names. The owner's settings belong with the operator, and the host needs only the runtime's:

```python
from baton import messages
from baton.database.postgres import PostgresTarget
from baton.database.postgres_workspace import WorkspaceOwner, WorkspaceRuntime, install_workspace, open_workspace

place = {"host": "127.0.0.1", "database": "example", "schema": "baton_example"}
owner = WorkspaceOwner(
    workspace="example", target=PostgresTarget(user="example_owner", **place), runtime_role="example_runtime"
)
installed = install_workspace(owner)

runtime = WorkspaceRuntime(
    workspace="example",
    installation_id=installed.installation_id,  # Keep it: it tells this installation from any other.
    target=PostgresTarget(user="example_runtime", **place),
)
with open_workspace(runtime) as conn:
    messages.send(conn, sender="planner", recipient="worker", text="Please check this")
```

To serve the workspace, [put the runtime's settings](postgres-routing.md) and this `installation_id` in the host's
configuration, and [bind its data directory](postgres-routing.md#bind-the-data-directory) once with `bind_workspace`.
The host then calls `open_workspace` itself.

| Operation | Role | What it does |
| --- | --- | --- |
| `install_workspace` | owner | Creates the schema, which must not exist yet. Repeating it checks the workspace and returns the same record |
| `inspect_workspace` | owner | Reports `absent`, `proof` (version 1) or `current`, and changes nothing |
| `upgrade_workspace` | owner | Upgrades an unchanged version 1 store in place. On a current workspace it only checks |
| `open_workspace` | runtime | Returns a checked connection for the caller to close |

Install and upgrade are one transaction each: an error or a lost connection leaves what was there before. They wait up
to 30 seconds for every open connection to close, and an open waits as long for them. After that each is refused. Two
that name the same runtime role also take turns, in whichever schemas, so only the first can have it.

An open connection is one server session. If that is lost, so are its checks and its lock: every later use raises, even
after `rollback()`, and the caller must call `open_workspace` again.

## What is refused

Each operation raises, and never repairs anything or uses another store, when:

- the service cannot be reached, or the schema is missing, owned by another role or not Baton's;
- the workspace's name, its `installation_id` or its runtime role is not the one given;
- the version is not the one this Baton has. Versions are PostgreSQL's own: 1 is the five-table store that
  `create_message_store` makes, and 2 is the first complete schema;
- the login acts as any role but itself, for example after `ALTER ROLE ... SET role`;
- any table, column, constraint, index, view, trigger, rule or function was added, changed or removed since the
  installation, or a sequence's settings were, such as its `CACHE`. The record keeps a digest of the server's own
  description of the schema. A sequence's next number is not part of it;
- `log_meta` lacks a valid `log_epoch`, `pruned_through` or `inspections_since`, as after an incomplete restore;
- the runtime role can do more or less than read and write the workspace's rows, or reaches another workspace. Grants
  on single columns or sequences and grant options count as more;
- any role besides these two is granted the schema. A backup should use the owner or `pg_read_all_data`.

The database enforces the roles too: a runtime role gets `permission denied` in another workspace's schema, and cannot
change its own schema or workspace record. A superuser or the owner can still do anything, so keep both off the host.

The digest uses the server's wording, which a new major version may change. If a workspace is refused after a server
upgrade, do not edit its record: there is no supported way to seal it again yet.

A version 1 store has no name in it, so `upgrade_workspace` records the one its operator gives. Its schema and tables
must already belong to the owner role.

## How operations run on it

`open_workspace` returns a `Connection`, and the domain modules take it as they take SQLite's. They hold one SQL text
for both databases. The connection hands each `?` or `:name` parameter to the driver and changes nothing else in a
statement, so SQL that only SQLite knows fails on the server. Values are never put into SQL.

What cannot be written once is a method of `Connection` in `database/driver.py`, overridden in `database/postgres.py`:

| Method | SQLite | PostgreSQL |
| --- | --- | --- |
| `transaction()` | `BEGIN IMMEDIATE` | `READ COMMITTED`, then one advisory lock for the store, so its writers take turns |
| `transaction(wait=False)` | `busy_timeout = 0` for one attempt | `pg_try_advisory_xact_lock`. Both raise `StoreBusy` |
| `snapshot()` | A deferred `BEGIN` | `REPEATABLE READ READ ONLY`, so a write inside one is refused |
| `table_exists()` | `sqlite_master` | `pg_class`, in the workspace's schema alone |
| `create_optional_tables()` | Creates a feature's tables on first use | Always raises `SchemaMismatch` and creates nothing |
| `utf8_size()` | `LENGTH(CAST(... AS BLOB))` | `octet_length(convert_to(..., 'UTF8'))` |
| `max_parameters` | The library's limit | 65535 |
| `driver_error` | `sqlite3.Error` | `psycopg.Error` |

A complete workspace already has every optional table, so no feature reaches that refusal. A version 1 store has none:
there worker assignments, result review, peer questions and For You are refused, even to the owner role, and the store
stays unchanged and ready for `upgrade_workspace`.

Search is the one other difference in SQL. [Search on PostgreSQL](postgres-search.md) has its rules and ranking.

These SQLite forms were replaced by ones that both databases take:

| Was | Now | Where |
| --- | --- | --- |
| `INSERT OR IGNORE`, `INSERT OR REPLACE` | `ON CONFLICT` naming the key | Rekey and enrolment arms, inspections, batch pages, summaries, MCP Events records |
| `SUM(column = ?)` | `COUNT(*) FILTER (WHERE column = ?)` | Hourly alias limits |
| `MAX(a, b)` of two values | `CASE`, or a condition on the `UPDATE` | Read positions, For You places |
| `CAST` beside `LIKE` in one `AND` | `CASE`, which fixes the order | Superseding a read batch's wakes |
| `:topic IS NULL OR ...`, an integer as a condition | The filter only when there is a topic, and `<> 0` | Attention signals |
| `LIMIT -1 OFFSET ?` | A slice of the few live rows | Browser seat sessions |
| `sqlite_master` | `table_exists()` | Worker assignments |

Other SQL was already valid on both. No runtime path uses `rowid`, `lastrowid` or SQLite's JSON functions on workspace
data: JSON is read in Python, and generated numbers come from `RETURNING` or a second read by a unique key. `PRAGMA`,
FTS tables and `sqlite_master` remain in SQLite's own modules (`driver.py`, `store.py` and `migrations.py` in
`database/`), in the SQLite side of search and in the local files [listed below](#left-out).

### Behavior that differs

- **NUL characters.** PostgreSQL cannot store one in text. An argument with a NUL is refused as `invalid_request`
  before its statement is sent, and the operation is rolled back. SQLite accepts it. Search and exact message reads
  [answer it](postgres-search.md#the-same-on-both-backends) as a name that nothing has.
- **Numbers of events and other identity rows** can have gaps, as [below](#intentional-differences). Their order is
  still commit order.
- **For You telemetry** that finds the store busy is queued, and a thread writes it on a connection of its own to the
  store the configuration names. Code that opens a PostgreSQL workspace its configuration does not name must give
  `Recorder` a `reopen` function. Without one the observation is dropped with a warning, and never goes to a SQLite
  file.
- **Errors of the database itself** have the driver's own class. Neither is a `BatonError`.

### After an uncertain outcome

Baton never repeats a write by itself. If the session is lost before the server confirms a `COMMIT`, the operation
raises, and the write is stored either whole or not at all. The connection refuses further use. Open another and repeat
the call with the same `request_id`: a stored request answers with its first receipt and `created: false`, or
`replayed: true` for an assignment. An operation without a request ID must be read back before it is repeated.

### What a host runs on it

These open the workspace themselves. Each opens `Config.store`, which is the SQLite file, or the PostgreSQL workspace
when the configuration names one:

- The MCP server and its guard, the worker bearer check in `auth.py`, the dashboard and the CLI on the host.
- The wake dispatcher, the graph worker, decision push and MCP Events.
- A secretary's reads of its inbox and the shared summary archive.

They share one route, but not the same amount of testing: see the [roadmap](roadmap.md#compatibility).

Every open reads the password file and makes all of the [checks above](#what-is-refused) again. If the service or a
check fails, that operation fails, and the next one opens anew. A host never falls back to SQLite and never writes to
both. An MCP client is told only that the workspace's database is unavailable or failed, and that a write may already be
stored. A CLI command also names the kind of error, and neither repeats the driver's own text.

The data directory is held to one store too. `postgres.json` binds it to one installation, and only the operator writes
that file, with `bind_workspace` while every Baton process is stopped. A host on PostgreSQL refuses, for reading and
writing alike, a directory that is missing, has no such file or still holds `baton.db`. An empty directory in the place
of the host's own would have no audit log and no revoked tokens. Checking a configured bearer token and
`baton token revoke` hold the directory to the same rule, [without asking the server](postgres-routing.md#revoked-tokens).
With the file present, a host that has lost its
`[workspace.postgres]` is refused instead of starting an empty SQLite database. Do not move the file aside to get past
a refusal: [the routing guide](postgres-routing.md) has the way back.

**The browser seat cannot run on PostgreSQL.** The configuration is refused while `seat.enabled` is true. `seat.lock` is
a file in the host's data directory, and it lets one host at a time free the places of sends that a crash cut off. It
does not keep out a host with another data directory that opens the same PostgreSQL workspace. Nothing else does either,
so run one host for each workspace.

## Move an existing workspace

[The transfer guide](postgres-transfer.md) has the steps. In short:

- It copies one workspace offline, from SQLite to PostgreSQL or back. It takes SQLite schema 31 and an installed,
  verified version 2 workspace on PostgreSQL 17, and the target must be empty.
- **Stopping everything is the operator's part.** Stop every Baton process that uses the workspace, and keep it stopped
  until the copy is verified, the data directory is bound and the host is switched. Plan for that downtime, and first
  back up the database and every local file of the host, such as OAuth state, revoked tokens, the audit log and queues.
- Until any host or background process starts on the new store, you can abandon the copy and start the host on its old
  one.
- **Once one has started, assume that it has written and that the old store is out of date**, even before any client
  calls. Going back then takes a fresh copy in the other direction, and `postgres.json` is moved aside only once that
  copy is verified. Starting a host on the old store instead could lose writes.
- Work that had started is not run again, and an uncertain receipt stays uncertain.
- The audit log, swarm records and other [state outside the database](#left-out) are not copied. They stay where they
  are, in the same protected data directory.

## Inventory

`baton/database/postgres_schema.py` corresponds to SQLite schema 31. The tests compare it with the database SQLite
really creates, by table, column, type, default, key, foreign key, number of checks and index.

| State | Tables |
| --- | --- |
| Authorization | `aliases`, `alias_bindings`, `alias_claims`, `alias_arms`, `alias_rekeys`, `alias_posts`, `alias_roles`, `core_enrolment`, `events_targets`, `topic_grants` |
| Messages and mailboxes | `posts`, `deliveries`, `mailboxes`, the `messages` view |
| Conversations | `conversations`, `participants`, `memberships` |
| Resolutions, inspections, relations | `post_resolutions`, `post_closes`, `post_inspections`, `post_references` |
| Topics, documents, wiki | `topics`, `reference_docs`, `reference_revisions`, `wiki_pages`, `wiki_revisions` |
| Audit and logs | `events`, `change_log`, `log_meta`, `topic_changes`, `topic_grant_events`, `events_rotations`, `events_occurrences`, `events_outcomes`, `events_receipts` |
| Jobs and background work | `jobs`, `job_moves`, `wakes`, `cursors` |
| Retry receipts | `message_requests`, `commit_requests`, and the `request_id` columns of other tables |
| Summaries, graph, vectors | `secretary_summaries`, `generations`, `batches`, `batch_pages`, `artifact_versions`, `artifact_inputs`, `artifact_depends_on`, `graph_snapshots`, `vectors`, `vector_skips` |
| Browser seat | `seat_sessions`, `seat_prelogin`, `seat_receipts`, `seat_requests` |
| Optional features | `worker_*`, `for_you_places`, `for_you_offers`, `for_you_impressions` |

### Intentional differences

| SQLite | PostgreSQL |
| --- | --- |
| `INTEGER`, `REAL`, `BLOB` | `BIGINT`, `DOUBLE PRECISION`, `BYTEA`. `posts.needs_decision` stays `INTEGER`, as in version 1 |
| `TEXT`, compared by bytes | `TEXT COLLATE "C"`, so paths and times sort the same under any database locale |
| Times | Unchanged: UTC ISO 8601 text, or epoch seconds where SQLite has `REAL`. Neither becomes a timestamp type, so stored values and public payloads stay the same |
| JSON | Unchanged: text, since digests and replies depend on its exact bytes |
| Message, conversation and other public IDs | Unchanged: text that Baton generates |
| `INTEGER PRIMARY KEY`, with or without `AUTOINCREMENT` | `BIGINT GENERATED ALWAYS AS IDENTITY`. Numbers are never reused, and a rolled-back write can leave a gap |
| Mailbox, conversation and revision numbers | Unchanged: counters that Baton assigns inside the write, without gaps |
| `WITHOUT ROWID` | An ordinary table |
| Optional tables, created when a feature is first enabled | Always present, because the runtime role cannot create any. A table being there enables nothing |
| `schema_version` | `baton_workspace`: name, installation, version, runtime role and digest |
| `log_meta` starting rows | The same three, new for each installation |

### Left out

- **Search indexes.** `messages_fts`, `artifacts_fts` and `wiki_fts`, with their triggers and shadow tables, are
  derived from tables that are ported. A search on PostgreSQL reads those tables and has [no index](postgres-search.md).
- **SQLite upgrade steps.** Versions 2 to 30 upgrade on SQLite as before. Do that first, then
  [move the workspace](#move-an-existing-workspace).
- **State outside `baton.db`.** A secretary's private assessments, backlog, health and delivery files, the shared
  `general` and `operator` wiki layers, OAuth and revoked-token files, `audit.jsonl`, graph worker checkpoints and
  ledger, integration state files, swarm records, queues, the [observer's private cursor](swarm-adapters.md#keep-a-private-observer-cursor)
  and the [pipeline supervisor's private
  lineage store](swarm-pipeline.md) all stay in files of their own. Those that are databases stay on SQLite
  and keep its syntax. The graph builder's search tables are in memory only.
- **MCP Events subscriptions.** Callback URLs, secrets and expiry times stay in `openai-mcp-events.json` in the host's
  data directory, under a file lock. What the integration records is in the workspace: delivery receipts, outcomes,
  occurrence times, secret rotations (never the secrets) and the alias each grant acts for, in the `events_*` tables.
