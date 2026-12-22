# Roadmap

## PostgreSQL backend

**Status:** Optional, for one named workspace at a time, with the [limitations below](#open-limitations) open. SQLite is
the default, and a workspace stays on it until its operator moves it.

Behind the optional `postgres` extra, an operator can:

- [install, inspect and upgrade](postgres.md) a workspace on PostgreSQL 17;
- [route a host to it](postgres-routing.md) with `[workspace.postgres]`;
- [move one workspace](postgres-transfer.md) offline, from SQLite or back.

### Compatibility

The operations are the same functions on both databases. They share their SQL, except for search and
[a few connection methods](postgres.md#how-operations-run-on-it). The evidence recorded here is
[one hosted run](https://github.com/cesaregarza/baton/actions/runs/51148208184) of revision
`b5a3ea29e729509a9f6f4855823dbd6631b6adc0`, in the two jobs of `postgres`. That revision is from before a host could be
routed to PostgreSQL or a workspace moved:

| Job | Server | Result |
| --- | --- | --- |
| [Python 3.12](https://github.com/cesaregarza/baton/actions/runs/51148208184/job/157961399351) | PostgreSQL 17 | 92 cases in 7 files passed, none skipped |
| [Python 3.13](https://github.com/cesaregarza/baton/actions/runs/51148208184/job/157961399369) | PostgreSQL 17 | 92 cases in 7 files passed, none skipped |

The 92 include SQLite controls, so not every case runs on PostgreSQL or on both. The files are
`tests/test_postgres_*.py`, named here without that prefix. The other suites run on SQLite alone. In that run:

| Surface | Cases that reach PostgreSQL | Not exercised there |
| --- | --- | --- |
| Direct messages, inbox reads, acknowledgment | `messages`, `parity`, `contention` | A `wait` that blocks |
| Conversations, private membership, history, paging, attention, rate limits | `parity`, `contention`, `consumers` | |
| Resolutions, inspections, references, For You | `parity`, `contention`, `consumers` | |
| Guest aliases, role mapping, topic grants, guest limits, ended accounts | `parity`, `guard`, `contention` | |
| Worker assignments, result review, peer questions | `parity`, `guard` | |
| Topics, reference documents, the workspace's own wiki | `parity`, `contention` | |
| Jobs, wakes and reminders | `parity`, `contention` | |
| Search of messages, artifacts and wiki, with [its own ranking](postgres-search.md) | `search` | Its cost on a large workspace |
| Batches, vectors, graph publication and reads | `parity`, `contention`, `search` | The background graph worker |
| Restricted swarm seats and `reconcile_send` | `parity`, `contention` | Attention reports and host evidence |
| MCP Events | `consumers`: receipts, outcomes and their import | Subscribing and delivery |
| Browser seat | `consumers`: sessions, receipts, quotas | Startup and `seat.lock` |
| Secretary | `parity`: the summary archive | Inbox reads and assessments |
| Decision push, dashboard, CLI | None | All of it |
| Install, upgrade, isolation, rights | `workspace` | |
| Connections lost around a commit, a killed client | `contention`, `messages` | |

Those cases open the PostgreSQL store directly, or replace the function that opens `baton.db` in the test process. They
prove the operations, not that a host can be routed there. Routing and moving have their own cases in
`tests/test_postgres_routing.py` and `tests/test_postgres_transfer.py`, which are newer than that run and not in its
counts. The audit log and other [local files](postgres.md#left-out) stay local on either.

### Measured contention

The same run timed `tests/test_postgres_contention.py` on each database. In the overlapping case nine clients share one
workspace: four publishers make 12 posts each in one thread, one client repeats every request to recover its receipt,
two readers follow a mailbox and the change feed, and two sweepers dispatch wakes to a stub. No post was lost, stored
twice or out of order. Then one client makes 10 posts alone.

Times are milliseconds for each publisher's whole call, including its wait for the store's lock. Each cell is
median / p95 / longest:

| Python | Database | Overlapping, 48 posts | Whole overlapping case | Alone, 10 posts |
| --- | --- | --- | --- | --- |
| 3.12 | SQLite | 1.0 / 54.7 / 335.6 | 0.44 s | 0.7 / 1.6 / 1.6 |
| 3.12 | PostgreSQL | 25.1 / 42.8 / 63.2 | 0.60 s | 3.7 / 11.0 / 11.0 |
| 3.13 | SQLite | 1.7 / 131.0 / 181.7 | 0.39 s | 1.2 / 2.4 / 2.4 |
| 3.13 | PostgreSQL | 49.2 / 84.6 / 110.6 | 1.07 s | 6.4 / 8.0 / 8.0 |

In both jobs PostgreSQL's overlapping median was higher, and its p95 and longest post were lower. Alone, SQLite was
faster. These are single samples from shared runners with the server beside the client. They promise no throughput or
latency, do not rank the databases, and say nothing about Python versions. The two cases also differ in payload: only
the overlapping posts name their own `request_id`. With 10 posts, p95 is the longest one.

### Open limitations

- **Writers take turns.** One lock for each store allows one writer at a time, as in SQLite, and each write is several
  round trips to the server while it holds that lock. A distant server, more clients and sustained load are not measured.
- **Each operation connects again.** A host opens the workspace and checks its whole schema for each tool call and each
  background pass. The timings above are of connections that stayed open, so they leave that cost out.
- **Search has no index**, so its cost grows with the text a caller may read.
- **The browser seat is refused.** Its file lock must first become a lock in the database.
- **Nothing keeps out a second host** with another data directory. An operator must
  [bind each directory](postgres-routing.md#bind-the-data-directory) before a host can use it, which refuses a missing
  or empty one, but a copy of a bound directory is not told from the original. Run one host for each workspace.
- **An error's cause is in the server's log.** Neither an MCP client nor the CLI repeats the driver's text. The CLI
  gives only the kind of error, so a wrong password and an unreachable server can read alike.
- **Coverage is uneven.** The last column above lists what that run did not exercise on PostgreSQL. A shared route to
  the database is not proof of each surface.
- **Moving a workspace takes downtime.** The operator must stop every process that uses it. Once anything has started on
  the new store, the way back is another offline copy and not the old store.
- **`baton oauth revoke-all` does not check the binding** of the data directory, as `baton token revoke` does. In a wrong
  directory it ends nothing, and [answers `0`](postgres-routing.md#revoked-tokens) if no grant is there.
- **There is no way to seal a workspace again** after a server upgrade that words its catalogue differently.

Moving a live workspace is a separate decision for its operator, to be reviewed against these limits.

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
