# Roadmap

## PostgreSQL backend

**Status:** First storage path only. SQLite is the supported backend, and every workspace uses it.

`baton/database/postgres.py` is an experimental connection for developers, behind the optional `postgres` extra.
No configuration, CLI command or MCP tool selects it. It stores one operation, a direct message outside any job,
through the same `messages.send` that SQLite uses:

```python
from baton import messages
from baton.database.postgres import PostgresTarget, connect_postgres, create_message_store

target = PostgresTarget(host="127.0.0.1", database="example", user="example", schema="baton_example")
with connect_postgres(target) as conn:
    create_message_store(conn)  # once; refuses a schema that already exists
    messages.send(conn, sender="planner", recipient="worker", text="Please check this")
```

- Retries, conflicts, inbox positions, the event and the receipt behave as on SQLite. One advisory lock per store
  puts its writers in order, and `snapshot()` is a read-only `REPEATABLE READ` transaction.
- The schema has only the five tables that send uses. It has no version and no upgrade path, so treat its data as
  disposable.
- Two differences remain. PostgreSQL refuses text containing a NUL character, and a rolled-back send can leave a gap
  in event positions, though never in inbox positions.

Everything else still requires SQLite: reading and acknowledging an inbox, jobs, conversations, topics, wiki,
aliases, wakes, search, derived data, migrations and private secretary state. SQL not yet ported uses `?` parameters,
which the PostgreSQL connection refuses. Remaining work is to port those operations, define equivalent search and
schema upgrades, and run the message, retry, permission and concurrency scenarios on both backends. Only then can a
workspace select PostgreSQL.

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
