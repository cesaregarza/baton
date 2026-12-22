# Roadmap

## PostgreSQL backend

**Status:** Complete schema, and the domain operations written for both databases. SQLite is the supported backend, and
every workspace uses it.

Behind the optional `postgres` extra, an operator's own code can install, inspect, upgrade and open one workspace on
PostgreSQL, and call Baton's domain operations on it. No configuration, CLI command or MCP tool selects it.
[PostgreSQL workspaces](postgres.md) has the steps, the inventory, the differences and what each open checks.

### Compatibility

The operations are the same functions on both databases. The CI job `postgres` runs the shared cases on PostgreSQL 17,
and every other test runs on SQLite. A surface counts as proven at a revision only when that job passes there with a
case for it. This table says how each is written, not that it has passed.

| Surface | On PostgreSQL |
| --- | --- |
| Direct messages, inbox reads, `wait`, acknowledgment | Shared SQL |
| Jobs, moves and their events | Shared SQL |
| Conversations, membership, history, attention, rate limits | Shared SQL |
| Resolutions, inspections, explicit references, For You | Shared SQL |
| Aliases, role mapping, topic grants, guest limits | Shared SQL |
| Worker assignments, result review, peer questions | Shared SQL. Their tables are always installed |
| Topics, reference documents, the workspace's own wiki | Shared SQL, with one method for text size |
| Search of messages, artifacts and wiki | [Its own matching and ranking](postgres-search.md), under the shared access rules |
| Wakes, reminders, decision push, MCP Events, browser seat | Shared SQL. Each opens its own store, by path |
| Batches, generations, vectors, graph publication and reads | Shared SQL |
| Secretary reads and the summary archive | Shared SQL. Each opens its own store, by path |
| Swarm reconciliation and attention reports | Shared SQL |
| Audit log, private secretary state, shared wiki layers, graph checkpoints, swarm records | Local files on either |

### Open limitations

- **Contention is not measured.** One lock for each store puts all its writers in turn, as SQLite does, and each write
  is several round trips to the server while it holds that lock. Figures belong here once a hosted CI run gives them,
  with the revision and what was run.
- **Search has no index**, so its cost grows with the text a caller may read.
- **Nothing routes to PostgreSQL.** Every [part that opens its own store](postgres.md#what-opens-its-own-store) needs
  the choice at once, and the browser seat's file lock must become a lock in the database.
- **There is no migration.** An existing SQLite workspace cannot be copied across.
- **There is no way to seal a workspace again** after a server upgrade that words its catalogue differently.

A workspace can select PostgreSQL only after the shared cases pass for every surface above and these are settled.

## Principal feedback for secretary triage

**Status:** Planned, not implemented.

Let a principal correct secretary judgments: flag a needless or false wake, explain a missed urgent item, and
say what matters or what to avoid. A future feedback loop should turn explicit, attributable,
principal-authorized updates into durable principal-specific guidance applied to later triage. Ordinary inbound
or relayed messages must not be able to rewrite that guidance.

The guidance and its effects should be observable, correctable, and reversible. Evaluate candidate guidance
against example alert windows and resulting wake decisions and summaries before relying on it. Choosing a model
alone does not guarantee resistance to gaming or manipulative feedback.

Policy `instructions` provides static operator preferences. This roadmap item concerns a future principal
feedback loop; it is not supported by the current policy or API. The current secretary policy format is version 3.
