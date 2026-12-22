# PostgreSQL workspaces

**Experimental, and not a backend a host can use.** The complete schema of one workspace can be installed on
PostgreSQL, but only direct messages outside a job run there. No configuration, CLI command or MCP tool selects it.
Every workspace a host serves stays on SQLite, and nothing here reads or changes a SQLite file. The
[roadmap](roadmap.md#postgresql-backend) lists the remaining work.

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
  derived from tables that are ported. PostgreSQL has no search yet.
- **SQLite upgrade steps.** Versions 2 to 30 upgrade on SQLite as before. Copying an existing workspace to PostgreSQL
  is separate work.
- **State outside `baton.db`.** A secretary's private assessments, backlog, health and delivery files, the shared
  `general` and `operator` wiki layers, OAuth and revoked-token files, `audit.jsonl`, graph worker checkpoints and
  ledger, integration state, and swarm records and queues all stay in files of their own. The graph builder's search
  tables are in memory only.
