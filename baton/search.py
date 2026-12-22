"""Find readable messages by id, thread position, author or keyword.

A board post is visible to a current participant who sent or received it,
or to a role with `can_view_all_conversations`. Only the sender and recipient
can see a direct message. Search checks access before applying the limit.
Each post contributes one document to FTS5 regardless of audience size.
Without FTS5 a bounded LIKE scan uses the same access checks.
PostgreSQL has no index and scans too, but matches whole words and ranks them (`baton.database.postgres_search`).

The wiki's search (`baton.wiki.search`) takes its query rules, its limit, the index choice and its snippets from here.
"""

from __future__ import annotations

import json
import math
import re
import struct
from typing import Any

from baton import aliases, board_read, derived, messages
from baton.config import Config
from baton.conversations import utc_iso
from baton.database import Connection, Row, postgres_search
from baton.database.postgres import PostgresConnection
from baton.errors import Forbidden, InvalidRequest, UnknownMessage, UnsupportedKind
from baton.topics.paths import check_topic

MAX_HITS = 50
MAX_TERMS = 8
MAX_QUERY = 200
SNIPPET_CHARS = 160
ARTIFACT_KINDS = (*derived.KINDS, derived.RECENT)
# The first message a version was made from, which a recent window reports as where it starts.
FIRST_INPUT = "(SELECT MIN(i.from_seq) FROM artifact_inputs i WHERE i.version_id = v.id) AS first_input"
# Whether a summary version carries a canonical graph snapshot; the blob itself is never inlined in a label.
HAS_GRAPH = "EXISTS (SELECT 1 FROM graph_snapshots g WHERE g.version_id = v.id) AS has_graph"


def keyword_mode(conn: Connection, index: str = "messages_fts") -> str:
    if isinstance(conn, PostgresConnection):
        return "words"
    return "fts5" if conn.table_exists(index) else "like"


def check_limit(limit: Any) -> None:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_HITS:
        raise InvalidRequest(f"limit must be 1-{MAX_HITS}")


def query_terms(query: Any) -> list[str]:
    # Every word must appear, so a query is refused whole rather than shortened to fit.
    if len(str(query)) > MAX_QUERY:
        raise InvalidRequest(f"a query is at most {MAX_QUERY} characters")
    found = re.findall(r"\w+", str(query))
    if not found:
        raise InvalidRequest("give at least one word to search for")
    if len(found) > MAX_TERMS:
        raise InvalidRequest(f"a query is at most {MAX_TERMS} words, and this one has {len(found)}")
    return found


def readable(config: Config, role: str) -> tuple[str, dict[str, Any]]:
    """The SQL condition, on a `posts m` row, that `role` may read that post; and its parameters."""
    condition, values = board_read.message_condition(config, role)
    if role == "guest":
        # Guests may search retained board copies, but never direct messages,
        # including copies left by an older configuration.
        return f"(m.conversation_id IS NOT NULL AND ({condition}))", values
    return condition, values


# A direct message has one delivery. A board post always has its own position.
_POSITION = "COALESCE(m.conversation_seq, (SELECT seq FROM deliveries d WHERE d.post_id = m.id))"


def get_message(
    conn: Connection,
    config: Config,
    role: str,
    message_id: str | None = None,
    *,
    conversation_id: str | None = None,
    seq: int | None = None,
) -> dict[str, Any]:
    """One message the caller may read. Missing and not permitted give the same refusal."""
    condition, values = readable(config, role)
    if message_id is not None and conversation_id is None and seq is None:
        target = _named("m.id", "message_id", message_id, values)
        label = message_id
    elif message_id is None and conversation_id and type(seq) is int and 1 <= seq < 2**63:
        target = f"{_named('m.conversation_id', 'conversation_id', conversation_id, values)} AND"
        target += " m.conversation_seq = :seq"
        values["seq"] = seq
        label = f"{conversation_id}#{seq}"
    else:
        raise InvalidRequest("supply either message_id or both conversation_id and a positive integer seq")
    # One snapshot for the check and the rendering, so a membership change between them cannot show a post
    # in a state its reader could never have seen.
    with conn.snapshot():
        row = conn.execute(
            f"SELECT m.*, {_POSITION} AS seq FROM posts m WHERE {target} AND {condition}", values
        ).fetchone()
        if row is None:
            raise UnknownMessage(f"there is no message {label} that you can read")
        [shown] = messages.as_page_for(conn, role, [row], config=config)
    return shown


def search(
    conn: Connection,
    config: Config,
    role: str,
    query: str | None = None,
    *,
    username: str | None = None,
    caller_alias_id: str | None = None,
    conversation_id: str | None = None,
    topic: str | None = None,
    kinds: list[str] | None = None,
    limit: int = 20,
    before: str | None = None,
    producer: str | None = None,
    query_vector: list[float] | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Search readable messages by author, by keyword or by both. A whole name can fill unused slots
    with the author's posts. An explicit @name puts them first. Mixed and vector searches use keywords.

    With `query_vector`, ranking stays keyword-first: the same authorized keyword matches, a wider pool of
    them (POOL_FACTOR times the limit of each kind searched), are re-ordered by similarity to the vectors
    producers stored for `model`, by the profile's distance (cosine or inner product); matches without a
    vector follow in keyword order. Nothing the caller can't read is ever a candidate, so none can be lifted
    in or ahead by its vector. Every active profile for `model` must have the query's dimension.

    A message hit that a visible post reviews or corrects carries `referenced_by`, as an exact read does.
    """
    if kinds is None:
        kinds = ["message"]
    if not isinstance(kinds, list) or not kinds or not set(kinds) <= {"message", *ARTIFACT_KINDS}:
        raise UnsupportedKind(f"kinds is a non-empty list from message, {', '.join(ARTIFACT_KINDS)}")
    check_limit(limit)
    if producer is not None and not isinstance(producer, str):
        raise InvalidRequest("producer is a name")
    terms = _message_terms(query, username, kinds, query_vector, model)
    profiles = _query_profiles(conn, config, query_vector, model) if query_vector is not None or model else None
    pool = min(limit * POOL_FACTOR, MAX_HITS * POOL_FACTOR) if profiles else limit
    mode = keyword_mode(conn)
    ranked: list[tuple[Any, dict[str, Any]]] = []
    if "message" in kinds:
        ranked += _find_messages(
            conn,
            config,
            role,
            query if kinds == ["message"] and not profiles else None,
            terms,
            username,
            caller_alias_id,
            mode,
            pool,
            conversation_id,
            topic,
            before,
        )
    wanted = [kind for kind in kinds if kind != "message"]
    if wanted:
        ranked += _artifact_hits(
            conn, config, role, terms, mode, pool, wanted, conversation_id, topic, before, producer
        )
        # Merge the two independently ranked sources only for artifact searches.
        if mode == "like":  # the one scan without a rank
            ranked.sort(key=lambda pair: pair[1]["at"], reverse=True)
        else:
            ranked.sort(key=lambda pair: pair[0])  # lower is better
    hits = [hit for _, hit in ranked]
    if profiles:
        assert query_vector is not None and model is not None  # _query_profiles validates both together.
        hits = _rerank(conn, hits, query_vector, model, profiles)
    hits = hits[:limit]
    # One more query for the page, whatever its size: the latest visible review and correction of each hit.
    found = [hit["message_id"] for hit in hits if not hit["derived"]]
    incoming = messages.references.incoming(conn, role, found, config)
    hits = [
        hit
        if hit["derived"] or hit["message_id"] not in incoming
        else {**hit, "referenced_by": incoming[hit["message_id"]]}
        for hit in hits
    ]
    return {"hits": hits, "keyword_index": mode}


# With a query vector, each kind of keyword match searched (messages, and derived artifacts) is fetched up to this
# many times the limit before the re-rank, so the pool is at most 4x the limit of each: 8x with both.
POOL_FACTOR = 4


def _query_profiles(conn: Connection, config: Config, query_vector: Any, model: Any) -> dict[str, dict]:
    """The active generations that embed with `model`, by id; or a refusal naming what doesn't fit."""
    if not config.search.embeddings:
        raise InvalidRequest("query vectors need [search] embeddings = true")
    if not isinstance(model, str) or not model:
        raise InvalidRequest("a query vector names its model")
    if (
        not isinstance(query_vector, list)
        or not query_vector
        or not all(
            isinstance(x, int | float) and not isinstance(x, bool) and derived.fits_float32(x) for x in query_vector
        )
    ):
        raise InvalidRequest("query_vector is a list of finite numbers that each fit a float32")
    profiles, producers = {}, {}
    for generation, producer, profile in conn.execute(
        "SELECT id, producer, profile FROM generations WHERE active = 1 ORDER BY producer, id"
    ):
        embedding = json.loads(profile).get("embedding")
        if embedding and embedding["model"] == model:
            profiles[generation], producers[generation] = embedding, producer
    if not profiles:
        raise InvalidRequest(f"no active generation embeds with {model}")
    # Activation keeps one signature per model; should a database hold two anyway, refuse rather than score.
    signatures = {json.dumps(derived.signature(embedding), sort_keys=True) for embedding in profiles.values()}
    if len(signatures) > 1:
        held = "; ".join(
            f"{producers[generation]}'s {generation}: {derived.signature(embedding)}"
            for generation, embedding in profiles.items()
        )
        raise InvalidRequest(
            f"{model} has more than one active embedding signature ({held}), so a query vector can't be scored"
        )
    for generation, embedding in profiles.items():
        if embedding["dim"] != len(query_vector):
            raise InvalidRequest(
                f"{producers[generation]}'s active generation {generation} embeds {model} in "
                f"{embedding['dim']} dimensions, and the query has {len(query_vector)}"
            )
    return profiles


def _rerank(
    conn: Connection, hits: list[dict], query_vector: list[float], model: str, profiles: dict[str, dict]
) -> list[dict]:
    """Keyword matches with a vector first, most similar first; then the rest, in keyword order."""
    candidates = [("artifact", hit["version_id"]) if hit["derived"] else ("message", hit["message_id"]) for hit in hits]
    scores = _vector_scores(conn, candidates, query_vector, model, profiles)
    for hit, key in zip(hits, candidates, strict=True):
        hit["similarity"] = scores.get(key)

    def sort_key(hit: dict) -> tuple[bool, float]:
        score = hit["similarity"]
        return (True, 0.0) if score is None else (False, -score)

    # Python's stable sort keeps keyword order for equal scores and for missing vectors.
    return sorted(hits, key=sort_key)


def _vector_scores(
    conn: Connection,
    candidates: list[tuple[str, str]],
    query_vector: list[float],
    model: str,
    profiles: dict[str, dict],
) -> dict[tuple[str, str], float]:
    """Best similarity across allowed generations, reading only the authorized keyword candidates."""
    generation_marks = ", ".join("?" for _ in profiles)
    # Reserve bindings for the generations, item kind and model; each remaining binding holds one item id.
    batch_size = max(1, conn.max_parameters - len(profiles) - 2)
    scores: dict[tuple[str, str], float] = {}
    for item_kind in ("message", "artifact"):
        item_ids = [item_id for kind, item_id in candidates if kind == item_kind]
        for start in range(0, len(item_ids), batch_size):
            batch = item_ids[start : start + batch_size]
            item_marks = ", ".join("?" for _ in batch)
            rows = conn.execute(
                "SELECT item_id, generation, dim, data FROM vectors WHERE item_kind = ? AND model = ?"
                f" AND generation IN ({generation_marks}) AND item_id IN ({item_marks})",
                (item_kind, model, *profiles, *batch),
            )
            for item_id, generation, dim, data in rows:
                vector = list(struct.unpack(f"<{dim}f", data))
                score = _similarity(query_vector, vector, profiles[generation])
                key = (item_kind, item_id)
                previous = scores.get(key)
                if previous is None or score > previous:
                    scores[key] = score
    return scores


def _similarity(a: list[float], b: list[float], embedding: dict) -> float:
    product = sum(x * y for x, y in zip(a, b, strict=True))
    if embedding["distance"] == "inner_product":
        return product
    norms = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return product / norms if norms else 0.0


def _message_terms(
    query: str | None, username: str | None, kinds: list[str], query_vector: list[float] | None, model: str | None
) -> list[str]:
    if username is not None and kinds != ["message"]:
        raise InvalidRequest("username filters messages only")
    if query is not None:
        return query_terms(query)
    if username is None or query_vector is not None or model is not None:
        raise InvalidRequest("give a query, or a username alone for message search")
    return []


def _find_messages(
    conn: Connection,
    config: Config,
    role: str,
    query: str | None,
    terms: list[str],
    username: str | None,
    caller_alias_id: str | None,
    mode: str,
    limit: int,
    conversation_id: str | None,
    topic: str | None,
    before: str | None,
) -> list[tuple[Any, dict]]:
    """An explicit username narrows matches. A plain username also finds posts that never mention it."""
    condition, values = readable(config, role)
    filters, extra = _filters(conversation_id, topic, before)
    condition += filters
    values |= extra
    if username is not None:
        clause, key = _author(conn, config, role, username, caller_alias_id)
        return _message_hits(conn, terms, mode, limit, condition + clause, {**values, "username": key})

    # A guest can claim an ordinary word. Only an explicit @name may displace keyword hits.
    matches = _message_hits(conn, terms, mode, limit, condition, values)
    name = (query or "").strip()
    explicit = name.startswith("@")
    if len(matches) == limit and not explicit:
        return matches
    if not re.fullmatch(r"@?[a-zA-Z0-9-]{1,64}", name) and name.removeprefix("@").lower() not in config.roles:
        return matches
    clause, key = _author(conn, config, role, name, caller_alias_id)
    if key is None:
        return matches
    authored = _message_hits(conn, [], mode, limit, condition + clause, {**values, "username": key})
    first, rest = (authored, matches) if explicit else (matches, authored)
    seen = {hit["message_id"] for _, hit in first}
    return first + [pair for pair in rest if pair[1]["message_id"] not in seen]


def _author(
    conn: Connection,
    config: Config,
    role: str,
    name: str,
    caller_alias_id: str | None,
) -> tuple[str, str | None]:
    if name == "@me":
        if role != "guest":
            return " AND m.sender = :username", role
        if caller_alias_id is None:
            raise Forbidden("searching your own guest posts requires a bound alias")
        return " AND m.alias_id = :username", caller_alias_id
    name = name.removeprefix("@").casefold()
    if name in config.roles and name != "guest":
        return " AND m.sender = :username", name
    row = conn.execute("SELECT id FROM aliases WHERE name = ?", (aliases.normalize(name),)).fetchone()
    return " AND m.alias_id = :username", row["id"] if row else None


def _message_hits(
    conn: Connection,
    terms: list[str],
    mode: str,
    limit: int,
    condition: str,
    values: dict[str, Any],
) -> list[tuple[Any, dict]]:
    indexed = mode == "fts5" and bool(terms)
    values = {**values, "limit": limit}
    if indexed:
        values["match"] = fts_match(terms)
        source = "messages_fts JOIN posts m ON m.post_key = messages_fts.rowid"
        match = "messages_fts MATCH :match"
        result = f"{fts_snippet('messages_fts')} AS snippet, bm25(messages_fts) AS best"
    else:
        joined, match, rank = scan(mode, terms, "m.text", values) if terms else ("", "1 = 1", "0")
        source = f"posts m{joined}"
        result = f"m.text, {rank} AS best"
    rows = conn.execute(
        f"SELECT m.id AS message_id, m.conversation_id, {_POSITION} AS seq, m.sender,"
        f" m.alias_id, m.alias, m.alias_code, m.at, {result} FROM {source}"
        f" WHERE {match} AND {condition} ORDER BY best, m.at DESC, m.post_key DESC LIMIT :limit",
        values,
    ).fetchall()
    return [
        (
            row["best"],
            {
                **messages.attribution(row),
                "message_id": row["message_id"],
                "conversation_id": row["conversation_id"],
                "seq": row["seq"],
                "from_role": row["sender"],
                "at": row["at"],
                "snippet": row["snippet"] if indexed else scanned_snippet(mode, row["text"], terms),
                "derived": False,
            },
        )
        for row in rows
    ]


def _artifact_hits(
    conn: Connection,
    config: Config,
    role: str,
    terms: list[str],
    mode: str,
    limit: int,
    kinds: list[str],
    conversation_id: str | None,
    topic: str | None,
    before: str | None,
    producer: str | None,
) -> list[tuple[Any, dict]]:
    """Artifact versions served to `role`, filtered in SQL before they are ranked or limited."""
    condition, values = served(config, role)
    filters, extra = _artifact_filters(kinds, conversation_id, topic, before, producer)
    values |= {**extra, "limit": limit}
    if mode == "fts5":
        values["match"] = fts_match(terms)
        rows = conn.execute(
            f"WITH matched AS MATERIALIZED (SELECT v.*, c.last_seq, {FIRST_INPUT}, {HAS_GRAPH},"
            f" {fts_snippet('artifacts_fts')}"
            " AS snippet, bm25(artifacts_fts) AS score FROM artifacts_fts"
            " JOIN artifact_versions v ON v.id = artifacts_fts.version_id"
            " JOIN conversations c ON c.id = v.conversation_id"
            f" WHERE artifacts_fts MATCH :match AND {condition}{filters})"
            " SELECT * FROM matched ORDER BY score, created_at DESC, id LIMIT :limit",
            values,
        ).fetchall()
    else:
        joined, match, rank = scan(mode, terms, "v.body", values)
        rows = conn.execute(
            f"SELECT v.*, c.last_seq, {FIRST_INPUT}, {HAS_GRAPH}, {rank} AS score FROM artifact_versions v"
            f" JOIN conversations c ON c.id = v.conversation_id{joined} WHERE {match} AND {condition}{filters}"
            " ORDER BY score, v.created_at DESC, v.id LIMIT :limit",
            values,
        ).fetchall()
    return [
        (
            row["score"],
            {
                **_labels(row),
                "at": row["created_at"],
                "snippet": row["snippet"] if mode == "fts5" else scanned_snippet(mode, row["body"], terms),
            },
        )
        for row in rows
    ]


def read_artifacts(
    conn: Connection, config: Config, role: str, conversation_id: str, producer: str | None = None
) -> dict[str, Any]:
    """A conversation's artifacts that `role` may read: each kind's latest valid version from each producer's
    active generation, if `role` can read every message it was made from. `producer` only filters."""
    if producer is not None and not isinstance(producer, str):
        raise InvalidRequest("producer is a name")
    condition, values = served(config, role)
    filters, extra = _artifact_filters(list(ARTIFACT_KINDS), str(conversation_id), None, None, producer)
    rows = conn.execute(
        f"SELECT v.*, c.last_seq, {FIRST_INPUT}, {HAS_GRAPH} FROM artifact_versions v"
        f" JOIN conversations c ON c.id = v.conversation_id WHERE {condition}{filters}"
        " ORDER BY v.kind, v.producer, v.scope_id, v.id",
        {**values, **extra},
    ).fetchall()
    return {"artifacts": [_artifact(row) for row in rows]}


def served_summaries(
    conn: Connection, config: Config, role: str, conversation_id: str, producer: str | None = None
) -> list[Row]:
    """The summary versions served to `role` for one conversation, with `has_graph`; the body stays in the row."""
    condition, values = served(config, role)
    filters, extra = _artifact_filters(["summary"], str(conversation_id), None, None, producer)
    return conn.execute(
        f"SELECT v.*, c.last_seq, {FIRST_INPUT}, {HAS_GRAPH} FROM artifact_versions v"
        f" JOIN conversations c ON c.id = v.conversation_id WHERE {condition}{filters}"
        " ORDER BY v.producer, v.scope_id, v.id",
        {**values, **extra},
    ).fetchall()


def summary_winner(summaries: list[dict[str, Any]], head: int) -> dict[str, Any] | None:
    """The one summary `read_context` opens: greatest coverage within the head, then a stable label tie-break."""
    candidates = [
        item
        for item in summaries
        if item["kind"] == "summary" and item["body"].strip() and 0 < item["covered_through_seq"] <= head
    ]
    if not candidates:
        return None
    return min(
        candidates,
        key=lambda item: (
            -item["covered_through_seq"],
            item["producer"],
            item["scope_id"],
            item["generation"],
            item["version_id"],
        ),
    )


def served(config: Config, role: str) -> tuple[str, dict[str, Any]]:
    """The SQL condition, on an `artifact_versions v` row, that it is served to `role`; and its parameters.

    Only a kind's latest version, while valid, from its producer's active generation, made from at least one
    message, every one of which `role` can read through `readable`: an artifact never shows what the
    messages it was made from wouldn't.
    """
    condition, values = readable(config, role)
    return (
        "(v.state = 'valid' AND v.generation IN (SELECT id FROM generations WHERE active = 1)"
        " AND v.version = (SELECT MAX(o.version) FROM artifact_versions o WHERE o.producer = v.producer"
        " AND o.scope_id = v.scope_id AND o.generation = v.generation AND o.conversation_id = v.conversation_id"
        " AND o.kind = v.kind)"
        " AND EXISTS (SELECT 1 FROM artifact_inputs i WHERE i.version_id = v.id)"
        " AND NOT EXISTS (SELECT 1 FROM artifact_inputs i WHERE i.version_id = v.id AND"
        " (SELECT COUNT(*) FROM posts m WHERE m.conversation_id = i.conversation_id"
        f" AND m.conversation_seq BETWEEN i.from_seq AND i.to_seq AND {condition})"
        " < i.to_seq - i.from_seq + 1))",
        values,
    )


def _artifact(row: Row) -> dict[str, Any]:
    return {**_labels(row), "body": row["body"], "citations": json.loads(row["citations"])}


def _labels(row: Row) -> dict[str, Any]:
    """What every served artifact says about itself, in reads and in search alike."""
    labels = {
        "version_id": row["id"],
        "conversation_id": row["conversation_id"],
        "kind": row["kind"],
        "producer": row["producer"],
        "scope_id": row["scope_id"],
        "generation": row["generation"],
        "version": row["version"],
        "state": _state(row),
        "covered_through_seq": row["covered_through_seq"],
        "source_revision": row["source_revision"],
        "derived": True,
        "authoritative": False,
    }
    if row["kind"] == derived.RECENT:  # a window over the latest messages, never coverage of the whole
        labels |= {"window": "recent", "from_seq": row["first_input"], "to_seq": row["covered_through_seq"]}
    if row["kind"] == "summary":  # the id read_graph opens; None when this summary carries no graph
        labels["graph_snapshot_id"] = row["id"] if "has_graph" in row.keys() and row["has_graph"] else None
    return labels


def _state(row: Row) -> str:
    return "behind" if row["covered_through_seq"] < row["last_seq"] else "valid"


def _artifact_filters(
    kinds: list[str], conversation_id: str | None, topic: str | None, before: str | None, producer: str | None
) -> tuple[str, dict[str, Any]]:
    values: dict[str, Any] = {f"kind{index}": kind for index, kind in enumerate(kinds)}
    sql = f" AND v.kind IN ({', '.join(f':kind{index}' for index in range(len(kinds)))})"
    if conversation_id is not None:
        sql += f" AND {_named('v.conversation_id', 'conversation_id', str(conversation_id), values)}"
    topic_sql, topic_values = _topic_filter("v", topic)
    sql += topic_sql
    values.update(topic_values)
    if before is not None:
        sql += " AND v.created_at < :before"
        values["before"] = utc_iso(before, "before")
    if producer is not None:
        sql += f" AND {_named('v.producer', 'producer', producer, values)}"
    return sql, values


def _named(column: str, key: str, value: str, values: dict[str, Any]) -> str:
    """The condition that `column` is the name or id a caller gave. None stored holds NUL, and PostgreSQL refuses it
    even as a parameter, so such a one matches nothing on either backend."""
    if "\0" in value:
        return "1 = 0"
    values[key] = value
    return f"{column} = :{key}"


def scan(mode: str, terms: list[str], column: str, values: dict[str, Any]) -> tuple[str, str, str]:
    """For a search without an index: what to join, the condition that `column` holds every term, and the rank."""
    if mode == "words":
        return postgres_search.matching(terms, column, values)
    return "", like_all(terms, column, values), "0"


def scanned_snippet(mode: str, text: str, terms: list[str]) -> str:
    return postgres_search.excerpt(text, terms) if mode == "words" and terms else snippet(text, terms)


def fts_match(terms: list[str]) -> str:
    return " ".join('"' + term.replace('"', '""') + '"' for term in terms)


def fts_snippet(index: str) -> str:
    return f"snippet({index}, 0, '[', ']', '…', 12)"


def like_all(terms: list[str], column: str, values: dict[str, Any]) -> str:
    likes = []
    for index, term in enumerate(terms):
        values[f"term{index}"] = "%" + re.sub(r"([\\%_])", r"\\\1", term) + "%"
        likes.append(f"{column} LIKE :term{index} ESCAPE '\\'")
    return " AND ".join(likes)


def _filters(conversation_id: str | None, topic: str | None, before: str | None) -> tuple[str, dict[str, Any]]:
    sql, values = "", {}
    if conversation_id is not None:
        sql += f" AND {_named('m.conversation_id', 'conversation_id', str(conversation_id), values)}"
    topic_sql, topic_values = _topic_filter("m", topic)
    sql += topic_sql
    values.update(topic_values)
    if before is not None:
        sql += " AND m.at < :before"
        values["before"] = utc_iso(before, "before")
    return sql, values


def _topic_filter(alias: str, topic: str | None) -> tuple[str, dict[str, Any]]:
    if topic is None:
        return "", {}
    checked = check_topic(topic)
    return (
        f" AND {alias}.conversation_id IN (SELECT id FROM conversations WHERE topic = :topic"
        " OR topic LIKE :topic || '/%')",
        {"topic": checked},
    )


def snippet(text: str, terms: list[str]) -> str:
    lowered = text.lower()
    found = min((lowered.find(term.lower()) for term in terms if term.lower() in lowered), default=0)
    start = max(0, found - SNIPPET_CHARS // 3)
    end = start + SNIPPET_CHARS
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")
