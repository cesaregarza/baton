# Roadmap

## PostgreSQL backend

**Status:** Complete schema and one operation. SQLite is the supported backend, and every workspace uses it.

Behind the optional `postgres` extra, an operator's own code can install, inspect, upgrade and open the schema of one
workspace on PostgreSQL. No configuration, CLI command or MCP tool selects it.
[PostgreSQL workspaces](postgres.md) has the steps, the inventory and what each open checks.

One operation runs there, a direct message outside any job, through the same `messages.send` that SQLite uses:

- Retries, conflicts, inbox positions, the event and the receipt behave as on SQLite. One advisory lock per store
  puts its writers in order, and `snapshot()` is a read-only `REPEATABLE READ` transaction.
- Two differences remain. PostgreSQL refuses text containing a NUL character, and a rolled-back send can leave a gap
  in event positions, though never in inbox positions.

Everything else still requires SQLite, although its tables exist: reading and acknowledging an inbox, jobs,
conversations, topics, wiki, aliases, wakes, search and derived data. SQL not yet ported uses `?` parameters, which
the PostgreSQL connection refuses. Remaining work is to port those operations, define equivalent search, copy an
existing SQLite workspace across, and run the message, retry, permission and concurrency scenarios on both backends.
Only then can a workspace select PostgreSQL.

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
