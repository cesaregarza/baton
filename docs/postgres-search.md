# Search on a PostgreSQL workspace

Message, artifact and wiki search run on an opened [PostgreSQL workspace](postgres.md) through the same functions as on
SQLite. `keyword_index` reports `words` there. SQLite keeps `fts5`, or `like` where it has no FTS5. A host searches this
way once its operator has [routed it to PostgreSQL](postgres-routing.md).

## How a text is matched

The server puts each text in lower case, drops its [accents](#what-differs) and turns whatever stands between words into
spaces. It does the same to each term of the query, then looks for the term as a plain string.
`baton/database/postgres_search.py` holds the SQL.

- A query is never parsed on the server, so no operator, wildcard or quote in it means anything. Terms are bound
  parameters.
- It needs no extension, index, extra right or schema change. It uses the `pg_c_utf8` collation and Unicode
  normalization, so it needs PostgreSQL 17 and a UTF8 database. Results do not depend on the database's locale.
- What counts as a letter comes from Python and is sent with the query, so a query and a text are always split alike.

## The same on both backends

- Who may find what. The access conditions are the same SQL, applied before the rank and the limit: membership, join
  points, removal, direct messages, guests and the sources of an artifact.
- The checks on a query: 1 to 8 words, 200 characters, and `limit` from 1 to 50.
- Every word must appear, as a whole word, in any case. Latin letters match with or without their accents, so `resume`
  finds `Résumé`. `build_status` finds the two words side by side.
- Only a wiki page's current text is searched, at or under `prefix`.
- Order is by rank, then newest first and last stored for messages, newest first and ID for artifacts, and path for wiki
  pages. In this order, a smaller `limit` returns the start of the same list.
- Query vectors only reorder keyword matches the caller may read. They reorder a pool of up to four times `limit` for
  messages and as many for artifacts. A larger `limit` widens the pool, and a match that enters it can come first, so
  with a query vector a smaller `limit` need not return the start of the same list.
- An ID or a producer with a NUL character in it names nothing, and is answered as one that does not exist.

## What differs

| | SQLite with FTS5 | PostgreSQL |
| --- | --- | --- |
| Rank | BM25, which weighs a term by how rare it is in the whole index | The share of the text that the matches fill, so no other text affects it. The order can differ, most of all for several words |
| Cost | An index lookup | Each text the other conditions leave is read and folded, so the time grows with their total size |
| Snippet | Up to 12 words, from the part SQLite scores best | About 12 words around the first match, with the same brackets and [its own bounds](#snippet-bounds) |
| Accents | Dropped from the letters SQLite's tables list | The combining marks U+0300 to U+036F are dropped from any letter, so `й` and `и` match each other. Other marks are not: `が` and `か` are different words, because the Japanese dakuten is U+3099 |

### Snippet bounds

A PostgreSQL snippet starts three words before the first match, or earlier near the end of the text, and covers up to
12 words. An underscore separates words, so `build_status` counts as two. A match that starts within the 12 is not split
there, so a long underscore phrase can take the snippet past 12 words.

Characters are bounded too. At most 200 are shown on each side of the first match, which can cut a word, and a later
match that would pass that limit is left out. A match longer than 200 characters is shown as its first and last 100
with `…` between them. Brackets and `…` come on top of these.

## Cost

The cost is an open limitation. An index would need a new schema version, and there is no measurement yet that says how
large a workspace can grow without one.

- **For each text** that the other conditions leave, the server runs two regular expression replacements, two
  normalizations and a change of case over its whole length, then one string search or more for each term. `limit` does
  not reduce this, since every match has to be ranked first. A narrower thread, topic or `before` does.
- **For each keyword query**, Baton sends the pattern of what stands between words, as one bound parameter. It takes 21
  bytes for each of several hundred ranges, so some tens of kilobytes at most. A search of messages and artifacts is two
  queries. PostgreSQL compiles the pattern and keeps it for the session, so a new connection compiles it again.
- **Once in each host process**, the first search makes that pattern from Python's own Unicode data. It looks at 1.1
  million code points one at a time and keeps only the ranges. First searches that overlap may each do so.

## Not on PostgreSQL

`search_graph` and the graph builder search one graph in a temporary in-memory SQLite FTS5 table, whichever backend holds
the workspace. Secretary state, swarm records and the shared `general` and `operator` wiki layers also stay in local
files, so a search of those layers uses SQLite.
