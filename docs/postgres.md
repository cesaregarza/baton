# PostgreSQL workspaces

**Experimental, and not a backend a host can use.** One workspace can be installed on PostgreSQL, and Baton's domain
operations run on a connection to it. No configuration, CLI command or MCP tool selects it. Every workspace a host
serves stays on SQLite, and nothing here reads or changes a SQLite file. The
[roadmap](roadmap.md#postgresql-backend) says what is covered and what is left.

## Install and open one

Use `baton[postgres]` and PostgreSQL 17, the version CI tests. Baton creates no roles. As an administrator, make one
owner and one runtime role that no other workspace uses. Neither may be a superuser, and the runtime role may hold no
attributes, memberships or `CREATE` on the database:

```sql
CREATE ROLE example_owner LOGIN;
CREATE ROLE example_runtime LOGIN;
GRANT CREATE ON DATABASE example TO example_owner;
```

Set their passwords with `\password`. Give one to `PostgresTarget(password=...)`, whose repr hides it, or leave it out
and let libpq find it, for example in `~/.pgpass`. The owner's settings belong with the operator, and the host needs
only the runtime's:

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
after `rollback()`, and the host must call `open_workspace` again.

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

A complete workspace has every optional table for supported PostgreSQL features.
[Browser signup](signup.md) is SQLite-only. Its `seat_signup` and `seat_members` tables are outside this port.
A version 1 store has no optional tables. It refuses worker assignments, result review, peer questions and
For You, even for the owner role. The store stays unchanged and ready for `upgrade_workspace`.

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
- **For You telemetry** that finds the store busy is queued, and a thread writes it on a connection of its own. Give
  `Recorder` a `reopen` function for that. Without one the observation is dropped with a warning, and never goes to
  the host's SQLite file.
- **Errors of the database itself** have the driver's own class. Neither is a `BatonError`.

### After an uncertain outcome

Baton never repeats a write by itself. If the session is lost before the server confirms a `COMMIT`, the operation
raises, and the write is stored either whole or not at all. The connection refuses further use. Open another and repeat
the call with the same `request_id`: a stored request answers with its first receipt and `created: false`, or
`replayed: true` for an assignment. An operation without a request ID must be read back before it is repeated.

### What opens its own store

These open `baton.db` by its path and do not take a connection, so on their own they always use SQLite. The operations
they then call are the shared ones. Tests replace the function that opens the store for some of them, and the
[roadmap](roadmap.md#compatibility) lists what no test has run on PostgreSQL.

- The MCP server and its guard, the worker bearer check in `auth.py`, the dashboard, the browser seat and the CLI.
- The wake dispatcher, the graph worker, decision push and MCP Events.
- A secretary's reads of its inbox and the shared summary archive.

A route to PostgreSQL has to reach every one of them. The seat's lock also needs a replacement first. `seat.lock` is a
file in the host's data directory, and it lets one host at a time free the places of sends that a crash cut off. It
keeps out a second host over one SQLite file, but not one with another data directory that opens the same PostgreSQL
workspace.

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
- **SQLite upgrade steps.** Versions 2 to 30 upgrade on SQLite as before. Copying an existing workspace to PostgreSQL
  is separate work.
- **State outside `baton.db`.** A secretary's private assessments, backlog, health and delivery files, the shared
  `general` and `operator` wiki layers, OAuth and revoked-token files, `audit.jsonl`, graph worker checkpoints and
  ledger, integration state files, swarm records, queues, the [observer's private cursor](swarm-adapters.md#keep-a-private-observer-cursor)
  with its optional [standing revisions](swarm-adapters.md#continue-a-standing-assignment), and the [pipeline supervisor's private
  lineage store](swarm-pipeline.md) all stay in files of their own. Those that are databases stay on SQLite
  and keep its syntax. The graph builder's search tables are in memory only.
- **MCP Events subscriptions.** Callback URLs, secrets and expiry times stay in `openai-mcp-events.json` in the host's
  data directory, under a file lock. What the integration records is in the workspace: delivery receipts, outcomes,
  occurrence times, secret rotations (never the secrets) and the alias each grant acts for, in the `events_*` tables.
