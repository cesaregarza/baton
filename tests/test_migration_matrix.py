"""Every upgrade path onto the current schema, from each older version baton says it can climb from.

The historical steps add columns and tables, including the shared secretary summary archive at version 21;
one of the older steps backfills `author_kind`. A database several versions behind has to pick up every step,
in order, not just the one matching its own version. Each fixture is the schema that version really created,
generated from the head that created it, not hand-edited.

From the version that introduced `author_kind` the column already holds values, a person's own message
among them, so these also pin that an upgrade never relabels one as an agent's.
"""

from __future__ import annotations

import json
import os
import sqlite3
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from test_conversations import group_config
from test_messages import rid
from test_wiki_search import schema_of
from topic_backing import back_topics

from baton import conversations, events, messages, wakes
from baton.config import Config, ConfigError
from baton.conversations import delivery
from baton.database import store
from baton.database.store import MIGRATES_FROM, SCHEMA_VERSION, SchemaMismatch, connect
from baton.errors import BatonError

FIXTURES = Path(__file__).parent / "fixtures"
# Every older schema there is a real fixture for. Deliberately not read off MIGRATES_FROM: a version
# missing from that list is the failure this is here to catch, not a case to stop generating.
FIXTURE_VERSIONS = tuple(sorted(int(path.stem.removeprefix("schema_v")) for path in FIXTURES.glob("schema_v*.sql")))
CONVERSATION = "conv_carried"
GROUP = ("orchestrator", "reviewer", "assistant")
# The columns each version added, which every older database must end up with.
ADDED = ("reply_to", "attention", "needs_decision", "author_kind")


def old_database(config: Config, version: int, request_id: str) -> None:
    """A database as `version` left it: a direct message with its retry identity, and from 3 on a
    conversation with one fanned-out message and one host notice."""
    config.data_dir.mkdir(mode=0o700)
    raw = sqlite3.connect(config.db_path)
    raw.executescript((FIXTURES / f"schema_v{version}.sql").read_text())
    if version >= 26:
        # From 26 `messages` is a view over one post and its deliveries. These connection-only triggers store
        # the same rows the older versions get, so every version below carries identical data.
        raw.executescript(
            "CREATE TEMP TRIGGER legacy_insert INSTEAD OF INSERT ON messages BEGIN"
            " INSERT OR IGNORE INTO posts (id, job_id, conversation_id, conversation_seq, sender, author_kind,"
            " text, notice, needs_decision, at) VALUES (NEW.id, NEW.job_id, NEW.conversation_id,"
            " NEW.conversation_seq, NEW.sender, NEW.author_kind, NEW.text, NEW.notice,"
            " COALESCE(NEW.needs_decision, 0), NEW.at);"
            " INSERT INTO deliveries (post_id, recipient, seq) VALUES (NEW.id, NEW.recipient, NEW.seq); END;"
            "CREATE TEMP TRIGGER legacy_update INSTEAD OF UPDATE OF author_kind ON messages BEGIN"
            " UPDATE posts SET author_kind = NEW.author_kind WHERE id = NEW.id; END;"
        )
    stamp = events.now()
    digest = events.request_digest(
        "send", {"sender": "reviewer", "recipient": "assistant", "text": "direct", "job_id": None}
    )
    with raw:
        raw.execute("INSERT INTO mailboxes (recipient, last_seq, read_seq) VALUES ('assistant', 1, 0)")
        raw.execute(
            "INSERT INTO messages (id, job_id, sender, recipient, seq, text, at)"
            " VALUES ('msg_direct', NULL, 'reviewer', 'assistant', 1, 'direct', ?)",
            (stamp,),
        )
        raw.execute(
            "INSERT INTO message_requests (request_id, request_digest, message_id, seq, created_at)"
            " VALUES (?, ?, 'msg_direct', 1, ?)",
            (request_id, digest, stamp),
        )
        raw.execute(
            "INSERT INTO events (job_id, seq, at, actor, audience, kind, summary, data)"
            " VALUES (NULL, 1, ?, 'reviewer', 'assistant', 'message', 'a message', ?)",
            (stamp, json.dumps({"message_id": "msg_direct", "seq": 1})),
        )
        if version >= 3:
            raw.execute(
                "INSERT INTO conversations (id, request_id, request_digest, title, created_by,"
                " created_at, last_seq) VALUES (?, 'conv-request', 'conv-digest', 'Carried over',"
                " 'orchestrator', ?, 2)",
                (CONVERSATION, stamp),
            )
            raw.executemany(
                "INSERT INTO participants (conversation_id, role, added_at) VALUES (?, ?, ?)",
                [(CONVERSATION, role, stamp) for role in GROUP],
            )
            if version >= 27:
                # From 27 a participant reads by membership. These open after the two posts below, where the
                # upgrade to 27 opens them, so every version carries the same thread.
                raw.executemany(
                    "INSERT INTO memberships (conversation_id, role, from_seq) VALUES (?, ?, 3)",
                    [(CONVERSATION, role) for role in GROUP],
                )
            # One message a role sent, and one notice the host sent, which has no author at all.
            for recipient, seq in (("reviewer", 1), ("assistant", 2)):
                raw.execute(
                    "INSERT INTO messages (id, job_id, conversation_id, conversation_seq, sender,"
                    " recipient, seq, text, at) VALUES ('msg_group', NULL, ?, 1, 'orchestrator', ?, ?,"
                    " 'in the group', ?)",
                    (CONVERSATION, recipient, seq, stamp),
                )
            for recipient, seq in (("orchestrator", 1), ("reviewer", 2), ("assistant", 3)):
                raw.execute(
                    "INSERT INTO messages (id, job_id, conversation_id, conversation_seq, sender,"
                    " recipient, seq, text, notice, at) VALUES ('msg_notice', NULL, ?, 2, NULL, ?, ?,"
                    " 'orchestrator added assistant', ?, ?)",
                    (
                        CONVERSATION,
                        recipient,
                        seq,
                        json.dumps({"event": "participant_added", "participant": "assistant", "by": "orchestrator"}),
                        stamp,
                    ),
                )
            raw.execute("UPDATE mailboxes SET last_seq = 3 WHERE recipient = 'assistant'")
            for recipient, last in (("orchestrator", 1), ("reviewer", 2)):
                raw.execute("INSERT INTO mailboxes (recipient, last_seq, read_seq) VALUES (?, ?, 0)", (recipient, last))
        if version >= 5:
            # `author_kind` exists from this version, so a real database of it already holds values, a
            # person's own message among them. The backfill comes last so it covers every row above, and
            # the person's message goes to a mailbox nothing else here uses.
            raw.execute("UPDATE messages SET author_kind = 'agent' WHERE sender IS NOT NULL")
            raw.execute("INSERT INTO mailboxes (recipient, last_seq, read_seq) VALUES ('outsider', 1, 0)")
            raw.execute(
                "INSERT INTO messages (id, job_id, sender, author_kind, recipient, seq, text, at)"
                " VALUES ('msg_human', NULL, 'orchestrator', 'human', 'outsider', 1,"
                " 'from the person', ?)",
                (stamp,),
            )
    raw.close()
    os.chmod(config.db_path, 0o600)


def rows(db: sqlite3.Connection) -> list[tuple[Any, ...]]:
    return [
        tuple(row)
        for row in db.execute(
            "SELECT id, recipient, seq, text, sender, author_kind FROM messages ORDER BY recipient, seq"
        )
    ]


@pytest.mark.parametrize("version", FIXTURE_VERSIONS)
def test_every_older_schema_there_is_a_fixture_for_reaches_the_current_one_whole(tmp_path: Path, version: int) -> None:
    config = group_config(tmp_path)
    request_id = rid(f"from-v{version}")
    old_database(config, version, request_id)
    before = sqlite3.connect(config.db_path)
    carried = rows(before) if version >= 5 else None
    before.close()

    db = connect(config.db_path)
    assert db.execute("SELECT version FROM schema_version").fetchone()[0] == SCHEMA_VERSION
    tables = {row["name"] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    for step, names in WHOLE_TABLES.items():
        assert names <= tables, f"step {step} left out {sorted(names - tables)}"
    assert "holders" in {row["name"] for row in db.execute("PRAGMA table_info(seat_requests)")}
    if version < 17:  # v17 carries real grant rows, unlike older fixture schemas
        for name in ("topic_grants", "topic_grant_events"):
            assert db.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0] == 0, name
    for name in ("reference_docs", "reference_revisions"):
        assert db.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0] == 0, name
    columns = {row["name"] for row in db.execute("PRAGMA table_info(messages)")}
    assert set(ADDED) <= columns, f"version {version} did not pick up every step: missing {set(ADDED) - columns}"
    assert "topic" in {row["name"] for row in db.execute("PRAGMA table_info(conversations)")}
    # Every topic the old database held, if any, now has its own non-empty id.
    assert "id" in {row["name"] for row in db.execute("PRAGMA table_info(topics)")}, "topics has no id column"
    topic_ids = [row["id"] for row in db.execute("SELECT id FROM topics")]
    assert all(isinstance(one, str) and one for one in topic_ids), f"an empty or missing topic id in {topic_ids}"
    assert len(set(topic_ids)) == len(topic_ids), f"two topics share an id: {topic_ids}"
    summaries = {row["name"] for row in db.execute("PRAGMA table_info(secretary_summaries)")}
    assert summaries == {"cursor", "secretary_id", "principal", "decision_id", "result", "created_at"}
    # Schema 23's attachment table arrives empty: no existing summary version gains a graph by upgrade.
    assert db.execute("SELECT COUNT(*) FROM graph_snapshots").fetchone()[0] == 0
    assert "snapshot" in {row["name"] for row in db.execute("PRAGMA table_info(graph_snapshots)")}
    indexes = {row["name"] for row in db.execute("PRAGMA index_list(secretary_summaries)")}
    assert "secretary_summaries_by_principal" in indexes, f"version {version} did not gain the summaries index"

    # Every row is still there, and every message a role sent now reads as an agent's.
    kinds = {
        (row["sender"] is None, row["author_kind"]) for row in db.execute("SELECT sender, author_kind FROM messages")
    }
    expected = {(False, "agent")}
    if version >= 3:
        expected.add((True, None))  # a host notice has no author at all
    if version >= 5:
        expected.add((False, "human"))  # and a person's own message is still the person's
    assert kinds == expected, kinds
    if version >= 5:
        assert db.execute("SELECT author_kind FROM messages WHERE id = 'msg_human'").fetchone()[0] == "human", (
            "an upgrade relabelled a person's message as an agent's"
        )
    if carried is not None:
        assert rows(db) == carried

    # The retry identity still replays, so an upgrade admits no stale retry twice.
    replay = messages.send(db, sender="reviewer", recipient="assistant", text="direct", request_id=request_id)
    assert (replay["created"], replay["message_id"], replay["seq"]) == (False, "msg_direct", 1)

    if version >= 3:  # a carried-over conversation takes a reply straight away, numbered on from before
        answer = conversations.send(
            db,
            config,
            sender="reviewer",
            conversation_id=CONVERSATION,
            text="answering",
            reply_to="msg_group",
            attention=["orchestrator", "assistant"],
            needs_decision=True,
        )
        [shown] = [
            m for m in conversations.history(db, "assistant", CONVERSATION)["messages"] if m["text"] == "answering"
        ]
        assert shown["seq"] == 3 and shown["reply_to"] == {"message_id": "msg_group", "seq": 1}
        assert (shown["attention"], shown["needs_decision"], shown["author_kind"]) == (
            ["orchestrator", "assistant"],
            True,
            "agent",
        )
        assert answer["seqs"] == {"orchestrator": 2, "assistant": 4}  # each mailbox numbered on from before
        # Every carried-over participant's membership opens after the posts it had, which its deliveries still
        # prove; a post naming nobody reaches no agent's mailbox and is still in each one's history.
        carried_over = db.execute("SELECT * FROM memberships WHERE conversation_id = ?", (CONVERSATION,))
        assert sorted(tuple(row) for row in carried_over) == [(CONVERSATION, role, 3, None) for role in sorted(GROUP)]
        quiet = conversations.send(db, config, sender="reviewer", conversation_id=CONVERSATION, text="routine")
        assert quiet["seqs"] == {}
        assert conversations.history(db, "assistant", CONVERSATION)["messages"][-1]["text"] == "routine"
        # It has no topic yet, and can be given one straight away once the topic exists.
        [listed] = conversations.list_for(db, "reviewer")
        assert listed["conversation_id"] == CONVERSATION
        assert (listed["title"], listed["topic"]) == ("Carried over", None)
        back_topics(db, "project/carried")
        filed = conversations.set_topic(db, config, CONVERSATION, "project/carried", actor="orchestrator")
        assert filed["topic"] == "project/carried"
        # Schema 28 tracks nothing by upgrade: no carried-over post or reply is open or resolved, an old post
        # cannot be resolved after the fact, and the thread takes a tracked post straight away.
        assert db.execute("SELECT COUNT(*) FROM post_resolutions").fetchone()[0] == 0
        kept = conversations.history(db, "reviewer", CONVERSATION)["messages"]
        assert len(kept) >= 3 and not any("resolution" in message for message in kept)
        assert messages.list_open(db, config, "reviewer")["posts"] == []
        with pytest.raises(BatonError, match="resolution=resolve applies only"):
            conversations.send(
                db,
                config,
                sender="reviewer",
                conversation_id=CONVERSATION,
                text="settling an old post",
                reply_to="msg_group",
                resolution="resolve",
            )
        opened = conversations.send(
            db, config, sender="reviewer", conversation_id=CONVERSATION, text="left open", resolution="open"
        )
        [listed] = messages.list_open(db, config, "assistant")["posts"]
        assert (listed["message_id"], listed["resolution"]) == (opened["message_id"], {"state": "open"})
        # Schema 29 links nothing by upgrade: no carried-over post or reply gains a reference, whatever it
        # answers, and the thread takes an explicit one to an old post straight away.
        assert db.execute("SELECT COUNT(*) FROM post_references").fetchone()[0] == 0
        kept = conversations.history(db, "reviewer", CONVERSATION)["messages"]
        assert not any("references" in message for message in kept)
        assert messages.list_references(db, config, "reviewer", "msg_group")["references"] == []
        review = conversations.send(
            db,
            config,
            sender="reviewer",
            conversation_id=CONVERSATION,
            text="checked the old post",
            references=[{"kind": "review", "message_id": "msg_group"}],
        )
        [found] = messages.list_references(db, config, "assistant", "msg_group")["references"]
        assert (found["kind"], found["message_id"]) == ("review", review["message_id"])
    # Schema 31 observes nothing by upgrade: no carried-over read becomes an inspection, and the database
    # says when it began to keep them.
    assert db.execute("SELECT COUNT(*) FROM post_inspections").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM post_closes").fetchone()[0] == 0  # and no close gains a clock reading
    assert db.execute("SELECT value FROM log_meta WHERE key = 'inspections_since'").fetchone()[0]
    assert "posts_by_parent" in {row["name"] for row in db.execute("PRAGMA index_list(posts)")}
    db.close()
    connect(config.db_path).close()  # a second open changes nothing


@pytest.mark.parametrize("version", [1, SCHEMA_VERSION + 1, SCHEMA_VERSION + 2])
def test_every_other_version_is_still_refused_before_anything_changes(tmp_path: Path, version: int) -> None:
    config = group_config(tmp_path)
    config.data_dir.mkdir(mode=0o700)
    raw = sqlite3.connect(config.db_path)
    raw.executescript(
        f"CREATE TABLE schema_version (version INTEGER NOT NULL); INSERT INTO schema_version VALUES ({version});"
    )
    raw.close()
    os.chmod(config.db_path, 0o600)
    with pytest.raises(SchemaMismatch, match=f"version {version}"):
        connect(config.db_path)
    raw = sqlite3.connect(config.db_path)
    assert [row[0] for row in raw.execute("SELECT name FROM sqlite_master")] == ["schema_version"]
    assert raw.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    raw.close()


def test_the_upgrade_steps_cover_every_version_there_is_a_fixture_for() -> None:
    """The shape itself, so a later bump cannot leave a version behind without a test saying so.

    A version baton accepts but has no step above it migrates silently and arrives missing columns; a
    version with a fixture but absent from MIGRATES_FROM is refused outright instead of upgraded.
    """
    assert set(MIGRATES_FROM) == set(FIXTURE_VERSIONS), (
        f"baton migrates from {sorted(MIGRATES_FROM)} but there are fixtures for {list(FIXTURE_VERSIONS)}"
    )
    assert set(MIGRATES_FROM) == set(range(min(MIGRATES_FROM), SCHEMA_VERSION)), (
        "MIGRATES_FROM skips a version between the oldest it accepts and the current one"
    )
    assert store._STEPS, "no upgrade steps are declared"
    assert max(store._STEPS) == SCHEMA_VERSION, "the newest step is not the current version"
    assert min(FIXTURE_VERSIONS) < min(store._STEPS), "nothing climbs from the oldest version baton accepts"
    assert {step: set(names) for step, names in store._ADDED_TABLES.items()} == WHOLE_TABLES


def test_upgrade_preserves_distinct_delivery_times_and_one_searchable_post(tmp_path: Path) -> None:
    config = group_config(tmp_path)
    old_database(config, 25, rid("different-times"))
    later = "2099-01-01T00:00:00+00:00"
    with sqlite3.connect(config.db_path) as raw:
        raw.execute("UPDATE messages SET at = ? WHERE id = 'msg_group' AND recipient = 'reviewer'", (later,))
        before = raw.execute("SELECT id, recipient, seq, at FROM messages ORDER BY recipient, seq").fetchall()
    with connect(config.db_path) as db:
        assert [
            tuple(r) for r in db.execute("SELECT id, recipient, seq, at FROM messages ORDER BY recipient, seq")
        ] == before
        assert db.execute("SELECT at FROM posts WHERE id='msg_group'").one()[0] == min(
            r[3] for r in before if r[0] == "msg_group"
        )
        assert db.execute("SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH 'group'").one()[0] == 1
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        plan = db.execute("EXPLAIN QUERY PLAN SELECT text FROM posts WHERE id = 'msg_group'").one()[3]
        assert "SEARCH" in plan, plan


def test_schema_27_opens_every_membership_at_the_next_seq_and_keeps_what_each_read(tmp_path: Path) -> None:
    """Every clock ties, as a frozen clock leaves them. `outsider` joined at 3, left after it and came back for 5,
    so on 26 it reads only what reached it. The upgrade opens every membership after the last post and widens
    nothing: older posts stay proven by their deliveries and authorship alone, and none reads as a gap."""
    config = group_config(tmp_path)
    old_database(config, 26, rid("memberships"))
    with sqlite3.connect(config.db_path) as raw:
        (created,) = raw.execute("SELECT created_at FROM conversations WHERE id = ?", (CONVERSATION,)).fetchone()
        raw.execute(
            "INSERT INTO participants (conversation_id, role, added_at) VALUES (?, 'outsider', ?)",
            (CONVERSATION, created),
        )
        posts = ((3, "with outsider"), (4, "while outsider was away"), (5, "after outsider came back"))
        for seq, text in posts:
            raw.execute(
                "INSERT INTO posts (id, conversation_id, conversation_seq, sender, author_kind, text, at)"
                " VALUES (?, ?, ?, 'orchestrator', 'agent', ?, ?)",
                (f"msg_{seq}", CONVERSATION, seq, text, created),
            )
        copies = [("msg_3", "reviewer", 3), ("msg_4", "reviewer", 4), ("msg_5", "reviewer", 5)]
        copies += [("msg_3", "assistant", 4), ("msg_4", "assistant", 5), ("msg_5", "assistant", 6)]
        copies += [("msg_3", "outsider", 2), ("msg_5", "outsider", 3)]
        raw.executemany("INSERT INTO deliveries (post_id, recipient, seq) VALUES (?, ?, ?)", copies)
        for recipient, last, read in (("reviewer", 5, 1), ("assistant", 6, 2), ("outsider", 3, 0)):
            raw.execute("UPDATE mailboxes SET last_seq = ?, read_seq = ? WHERE recipient = ?", (last, read, recipient))
        raw.execute("UPDATE conversations SET last_seq = 5")
        positions = raw.execute("SELECT * FROM mailboxes ORDER BY recipient").fetchall()
        delivered = raw.execute("SELECT * FROM deliveries ORDER BY recipient, seq").fetchall()

    def seqs(db: Any, role: str) -> list[int]:
        return [m["seq"] for m in conversations.history(db, role, CONVERSATION)["messages"]]

    with connect(config.db_path) as db:
        assert sorted(
            (row["role"], row["from_seq"], row["through_seq"]) for row in db.execute("SELECT * FROM memberships")
        ) == [(role, 6, None) for role in ("assistant", "orchestrator", "outsider", "reviewer")]
        assert [tuple(row) for row in db.execute("SELECT * FROM mailboxes ORDER BY recipient")] == positions
        assert [tuple(row) for row in db.execute("SELECT * FROM deliveries ORDER BY recipient, seq")] == delivered
        assert seqs(db, "outsider") == [3, 5]
        assert (seqs(db, "reviewer"), seqs(db, "orchestrator")) == ([1, 2, 3, 4, 5], [1, 2, 3, 4, 5])
        conversations.send(db, config, sender="orchestrator", conversation_id=CONVERSATION, text="after the upgrade")
        assert seqs(db, "outsider") == [3, 5, 6]
        assert conversations.history(db, "outsider", CONVERSATION)["retention_gaps"] == []


@pytest.mark.parametrize(
    ("change", "bad_id"),
    [
        ("SET text='different' WHERE recipient='reviewer' AND id='msg_group'", "msg_group"),
        ("SET conversation_seq=NULL WHERE id='msg_group'", "msg_group"),
        ("SET conversation_seq=1 WHERE id='msg_notice'", "msg_group"),
        ("SET id='msg_direct' WHERE id='msg_human'", "msg_direct"),
        ("SET job_id='missing_job' WHERE id='msg_direct'", "msg_direct"),
        ("SET recipient='reviewer', seq=8 WHERE id='msg_group' AND recipient='assistant'", "msg_group"),
    ],
)
def test_conflicting_legacy_copies_refuse_the_whole_upgrade(tmp_path: Path, change: str, bad_id: str) -> None:
    config = group_config(tmp_path)
    old_database(config, 25, rid("conflict"))
    with sqlite3.connect(config.db_path) as raw:
        assert raw.execute(f"UPDATE messages {change}").rowcount > 0
        before = rows(raw)
    with pytest.raises(ConfigError, match="cannot upgrade Baton") as refused:
        connect(config.db_path)
    assert bad_id in str(refused.value)
    assert "different" not in str(refused.value)
    with sqlite3.connect(config.db_path) as raw:
        assert raw.execute("SELECT version FROM schema_version").fetchone() == (25,)
        assert rows(raw) == before
        assert not raw.execute("SELECT 1 FROM sqlite_master WHERE name IN ('posts','deliveries')").fetchone()


def traced_connect(statements: list[str], path: Path) -> Any:
    """`connect`, recording every statement the connection runs as SQLite expands it."""
    conn = connect(path)
    conn.set_trace_callback(statements.append)
    return conn


def test_schema_25_lets_the_hourly_rate_count_and_pending_wake_poll_seek(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A v24 database gains the two partial indexes a fresh one declares, and the production queries use them.

    Both statements are captured as the code runs them, so a rewrite that stops the planner seeking fails here.
    """
    configs = {}
    for name in ("old", "fresh"):
        (tmp_path / name).mkdir(mode=0o700)
        configs[name] = group_config(tmp_path / name)
        configs[name].data_dir.mkdir(mode=0o700)
    raw = sqlite3.connect(configs["old"].db_path)
    raw.executescript((FIXTURES / "schema_v24.sql").read_text())
    raw.close()
    configs["old"].db_path.chmod(0o600)

    for name, config in configs.items():
        statements: list[str] = []
        monkeypatch.setattr(wakes, "connect", partial(traced_connect, statements))
        assert wakes.Dispatcher(config).pass_once() == 0  # the first open upgrades or creates the schema
        db = traced_connect(statements, config.db_path)
        try:
            assert db.execute("SELECT version FROM schema_version").fetchone()[0] == SCHEMA_VERSION >= 25
            assert delivery._sent_within_window(db, CONVERSATION) == 0
            for table, index in (("posts", "posts_rate_window"), ("wakes", "pending_wake_deadline")):
                is_partial = {row["name"]: row["partial"] for row in db.execute(f"PRAGMA index_list({table})")}
                assert is_partial.get(index) == 1, f"{name} database has no partial {index}"
            for prefix, index in (
                ("SELECT COUNT(*) FROM posts", "posts_rate_window"),
                ("SELECT role, key FROM wakes WHERE status = 'pending'", "pending_wake_deadline"),
            ):
                [sql] = [statement for statement in statements if statement.startswith(prefix)]
                plan = " ".join(row[3] for row in db.execute("EXPLAIN QUERY PLAN " + sql))
                assert f"INDEX {index} " in plan and "SCAN" not in plan, (name, plan)
        finally:
            db.close()
    assert schema_of(configs["old"].db_path) == schema_of(configs["fresh"].db_path)


# The tables each step adds whole, written out so a step's declared list can't quietly stand in for them.
WHOLE_TABLES = {
    8: {"seat_sessions", "seat_prelogin", "seat_receipts", "seat_requests"},  # the browser seat
    9: {"change_log", "log_meta"},  # the conversation change log
    10: {
        "generations",
        "batches",
        "batch_pages",
        "artifact_versions",
        "artifact_inputs",
        "artifact_depends_on",
        "commit_requests",
    },  # the local indexing writer's derived data
    11: {"vectors", "vector_skips"},  # embeddings a producer supplies, per generation
    12: {"aliases", "alias_bindings", "alias_claims"},
    13: {"alias_posts"},  # guest continuity
    14: {"alias_arms", "core_enrolment", "alias_roles", "events_targets"},  # per-call identity
    15: {"topics"},  # topics as containers
    16: {"topic_changes"},  # the history of every topic change
    17: {"topic_grants", "topic_grant_events"},  # the owner's topic grant records and their log
    18: {"reference_docs", "reference_revisions"},  # the documents a topic keeps, and their revisions
    19: {"alias_rekeys", "events_rotations", "events_occurrences", "events_outcomes", "events_receipts"},
    21: {"secretary_summaries"},  # shared secretary summary archive
    23: {"graph_snapshots"},  # a summary version's optional canonical graph snapshot
    24: {"wiki_pages", "wiki_revisions"},  # the shared wiki's pages and their revisions
    26: {"posts", "deliveries"},
    27: {"memberships"},  # each participant's stretch of readable board positions
    28: {"post_resolutions"},  # each step of a tracked board post
    29: {"post_references"},  # each explicit link from a post to one it reviews or corrects
    31: {"post_inspections", "post_closes"},  # each inspector of one opening, and an inspected round's close
}
