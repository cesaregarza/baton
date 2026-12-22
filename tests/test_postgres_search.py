"""Message, artifact and wiki search on a PostgreSQL workspace, beside the FTS5 search of a SQLite one.

The search scenarios that SQLite already has run again on PostgreSQL as they are. The cases here ask both backends the
same thing in one test, or cover what only one of them could get wrong. docs/postgres-search.md says what may differ.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
import test_artifact_reads as artifacts
import test_search_foundation as foundation
import test_vectors as vectors
from test_postgres_workspace import service  # noqa: F401 -- fixture, asked for by name

from baton import aliases, conversations, messages, search
from baton.config import Config, Role
from baton.database import Connection, connect
from baton.database.postgres_search import _separators, excerpt
from baton.database.postgres_workspace import install_workspace, open_workspace
from baton.errors import BatonError
from baton.wiki import pages
from baton.wiki import search as wiki_search


@dataclass
class Board:
    conn: Connection
    config: Config
    mode: str

    def thread(self, *participants: str) -> str:
        return foundation.start(self.conn, self.config, list(participants) or foundation.GROUP)

    def say(self, thread: str, text: str, sender: str = "orchestrator", **options: Any) -> str:
        sent = conversations.send(self.conn, self.config, sender=sender, conversation_id=thread, text=text, **options)
        return sent["message_id"]

    def hits(self, query: str | None = None, role: str = "viewer", **options: Any) -> list[dict[str, Any]]:
        found = search.search(self.conn, self.config, role, query, **options)
        assert found["keyword_index"] == self.mode
        return found["hits"]

    def ids(self, query: str | None = None, role: str = "viewer", **options: Any) -> list[str]:
        return [hit["message_id"] for hit in self.hits(query, role, **options)]


@pytest.fixture
def config(tmp_path: Path) -> Config:
    made = artifacts.reads_config(tmp_path)
    guest = Role(name="guest", can_view_all_conversations=True)
    return replace(made, roles={**made.roles, "guest": guest}, search=replace(made.search, embeddings=True))


@pytest.fixture
def workspace(request: pytest.FixtureRequest, config: Config) -> Iterator[Board]:
    made = request.getfixturevalue("service")
    one = made.workspace("one")
    with open_workspace(made.runtime(one, install_workspace(one))) as conn:
        yield Board(conn, config, "words")


@pytest.fixture(params=["sqlite", "postgres"])
def board(request: pytest.FixtureRequest, config: Config) -> Iterator[Board]:
    if request.param == "postgres":
        yield request.getfixturevalue("workspace")
        return
    with connect(config.db_path) as conn:
        yield Board(conn, config, "fts5")


SCENARIOS = (
    foundation.test_get_message_follows_read_history_visibility,
    foundation.test_search_authorizes_before_ranking,
    foundation.test_author_filter_respects_access_before_limit_and_does_not_move_mailboxes,
    foundation.test_search_returns_each_message_once_and_respects_join_point_and_removal,
    foundation.test_search_covers_direct_messages_only_for_their_two_ends,
    foundation.test_search_takes_message_and_artifact_kinds_and_refuses_others,
    foundation.test_search_treats_query_syntax_as_plain_words,
    foundation.test_hits_carry_where_to_read_and_never_more_than_the_reader_may,
    artifacts.test_2_an_invalid_latest_version_is_served_nowhere,
    artifacts.test_3_artifact_visibility_matches_raw_reads_for_every_role,
    artifacts.test_22_the_producer_filter_never_authorizes,
    artifacts.test_artifact_search_authorizes_before_ranking,
    artifacts.test_search_returns_messages_and_artifacts_each_labelled,
    vectors.test_hybrid_search_reranks_keyword_matches_by_their_vectors,
    vectors.test_hybrid_search_never_lets_an_unreadable_perfect_match_in_or_ahead,
    vectors.test_an_invalid_version_s_vector_never_contributes,
)


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda scenario: scenario.__name__.removeprefix("test_"))
def test_a_sqlite_search_scenario_holds_on_postgresql(workspace: Board, scenario: Callable[..., None]) -> None:
    scenario(workspace.conn, workspace.config)


TEXTS = {
    "plain": 'the "deploy" NEAR window',
    "path": "see ops/deploy.yaml at https://example.test/deploy?x=1",
    "longer": "redeployment notes",
    "code": "build_status is green",
    "apart": "build is fine, status unknown",
    "accents": "Résumé of a naïve CAFÉ",
    "cyrillic": "Привет из Осло",
    "emoji": "ship🚀deploy",
}
# A query, and the texts that hold every word of it. None of it is syntax, on either backend.
QUERIES: dict[str, set[str]] = {
    "deploy": {"plain", "path", "emoji"},
    '"deploy': {"plain", "path", "emoji"},
    "deploy*": {"plain", "path", "emoji"},
    "deploy\0": {"plain", "path", "emoji"},
    "DEPLOY yaml": {"path"},
    "deploy.yaml": {"path"},
    "https://example.test": {"path"},
    "NEAR(": {"plain"},
    "-window": {"plain"},
    "deploy OR green": set(),
    "deploy & !window | (green)": set(),
    "'deploy':* <-> window": {"plain"},
    "build status": {"code", "apart"},
    "build_status": {"code"},
    "de_loy": set(),
    "%deploy%": {"plain", "path", "emoji"},
    "___": set(),
    "___ green": {"code"},
    "resume": {"accents"},
    "café": {"accents"},
    "ПРИВЕТ": {"cyrillic"},
    ":term0 :limit": set(),
    "x'; DROP TABLE posts; --": set(),
}


def test_both_backends_find_the_same_words_and_read_no_query_as_syntax(board: Board) -> None:
    thread = board.thread()
    sent = {board.say(thread, text): name for name, text in TEXTS.items()}
    for query, expected in QUERIES.items():
        assert {sent[found] for found in board.ids(query)} == expected, query
    for refused in ("", "%", "\\", "' \" --", "\0", "one two three four five six seven eight nine", "x" * 201):
        foundation.refused("invalid_request", board.hits, refused)

    [code] = board.hits("build_status")
    assert code["snippet"] == "[build_status] is green"
    assert "[Résumé]" in board.hits("resume")[0]["snippet"]


def test_a_whole_message_of_words_is_searched_to_its_end(board: Board) -> None:
    """PostgreSQL's own text search refuses or cuts such a text, and the excerpt has to come from its far end."""
    thread = board.thread()
    sent = board.say(thread, " ".join(f"word{number}" for number in range(6000)) + " build_status needle")
    for query in ("needle", "build_status needle", "word0 word5999"):
        assert board.ids(query) == [sent], query
    assert "[needle]" in board.hits("needle")[0]["snippet"]
    assert len(board.hits("needle")[0]["snippet"]) < 200


def test_order_is_by_rank_then_time_then_arrival_and_every_limit_is_a_prefix(board: Board) -> None:
    thread = board.thread()
    sent = [board.say(thread, "heron note") for _ in range(5)]
    days = ("01", "02", "02", "03", "04")
    for message_id, day in zip(sent, days, strict=True):
        foundation.placed(board.conn, message_id, f"2020-11-{day}T12:00:00.500000+00:00")
    best = board.say(thread, "heron heron heron")
    worst = board.say(thread, "a heron among a great many other quiet words of no interest here")
    ordered = [best, *reversed(sent), worst]
    assert board.ids("heron") == ordered
    for limit in range(1, len(ordered) + 1):
        assert board.ids("heron", limit=limit) == ordered[:limit]
    assert board.ids("heron", before="2020-11-03T00:00:00Z") == [sent[2], sent[1], sent[0]]
    # Its wall clock reads later than the second day's posts, and its instant is earlier.
    assert board.ids("heron", before="2020-11-02T13:00:00+02:00", limit=1) == [sent[0]]
    # Without a word to rank by, an author's posts are in time order alone.
    assert board.ids(username="orchestrator") == [worst, best, *reversed(sent)]


def test_topic_and_thread_filters_are_literal(board: Board) -> None:
    sent = {}
    for topic in ("ops", "ops/deploys", "ops-notes", None):
        thread = board.thread()
        board.conn.execute("UPDATE conversations SET topic = :topic WHERE id = :id", {"topic": topic, "id": thread})
        sent[topic] = (thread, board.say(thread, "heron note"))
    assert set(board.ids("heron", topic="ops")) == {sent["ops"][1], sent["ops/deploys"][1]}
    assert board.ids("heron", topic="ops/deploys") == [sent["ops/deploys"][1]]
    assert board.ids("heron", conversation_id=sent[None][0]) == [sent[None][1]]
    for thread in ("%", "conv_' OR 1 = 1 --", "conv_\0", ""):
        assert board.ids("heron", conversation_id=thread) == [], repr(thread)
        assert search.read_artifacts(board.conn, board.config, "viewer", thread) == {"artifacts": []}


def alias(board: Board, name: str) -> dict[str, str]:
    alias_id = f"alias-{name}"
    board.conn.execute(
        "INSERT INTO aliases (id, name, skeleton, verifier, created_at) VALUES (:id, :name, :name, 'none', 0)",
        {"id": alias_id, "name": name},
    )
    return {"alias_id": alias_id, "alias": name, "badge": "guest", "code": aliases.alias_code(alias_id)}


def test_a_guest_finds_board_posts_and_authors_but_never_a_direct_message(board: Board) -> None:
    thread, heron, ibis = board.thread(), alias(board, "heron"), alias(board, "ibis")
    own = board.say(thread, "orchid report", "guest", identity=heron)
    mention = board.say(thread, "heron saw the orchid", "guest", identity=ibis)
    direct = messages.send(board.conn, sender="reviewer", recipient="assistant", text="a private orchid")["message_id"]

    assert set(board.ids("orchid", "guest")) == {own, mention}
    assert board.ids("orchid", "assistant", username="reviewer") == [direct]
    assert board.ids("orchid", "guest", username="reviewer") == []
    assert board.ids("heron", "guest") == [mention, own]
    assert board.ids("@HERON", "guest") == [own, mention]
    assert board.ids(None, "guest", username="@me", caller_alias_id=ibis["alias_id"]) == [mention]
    [hit] = board.hits(None, "guest", username="heron")
    assert (hit["message_id"], hit["alias"], hit["code"], hit["seq"]) == (own, "heron", heron["code"], 1)
    foundation.refused("forbidden", board.hits, None, "guest", username="@me")
    for name in ("heron\0", "heron' OR 1 = 1 --", "%", "x" * 65):
        foundation.refused("invalid_request", board.hits, None, "guest", username=name)

    for hidden in (direct, "msg_missing", "msg_\0", "' OR 1 = 1 --"):
        with pytest.raises(BatonError) as raised:
            search.get_message(board.conn, board.config, "guest", hidden)
        assert raised.value.code == "unknown_message", repr(hidden)
    for place in (("conv_\0", 1), (thread, 3), (thread, 2**63 - 1)):
        with pytest.raises(BatonError) as raised:
            search.get_message(board.conn, board.config, "guest", conversation_id=place[0], seq=place[1])
        assert raised.value.code == "unknown_message", repr(place)

    # The host closes the board to guests, and a role it no longer configures keeps no wider view than membership.
    roles = {**board.config.roles, "guest": Role(name="guest")}
    del roles["viewer"]
    board.config = replace(board.config, roles=roles)
    for reader in ("guest", "viewer"):
        assert board.ids("orchid", reader) == [], reader
        assert board.ids(None, reader, username="heron") == [], reader


def test_wiki_search_reads_current_text_under_a_prefix_in_one_order(board: Board) -> None:
    def edit(path: str, body: str, expected: int = 0) -> None:
        pages.edit(board.conn, actor="orchestrator", path=path, body=body, expected_revision=expected)

    def find(query: str, **options: Any) -> list[str]:
        found = wiki_search.search(board.conn, query, **options)
        assert found["keyword_index"] == board.mode
        return [hit["path"] for hit in found["hits"]]

    for path in ("zone", "ops/deploys", "ops-notes", "ops"):
        edit(path, "heron note")
    edit("best", "heron heron heron")
    edit("runbook", "The capybara runbook, step one.")
    edit("runbook", "The narwhal runbook, step_two of a café.", 1)

    ordered = ["best", "ops", "ops-notes", "ops/deploys", "zone"]
    assert find("heron") == ordered
    for limit in range(1, len(ordered) + 1):
        assert find("heron", limit=limit) == ordered[:limit]
    assert find("heron", prefix="ops") == ["ops", "ops/deploys"]
    assert find("capybara") == []
    for query in ("NARWHAL", "step_two", "cafe", '"narwhal* -runbook'):
        assert find(query) == ["runbook"], query
    for query in ("step_one", "nar", "narwhal OR heron", "n_rwhal", "___"):
        assert find(query) == [], query

    [hit] = wiki_search.search(board.conn, "narwhal")["hits"]
    assert hit.keys() == {"path", "revision", "at", "author", "snippet"}
    assert (hit["revision"], hit["author"]) == (2, {"role": "orchestrator"})
    assert hit["snippet"] == "The [narwhal] runbook, step_two of a café."


def test_words_beyond_latin_are_whole_on_postgresql(workspace: Board) -> None:
    """The server's own idea of a letter varies with its collation, so these need the pattern Baton sends."""
    texts = {
        "decomposed": "re\u0301sume\u0301 draft",
        "hindi": "हिन्दी नोट",
        "kana": "がく です",
        "digits": "version ٣ and ½ cup",
    }
    thread = workspace.thread()
    sent = {workspace.say(thread, text): name for name, text in texts.items()}
    for query, expected in {
        "résumé": {"decomposed"},
        "हिन्दी": {"hindi"},
        "がく": {"kana"},
        "かく": set(),
        "٣": {"digits"},
        "½ cup": {"digits"},
    }.items():
        assert {sent[found] for found in workspace.ids(query)} == expected, query


def test_the_pattern_sent_splits_all_of_unicode_as_a_query_is_split() -> None:
    sent = re.compile(_separators())  # Python reads its ranges as PostgreSQL does.
    for start in range(1, sys.maxunicode + 1, 0x10000):
        part = "".join(map(chr, range(start, min(start + 0x10000, sys.maxunicode + 1))))
        assert sent.findall(part) == re.findall(r"[\W_]+", part), hex(start)


def test_an_excerpt_is_twelve_words_around_the_first_match() -> None:
    numbered = " ".join(f"w{number}" for number in range(20))
    for text, terms, expected in (
        ("the zebra Zebra runs", ["zebra"], "the [zebra] [Zebra] runs"),
        ("Read the Résumé, build_status!", ["resume", "build", "build_status"], "Read the [Résumé], [build_status]!"),
        (numbered, ["w5"], "…w2 w3 w4 [w5] w6 w7 w8 w9 w10 w11 w12 w13…"),
        (numbered, ["w19"], "…w8 w9 w10 w11 w12 w13 w14 w15 w16 w17 w18 [w19]"),
        (numbered, ["w0"], "[w0] w1 w2 w3 w4 w5 w6 w7 w8 w9 w10 w11…"),
        ("... !!!", ["absent"], "... !!!"),
    ):
        assert excerpt(text, terms) == expected


def test_an_excerpt_stays_short_around_long_words_and_runs_of_marks() -> None:
    dots, letters, accents = "." * 32000, "x" * 32000, "\u0301" * 32000
    for text, term, visible in (
        (f"{dots}needle", "needle", r"\[needle\]$"),
        (f"needle{dots}", "needle", r"^\[needle\]"),
        (f"{letters} needle {letters}", "needle", r"x \[needle\] x"),
        (f"needle{dots}needle", "needle", r"^\[needle\]"),
        (f"build{dots}status", "build_status", r"^\[build\.+…\.+status\]$"),
        (f"cafe{accents} needle", "cafe", r"^\[cafe.*\] needle$"),
        (letters, "absent", "^x"),
        (f"{dots}word", "absent", r"^\."),
    ):
        shown = excerpt(text, [term])
        assert re.search(visible, shown), (text[:10], term)
        assert len(shown) < 700, (text[:10], term)
        assert "…" in shown, (text[:10], term)
