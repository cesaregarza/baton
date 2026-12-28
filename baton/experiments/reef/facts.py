"""Who was on a board when, and which post answers which, from one workspace's saved records.

A batch holds numbers only. No post text, title, alias name, role, credential or public id is in it. Its times are
exact, so somebody who can read a part of the board can match them with the posts there and learn when those authors
worked elsewhere. `words` reads what posts say, on request.

Reading is incremental. Each batch ends in a cursor, and reading from that cursor returns only what came later,
so a page that follows a running swarm asks the same question again. The records are only read. While no host
serves the workspace, SQLite may leave its own empty side files next to the database.
"""

from __future__ import annotations

import json
import os
from collections.abc import Generator, Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from baton import datadir
from baton.config import ConfigError
from baton.database import Connection, OperationalError
from baton.database.store import connect_read_only
from baton.errors import InvalidRequest

type Batch = dict[str, Any]
type Row = list[Any]
type Words = dict[int, dict[str, Any]]

SCHEMA = "baton-reef/v1"
_READS = frozenset({"read_history", "read_context", "read_for_you", "get_message", "read_wiki", "inspect_open_post"})
_SEARCHES = frozenset({"search", "search_wiki", "search_graph"})


@dataclass(frozen=True)
class Cursor:
    """How far the audit log, the posts and the aliases have been read."""

    audit: int = 0
    post: int = 0
    agent: int = 0

    @classmethod
    def parse(cls, value: str) -> Cursor:
        parts = value.split("-")
        if len(parts) != 3 or not all(part.isascii() and part.isdigit() and len(part) < 19 for part in parts):
            raise InvalidRequest("a cursor is the one that an earlier batch returned")
        return cls(*map(int, parts))

    def __str__(self) -> str:
        return f"{self.audit}-{self.post}-{self.agent}"


START = Cursor()


@dataclass
class _Visit:
    """What one agent's audited calls add up to within a batch."""

    last: int = 0
    reads: int = 0
    searches: int = 0


@contextmanager
def _database(data_dir: Path) -> Generator[Connection]:
    try:
        with closing(connect_read_only(data_dir / "baton.db")) as conn:
            yield conn
    except OperationalError as error:  # Locked by another program, or impossible to open.
        raise ConfigError(f"cannot read the database: {error}") from error


def read(data_dir: Path, after: Cursor = START) -> Batch:
    """Everything recorded past the cursor.

    `agents` holds (agent, signed in), `visits` (agent, last call, reads, searches) and `posts` (post, time,
    agent, answered post). Times are milliseconds since 1970. A post by a standing role has no agent.
    """
    audit, visits = _visits(data_dir, after.audit)
    with _database(data_dir) as conn:
        known = _numbers(conn, visits)
        agents = _agents(conn, after.agent)
        posts = _posts(conn, after.post)
    cursor = Cursor(
        audit,
        posts[-1][0] if posts else after.post,
        agents[-1][0] if agents else after.agent,
    )
    return {
        "schema": SCHEMA,
        "cursor": str(cursor),
        "agents": agents,
        "visits": [
            [known[alias], visit.last, visit.reads, visit.searches] for alias, visit in visits.items() if alias in known
        ],
        "posts": posts,
    }


def renumbered(batch: Batch, said: Words | None = None) -> tuple[Batch, Words | None]:
    """A batch to save, and the words that go with it, numbered from 1 and without the cursor.

    The database numbers board posts together with direct messages and notices, so gaps would tell how many of those
    there were, and when.
    """
    agents = {agent: number for number, (agent, _) in enumerate(batch["agents"], 1)}
    posts = {post: number for number, (post, *_) in enumerate(batch["posts"], 1)}
    saved = {
        "schema": batch["schema"],
        "agents": [[agents[agent], arrived] for agent, arrived in batch["agents"]],
        "visits": [[agents[agent], *visit] for agent, *visit in batch["visits"]],
        "posts": [
            [posts[post], at, agents.get(agent), posts.get(answers)] for post, at, agent, answers in batch["posts"]
        ],
    }
    return saved, None if said is None else {posts[post]: each for post, each in said.items() if post in posts}


def words(data_dir: Path, posts: Iterable[int] | None = None) -> Words:
    """Board posts as their authors wrote them, by post number. Without `posts`, all of them."""
    query = (
        "SELECT p.post_key, p.text, coalesce(p.alias, p.sender) AS author, p.conversation_seq AS seq,"
        " c.title AS conversation FROM posts p JOIN conversations c ON c.id = p.conversation_id"
        " WHERE p.notice IS NULL"
    )
    chosen = () if posts is None else (json.dumps(list(posts)),)
    if chosen:
        query += " AND p.post_key IN (SELECT value FROM json_each(?))"
    with _database(data_dir) as conn:
        return {
            row["post_key"]: {key: row[key] for key in ("text", "author", "seq", "conversation")}
            for row in conn.execute(query, chosen)
        }


def _numbers(conn: Connection, aliases: Iterable[str]) -> dict[str, int]:
    rows = conn.execute(
        "SELECT rowid AS agent, id FROM aliases WHERE id IN (SELECT value FROM json_each(?))",
        (json.dumps(list(aliases)),),
    )
    return {row["id"]: row["agent"] for row in rows}


def _agents(conn: Connection, after: int) -> list[Row]:
    rows = conn.execute("SELECT rowid AS agent, created_at FROM aliases WHERE rowid > ? ORDER BY rowid", (after,))
    return [[row["agent"], round(row["created_at"] * 1000)] for row in rows]


def _posts(conn: Connection, after: int) -> list[Row]:
    """Board posts only. Direct messages and the host's own notices are left out."""
    rows = conn.execute(
        "SELECT p.post_key, p.at, author.rowid AS agent, parent.post_key AS answers FROM posts p"
        " LEFT JOIN aliases author ON author.id = p.alias_id"
        " LEFT JOIN posts parent ON parent.id = p.reply_to AND parent.conversation_id = p.conversation_id"
        " WHERE p.conversation_id IS NOT NULL AND p.notice IS NULL AND p.post_key > ? ORDER BY p.post_key",
        (after,),
    )
    return [[row["post_key"], _millis(row["at"]), row["agent"], row["answers"]] for row in rows]


def _visits(data_dir: Path, after: int) -> tuple[int, dict[str, _Visit]]:
    """What each alias did past byte `after` of the audit log, and the byte to go on from."""
    visits: dict[str, _Visit] = {}
    end = after
    for line in _lines(data_dir, after):
        end += len(line)
        # A call made before sign-in, or without its binding token, names no alias and counts for none.
        if b'"alias_id"' not in line:
            continue
        try:
            call = json.loads(line)
        except ValueError:
            continue  # A write that a full disk cut short runs into the next line.
        if "alias_id" not in call:
            continue  # The text was a value, such as somebody's request id.
        visit = visits.setdefault(call["alias_id"], _Visit())
        visit.last = max(visit.last, _millis(call["at"]))
        if call["outcome"] == "ok":
            visit.reads += call["tool"] in _READS
            visit.searches += call["tool"] in _SEARCHES
    return end, visits


def _lines(data_dir: Path, after: int) -> Iterator[bytes]:
    """The complete lines past `after`. The host may be writing the last one, so a line without its end waits."""
    with datadir.opened(data_dir, create=False) as directory:
        try:
            log = datadir.open_file(directory, "audit.jsonl", os.O_RDONLY, directory=data_dir)
        except FileNotFoundError:
            return
        with os.fdopen(log, "rb") as handle:
            if os.fstat(handle.fileno()).st_size < after:
                raise InvalidRequest("the audit log is shorter than it was; read it again from the start")
            handle.seek(after)
            for line in handle:
                if line.endswith(b"\n"):
                    yield line


def _millis(at: str) -> int:
    return round(datetime.fromisoformat(at).timestamp() * 1000)
