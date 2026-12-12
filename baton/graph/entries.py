"""One-line entries over a graph snapshot: what a scoped read loads instead of whole posts or JSON rows.

Every byte a read returns is context its caller spends, so an entry carries only what a reader acts on, on
one line:

    statement  120-2 | S3 S7 | supersedes>98-1 responds_to<131-4 | text
    decision   D12 | S3 S7 | rests on 120-2 post:131 | changed at post 131 | text
    strand     S3 | active | 14 statements, summarized through post 131 | title

A statement's connections read `kind>id` when it does that to the other statement and `kind<id` when the
other does it to this one. Only standing content is served: a fully replaced statement and a superseded
decision are left out, along with every connection and reference to them, and a partly replaced statement
shows the text that still stands.

Nothing here reads the host database or decides who may read; `baton.graph.reader` authorizes first and hands
the snapshot in. Search runs over a throwaway in-memory index built for the one call, or for one block of calls
over the same snapshot (`Entries.searching`); it is never shared beyond that.
"""

import re
from collections.abc import Collection, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from typing import Any, Protocol

from baton.database import Connection, memory, store
from baton.errors import GraphUnavailable
from baton.graph.snapshot import STATEMENT_ID, edge_key, ordinal_key, statement_key

WHOLE_BYTES = 400  # a search hit with more text than this comes back as an excerpt
QUERY_WORDS = 16
FUSE_DEPTH = 20  # each query feeds at least this many of its best hits into the fusion
FUSE_RANK = 60  # reciprocal rank fusion: a hit at rank r scores 1 / (FUSE_RANK + r)
EXCERPT_TOKENS = 24
NAMED = 5  # the reason a replaced statement is missing names this many replacers or references, then counts
POST_ID = re.compile(r"post:([1-9][0-9]*)")
MATCH = (
    f"SELECT id, snippet(unit, 1, '', '', ' … ', {EXCERPT_TOKENS}) FROM unit WHERE unit MATCH ? ORDER BY rank LIMIT ?"
)


class Search(Protocol):
    """`Entries.search` bound to an index that is already built."""

    def __call__(self, queries: list[str], limit: int, exclude: Collection[str] = ()) -> list[str]: ...


@dataclass(frozen=True)
class Entry:
    """One standing statement or active decision; `head` is everything on its line before the text."""

    id: str
    head: str
    text: str

    @property
    def line(self) -> str:
        return f"{self.head} | {self.text}"


class Entries:
    """The standing entries of one snapshot: statements in post order, then active decisions."""

    def __init__(self, snapshot: dict[str, Any]) -> None:
        self._snapshot = snapshot
        statements, decisions = snapshot["statements"], snapshot["decisions"]
        standing = sorted(
            (sid for sid, s in statements.items() if s["relevance"] != "completely_superseded"), key=statement_key
        )
        links, self._replaced_by = _connections(snapshot["edges"], set(standing))
        self._entries = {sid: _statement(statements[sid], links[sid]) for sid in standing}
        self._of_post: dict[int, list[str]] = {}
        for sid in standing:
            self._of_post.setdefault(statements[sid]["seq"], []).append(sid)
        for key in sorted(decisions, key=ordinal_key):
            if decisions[key]["status"] == "active":
                self._entries[key] = _decision(decisions[key], set(standing))

    def outline(self) -> list[str]:
        """Every strand, active or resolved, as one line."""
        strands = sorted(self._snapshot["strands"].values(), key=lambda strand: ordinal_key(strand["id"]))
        return [
            f"{s['id']} | {s['state']} | {len(s['statement_ids'])} statements, "
            f"summarized through post {s['summary_through']} | {_flat(s['title'])}"
            for s in strands
        ]

    def search(self, queries: list[str], limit: int, exclude: Collection[str] = ()) -> list[str]:
        """The best `limit` entries across the queries, best first; one ranked high by several queries wins.

        Entries named in `exclude` are ranked as if they were not there, so a caller that names what it already
        holds gets the next best in their place.
        """
        with self.searching() as search:
            return search(queries, limit, exclude)

    @contextmanager
    def searching(self) -> Generator[Search]:
        """`search` over one index of these entries, for as many calls as the block makes; closed when it ends.

        The entries never change, so a caller searching them repeatedly builds the index once instead of per call.
        """
        with memory() as index:
            self._load(index)
            yield partial(self._search, index)

    def _search(self, index: Connection, queries: list[str], limit: int, exclude: Collection[str] = ()) -> list[str]:
        scores: dict[str, float] = {}
        excerpts: dict[str, str] = {}
        depth, exclude = max(limit, FUSE_DEPTH), set(exclude)
        for query in queries:
            fresh = [hit for hit in _matches(index, query, depth + len(exclude)) if hit[0] not in exclude]
            for rank, (uid, excerpt) in enumerate(fresh[:depth], 1):
                scores[uid] = scores.get(uid, 0) + 1 / (FUSE_RANK + rank)
                excerpts.setdefault(uid, excerpt)
        best = sorted(scores, key=lambda uid: -scores[uid])[:limit]
        return [_hit(self._entries[uid], excerpts[uid]) for uid in best]

    def find(self, wanted: str) -> list[tuple[str, str]]:
        """The whole entries one id names, as (entry id, text); empty when it names nothing standing.

        A statement or decision id names itself, a strand id its summary and open work, and `post:N` every
        standing statement taken from post N.
        """
        if wanted in self._entries:
            return [(wanted, self._entries[wanted].line)]
        if wanted in self._snapshot["strands"]:
            return [(wanted, _card(self._snapshot["strands"][wanted]))]
        post = POST_ID.fullmatch(wanted)
        if post is None:
            return []
        return [(sid, self._entries[sid].line) for sid in self._of_post.get(int(post.group(1)), [])]

    def why_missing(self, wanted: str) -> str:
        """Why `find` returned nothing for this id: one short line a reader can act on, whatever the snapshot holds."""
        if wanted in self._snapshot["statements"]:
            return self._replacement(wanted)
        if wanted in self._snapshot["decisions"]:
            return "superseded decision"
        post = POST_ID.fullmatch(wanted)
        if post is None:
            return "no such id; ids look like 120-2, D12, S3 or post:120"
        if int(post.group(1)) > self._snapshot["covered_through_seq"]:
            return "that post is after this graph's coverage; read it with read_history"
        return "no standing statements from that post"

    def instead(self, wanted: str, ids: Sequence[str]) -> str:
        """What to read when the entries `find` gave for this id (`ids`) are too large to return: one instruction.

        Only a strand is ever read in parts. Anything else is read where it came from: a statement at its post,
        a decision at the posts its evidence names, and a post's statements one id at a time or at the post.
        """
        if wanted in self._snapshot["strands"]:
            return "read it in parts with read_graph_strand, collection card"
        if wanted in self._snapshot["decisions"]:
            refs = self._snapshot["decisions"][wanted]["evidence"]
            posts = {int(ref[5:]) if POST_ID.fullmatch(ref) else statement_key(ref)[0] for ref in refs}
            if not posts:
                return "its evidence names no post to read in its place"
            return f"read the posts it rests on with read_history: {_latest([str(seq) for seq in sorted(posts)])}"
        post = statement_key(ids[0])[0]
        if len(ids) == 1:
            return f"read post {post} with read_history"
        return f"ask for them by id, {ids[0]} through {ids[-1]}, or read post {post} with read_history"

    def _replacement(self, replaced: str) -> str:
        """What a fully replaced statement gave way to: the standing statements its replacers lead to, if any.

        A replacer that was replaced in turn is followed. When nothing standing is reached, the chain ends at
        statements that no edge replaces. The relevance evidence of the ends it names is offered as evidence for
        the change and never as the replacement, because the graph does not record that it is one.
        """
        standing, ends, seen, unvisited = set(), [], {replaced}, [replaced]
        while unvisited:
            node = unvisited.pop()
            replacers = self._replaced_by.get(node, [])
            if not replacers:
                ends.append(node)
            for replacer in replacers:
                if replacer in self._entries:
                    standing.add(replacer)
                elif replacer not in seen:
                    seen.add(replacer)
                    unvisited.append(replacer)
        if standing:
            return f"replaced in full by {_latest(sorted(standing, key=statement_key))}"
        ends.sort(key=statement_key)
        reason = "replaced in full; no replacement recorded"
        if replaced not in ends and ends:
            reason = f"replaced in full by {_latest(ends)}, replaced in turn; no standing replacement recorded"
        cited = (ref for end in ends[-NAMED:] for ref in self._snapshot["statements"][end]["relevance_evidence"])
        refs = list(dict.fromkeys(cited))
        if refs:
            more = f" and {len(refs) - NAMED} more" if len(refs) > NAMED else ""
            reason += f"; evidence for the change: {' '.join(refs[:NAMED])}{more}"
        return reason

    def _load(self, index: Connection) -> None:
        if not store.fts5_available(index):
            raise GraphUnavailable("graph search needs SQLite FTS5, which this host does not have")
        with index.transaction():  # one commit for the whole corpus, not one per entry
            index.execute("CREATE VIRTUAL TABLE unit USING fts5(id UNINDEXED, text, tokenize='porter unicode61')")
            index.executemany(
                "INSERT INTO unit (id, text) VALUES (?, ?)",
                [(entry.id, entry.text) for entry in self._entries.values()],
            )


def _connections(edges, standing):
    """Each standing statement's connections, in canonical edge order, and what replaced each left-out one."""
    links: dict[str, list[str]] = {sid: [] for sid in standing}
    replaced_by: dict[str, list[str]] = {}
    for edge in sorted(edges, key=edge_key):
        source, target, kind = edge["from"], edge["to"], edge["kind"]
        if source in standing and target in standing:
            links[source].append(f"{kind}>{target}")
            links[target].append(f"{kind}<{source}")
        elif kind == "supersedes" and target not in standing:
            replaced_by.setdefault(target, []).append(source)
    return links, replaced_by


def _latest(ids):
    """The last few of these ids, and how many came before them."""
    earlier = len(ids) - NAMED
    return " ".join(ids[-NAMED:]) + (f" and {earlier} more before them" if earlier > 0 else "")


def _statement(statement, links):
    strands = " ".join(sorted(statement["strand_ids"], key=ordinal_key)) or "-"
    head = f"{statement['id']} | {strands} | {' '.join(links) or '-'}"
    return Entry(statement["id"], head, _flat(statement["surviving_text"] or statement["text"]))


def _decision(decision, standing):
    applies = decision["applies_to"]
    strands = "all" if applies == ["all"] else (" ".join(sorted(applies, key=ordinal_key)) or "-")
    refs = [ref for ref in decision["evidence"] if not STATEMENT_ID.fullmatch(ref) or ref in standing]
    head = f"{decision['id']} | {strands} | rests on {' '.join(refs) or '-'}"
    return Entry(decision["id"], f"{head} | changed at post {decision['last_changed']}", _flat(decision["text"]))


def _card(strand):
    """A strand opened whole: its heading line, its summary, then its open work."""
    work = "".join(f"\n- {_flat(item)}" for item in strand["open_work"]) or "\n(none)"
    heading = f"{strand['id']} | {strand['state']} | {_flat(strand['title'])}"
    return f"{heading}\n{strand['summary'].strip()}\nOpen work:{work}"


def words(query: str) -> list[str]:
    """The distinct words a query is searched by, in the order written."""
    return list(dict.fromkeys(re.findall(r"\w+", query.lower())))[:QUERY_WORDS]


def _matches(index, query, depth):
    """(entry id, excerpt) for the entries holding any word of the query, best first.

    Each word is quoted, so nothing a caller writes reaches the index as query syntax.
    """
    match = " OR ".join(f'"{word}"' for word in words(query))
    if not match:
        return []
    return [(row[0], _flat(row[1])) for row in index.execute(MATCH, (match, depth)).fetchall()]


def _hit(entry, excerpt):
    """A search hit: the whole line, or for long text an excerpt that says how much there is to load."""
    size = len(entry.text.encode("utf-8"))
    if size <= WHOLE_BYTES:
        return entry.line
    return f"{entry.head} | {excerpt.strip(' …')} … [{size} bytes in full]"


def _flat(text):
    return " ".join(text.split())
