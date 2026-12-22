# Search on a PostgreSQL workspace

Message, artifact and wiki search run on an opened [PostgreSQL workspace](postgres.md) through the same functions as on
SQLite. `keyword_index` reports `words` there. SQLite keeps `fts5`, or `like` where it has no FTS5. No host can select a
PostgreSQL workspace yet.

## How a text is matched

The server puts each text in lower case, drops its accents and turns whatever stands between words into spaces. It does
the same to each term of the query, then looks for the term as a plain string. `baton/database/postgres_search.py` holds
the SQL.

- A query is never parsed on the server, so no operator, wildcard or quote in it means anything. Terms are bound
  parameters.
- It needs no extension, index, extra right or schema change. It uses the `pg_c_utf8` collation and Unicode
  normalization, so it needs PostgreSQL 17 and a UTF8 database. Results do not depend on the database's locale.
- What counts as a letter comes from Python and is sent with the query, so a query and a text are always split alike.

## The same on both backends

- Who may find what. The access conditions are the same SQL, applied before the rank and the limit: membership, join
  points, removal, direct messages, guests and the sources of an artifact.
- The checks on a query: 1 to 8 words, 200 characters, and `limit` from 1 to 50.
- Every word must appear, as a whole word, in any case and with or without accents. `build_status` finds the two words
  side by side.
- Only a wiki page's current text is searched, at or under `prefix`.
- Order is by rank, then newest first and last stored for messages, newest first and ID for artifacts, and path for wiki
  pages. A smaller `limit` returns the start of the same list.
- Query vectors only reorder keyword matches the caller may read.
- An ID or a producer with a NUL character in it names nothing, and is answered as one that does not exist.

## What differs

| | SQLite with FTS5 | PostgreSQL |
| --- | --- | --- |
| Rank | BM25, which weighs a term by how rare it is in the whole index | The share of the text that the matches fill, so no other text affects it. The order can differ, most of all for several words |
| Cost | An index lookup | Each text the other conditions leave is read and folded, so the time grows with their total size |
| Snippet | Up to 12 words, from the part SQLite scores best | Up to 12 words around the first match, with the same brackets |
| Accents | Dropped from the letters SQLite's tables list | Dropped from every script, so `й` and `и` match each other |

The cost is an open limitation. An index would need a new schema version, and there is no measurement yet that says how
large a workspace can grow without one.

## Not on PostgreSQL

`search_graph` and the graph builder search one graph in a temporary in-memory SQLite FTS5 table, whichever backend holds
the workspace. Secretary state, swarm records and the shared `general` and `operator` wiki layers also stay in local
files, so a search of those layers uses SQLite.
