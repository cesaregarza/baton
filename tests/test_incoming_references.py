"""Incoming references: a post shows that a visible post reviewed or corrected it, wherever that post sits.

`referenced_by` is on an exact read, a history page, a message search hit and the dashboard's thread page. It
names the latest visible source of each kind, and `list_references` pages through all of them.

Synthetic and offline: generic roles and a temporary data directory. The guest's read over MCP is in
test_guest_posting.py.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from test_conversations import GROUP, count, group_config, refused, say, start, woken
from test_dashboard import text
from test_dashboard_pages import MINE, get, made, page_config
from test_wiki_search import schema_of

from baton import board_read, conversations, messages, search
from baton.agents import Agent
from baton.config import Config, Role
from baton.database.store import SCHEMA_VERSION, connect

TABLES = ("posts", "post_references", "post_resolutions", "deliveries", "events")
FIXTURES = Path(__file__).parent / "fixtures"
# The seek the lookup makes for one kind: the target, the kind and a board position, all from the index.
BY_KIND = "post_references_by_kind (target_post_id=? AND kind=? AND source_seq<?)"


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return group_config(tmp_path)


@pytest.fixture
def db(config: Config) -> sqlite3.Connection:
    connection = connect(config.db_path)
    yield connection
    connection.close()


def review(post: dict[str, Any]) -> dict[str, str]:
    return {"kind": "review", "message_id": post["message_id"]}


def correction(post: dict[str, Any]) -> dict[str, str]:
    return {"kind": "correction", "message_id": post["message_id"]}


def page(db: Any, config: Config, role: str, conversation_id: str, **head: Any) -> dict[str, dict[str, Any]]:
    """A history page as `role` reads it, by message id."""
    found = Agent(db, config, role).thread(conversation_id).read(**head)["messages"]
    return {message["message_id"]: message for message in found}


def signal(db: Any, config: Config, role: str, conversation_id: str, post: dict[str, Any]) -> Any:
    """What `role` is shown on `post`, which every read must agree on: history, an exact read and a search hit."""
    in_history = page(db, config, role, conversation_id)[post["message_id"]].get("referenced_by")
    assert search.get_message(db, config, role, post["message_id"]).get("referenced_by") == in_history
    hits = search.search(db, config, role, "total", conversation_id=conversation_id)["hits"]
    [hit] = [hit for hit in hits if hit["message_id"] == post["message_id"]]
    assert hit.get("referenced_by") == in_history
    return in_history


def test_a_target_shows_the_post_that_reviewed_or_corrected_it_and_a_reader_reaches_that_post(db, config) -> None:
    guests = replace(config, roles={**config.roles, "guest": Role(name="guest", can_view_all_conversations=True)})
    conversation_id = start(db, config)
    a = say(db, config, "orchestrator", conversation_id, "A: which total do we need?")
    b = say(db, config, "assistant", conversation_id, "B: the 2024 total is 41")
    c = say(db, config, "assistant", conversation_id, "C: the 2023 total is 38")
    plain = say(db, config, "assistant", conversation_id, "the total is for the filing", reply_to=a["message_id"])
    # A plain reply adds no signal to anything.
    assert not any("referenced_by" in message for message in page(db, config, "reviewer", conversation_id).values())

    words = "The 2024 total. B checks out against the index. C should read 39."
    answer = say(
        db, config, "reviewer", conversation_id, words, reply_to=a["message_id"], references=[review(b), correction(c)]
    )
    before = [count(db, table) for table in TABLES]
    at = page(db, config, "reviewer", conversation_id)[answer["message_id"]]["seq"]
    reviewed = [{"kind": "review", "message_id": answer["message_id"], "seq": at}]
    corrected = [{"kind": "correction", "message_id": answer["message_id"], "seq": at}]

    # A guest that has read nothing yet finds the same as each member does.
    for reader_config, role in [(config, role) for role in GROUP] + [(guests, "guest")]:
        assert signal(db, reader_config, role, conversation_id, b) == reviewed, role
        assert signal(db, reader_config, role, conversation_id, c) == corrected, role
        # Answering A is no review of A, and neither the answer nor the plain reply was reviewed.
        for unreviewed in (a, plain, answer):
            assert signal(db, reader_config, role, conversation_id, unreviewed) is None, role
        # The signal leads to the source by id and by position, and the paged list gives the same post.
        for target, [link] in ((b, reviewed), (c, corrected)):
            by_id = search.get_message(db, reader_config, role, link["message_id"])
            by_seq = search.get_message(db, reader_config, role, conversation_id=conversation_id, seq=link["seq"])
            assert by_id == by_seq and by_id["text"] == words, role
            listed = messages.list_references(db, reader_config, role, target["message_id"])["references"]
            assert [(found["kind"], found["message_id"]) for found in listed] == [(link["kind"], link["message_id"])]
        # The target keeps its words and its place, and the source keeps its parent and its outbound links.
        seen = page(db, reader_config, role, conversation_id)
        assert seen[b["message_id"]]["text"] == "B: the 2024 total is 41", role
        assert seen[b["message_id"]]["reply_to"] is None and "resolution" not in seen[b["message_id"]], role
        assert seen[answer["message_id"]]["reply_to"]["message_id"] == a["message_id"], role
        assert [link["message_id"] for link in seen[answer["message_id"]]["references"]] == [
            b["message_id"],
            c["message_id"],
        ], role
    # Showing the signal sends nothing, wakes nobody and settles nothing.
    assert [count(db, table) for table in TABLES] == before and woken(config) == []

    # A later review replaces the one shown, a correction stays beside it, and a fixed head keeps what it had.
    later = say(db, config, "orchestrator", conversation_id, "B also matches the mirror", references=[review(b)])
    fixed = say(db, config, "orchestrator", conversation_id, "B should say 41.0", references=[correction(b)])
    seqs = {one["message_id"]: seq for one in (later, fixed) for seq in [seq_of(db, config, conversation_id, one)]}
    assert signal(db, config, "assistant", conversation_id, b) == [
        {"kind": "review", "message_id": later["message_id"], "seq": seqs[later["message_id"]]},
        {"kind": "correction", "message_id": fixed["message_id"], "seq": seqs[fixed["message_id"]]},
    ]
    assert page(db, config, "assistant", conversation_id, through_seq=at)[b["message_id"]]["referenced_by"] == reviewed
    earlier = page(db, config, "assistant", conversation_id, through_seq=at - 1)
    assert not any("referenced_by" in message for message in earlier.values())
    assert answer["message_id"] not in str(earlier) and later["message_id"] not in str(earlier)
    every = messages.list_references(db, config, "assistant", b["message_id"])["references"]
    assert [found["message_id"] for found in every] == [answer["message_id"], later["message_id"], fixed["message_id"]]


def seq_of(db: Any, config: Config, conversation_id: str, post: dict[str, Any]) -> int:
    return page(db, config, "orchestrator", conversation_id)[post["message_id"]]["seq"]


def test_a_signal_comes_only_from_links_with_two_visible_ends(db, config) -> None:
    """The assistant joins after T1, leaves and comes back. It is shown the sources from its own stretches of the
    board. A source from outside them changes no field, so nothing says a hidden post exists."""
    conversation_id = start(db, config, ["orchestrator", "reviewer"])
    early = say(db, config, "orchestrator", conversation_id, "T1: the early total")
    say(db, config, "reviewer", conversation_id, "on T1", references=[correction(early)])
    conversations.add(db, config, conversation_id, "assistant", actor="orchestrator")
    look = {"attention": ["assistant"]}
    both = say(db, config, "orchestrator", conversation_id, "T2: the total with two sources", **look)
    lone = say(db, config, "orchestrator", conversation_id, "T3: the total with a hidden source", **look)
    seen_source = say(db, config, "reviewer", conversation_id, "on T2", references=[review(both)])
    at = seq_of(db, config, conversation_id, seen_source)
    shown = [{"kind": "review", "message_id": seen_source["message_id"], "seq": at}]
    assert signal(db, config, "assistant", conversation_id, both) == shown

    def copies(given: Config | None) -> dict[str, dict[str, Any]]:
        found = messages.read(db, "assistant", after_seq=0, config=given)["messages"]
        return {message["message_id"]: message for message in found}

    for given in (config, None):  # a member's mailbox copy of a target says what the board says
        assert copies(given)[both["message_id"]]["referenced_by"] == shown

    # Removed, it keeps its copies and loses the board, so a copy of a target says nothing of its sources.
    conversations.remove(db, config, conversation_id, "assistant", actor="orchestrator")
    for given in (config, None):
        assert not any("referenced_by" in message for message in copies(given).values())
    refused("unknown_message", search.get_message, db, config, "assistant", both["message_id"])
    hidden = [
        say(db, config, "reviewer", conversation_id, "on T2, while away", references=[correction(both)]),
        say(db, config, "reviewer", conversation_id, "on T3, while away", references=[review(lone)]),
    ]
    conversations.add(db, config, conversation_id, "assistant", actor="orchestrator")

    # Back in, it is shown the source from its earlier stretch. The two posted while it was away add no kind,
    # no entry and no field, and a target with only a hidden source reads as an unreviewed post does.
    assert signal(db, config, "assistant", conversation_id, both) == shown
    assert signal(db, config, "assistant", conversation_id, lone) is None
    for given in (config, None):
        assert copies(given)[both["message_id"]]["referenced_by"] == shown
        assert "referenced_by" not in copies(given)[lone["message_id"]]
    everything = [
        page(db, config, "assistant", conversation_id),
        search.search(db, config, "assistant", "total")["hits"],
        copies(config),
        copies(None),
    ]
    for one in hidden:
        assert one["message_id"] not in str(everything)
    assert early["message_id"] not in str(everything)
    # A reader who was there for all of it sees every kind, and the early target's source.
    assert [link["kind"] for link in signal(db, config, "reviewer", conversation_id, both)] == ["review", "correction"]
    assert [link["kind"] for link in signal(db, config, "reviewer", conversation_id, early)] == ["correction"]
    assert [link["message_id"] for link in signal(db, config, "reviewer", conversation_id, lone)] == [
        hidden[1]["message_id"]
    ]


def test_the_signal_costs_one_query_a_page_and_counts_toward_a_guests_page_bound(db, config) -> None:
    conversation_id = start(db, config)
    targets = [say(db, config, "orchestrator", conversation_id, f"claim {number} total") for number in range(6)]
    for target in targets[:4]:
        for number in range(3):
            say(db, config, "reviewer", conversation_id, f"check {number}", references=[review(target)])
    say(db, config, "assistant", conversation_id, "one fix", references=[correction(targets[0])])

    def lookups(read: Any) -> int:
        """How many statements look for incoming links while `read` runs."""
        statements: list[str] = []
        db.set_trace_callback(statements.append)
        try:
            read()
        finally:
            db.set_trace_callback(None)
        return sum("post_references v" in statement for statement in statements)

    # Six hits, four of them reviewed three times each, cost the one lookup that a single hit costs.
    found: dict[str, Any] = {}
    assert lookups(lambda: found.update(search.search(db, config, "assistant", "claim", limit=6))) == 1
    assert sorted("referenced_by" in hit for hit in found["hits"]) == [False, False, True, True, True, True]
    assert lookups(lambda: search.search(db, config, "assistant", "claim", limit=1)) == 1
    assert lookups(lambda: conversations.history(db, "assistant", conversation_id, config=config)) == 1
    assert lookups(lambda: search.get_message(db, config, "assistant", targets[0]["message_id"])) == 1
    first = search.get_message(db, config, "assistant", targets[0]["message_id"])
    assert [link["kind"] for link in first["referenced_by"]] == ["review", "correction"]

    # The lookup seeks each target's newest source of one kind and scans no table to find one.
    sql, bound = lookup(config, "assistant", [target["message_id"] for target in targets[:3]])
    assert len(db.execute(sql, bound).fetchall()) == 4
    plan = " | ".join(step["detail"] for step in db.execute("EXPLAIN QUERY PLAN " + sql, bound))
    assert f"SEARCH v USING COVERING INDEX {BY_KIND}" in plan, plan
    assert not any(scan in plan for scan in ("SCAN r", "SCAN v", "SCAN t", "TEMP B-TREE")), plan

    # A guest's history page ends at its byte bound with the signal counted, and paging loses no post.
    guests = replace(config, roles={**config.roles, "guest": Role(name="guest", can_view_all_conversations=True)})
    thread = Agent(db, guests, "guest").thread(conversation_id)
    whole = thread.read()["messages"]
    assert len(whole) == 19 and "referenced_by" in whole[0] and "referenced_by" in whole[1]
    without = {name: value for name, value in whole[0].items() if name != "referenced_by"}
    # Two posts fit this bound only if the first is counted without its signal.
    tight = 2 * (len(json.dumps(without)) + len(json.dumps(whole[1])))
    first_page = thread.read(page_bytes=tight)["messages"]
    assert [message["message_id"] for message in first_page] == [whole[0]["message_id"]]
    walked, after = [], 0
    while len(walked) < len(whole):
        bounded = thread.read(after_seq=after, page_bytes=tight)["messages"]
        assert bounded, after
        walked += bounded
        after = bounded[-1]["seq"]
    assert walked == whole


def lookup(config: Config, reader: str, targets: list[str]) -> tuple[str, dict[str, Any]]:
    """The statement `incoming` runs for these targets, with its parameters."""
    condition, values = board_read.board_condition(config, reader)
    bound = {**values, "through_seq": 2**63 - 1}
    bound |= {f"target_{index}": target for index, target in enumerate(targets)}
    return messages.references._incoming_query(condition, len(targets)), bound


def test_a_kind_a_post_has_no_link_of_costs_one_seek_on_an_upgraded_and_on_a_fresh_database(tmp_path) -> None:
    """A schema 29 database gains the index a fresh one declares. On both, a post with many reviews and no
    correction costs the lookup what a post with two reviews costs, counted in SQLite's own steps."""
    paths = {}
    for name in ("old", "fresh"):
        (tmp_path / name).mkdir(mode=0o700)
        config = group_config(tmp_path / name, max_messages_per_hour=1000)
        config.data_dir.mkdir(mode=0o700)
        if name == "old":
            raw = sqlite3.connect(config.db_path)
            raw.executescript((FIXTURES / "schema_v29.sql").read_text())
            raw.close()
            config.db_path.chmod(0o600)
        db = connect(config.db_path)
        try:
            assert db.execute("SELECT version FROM schema_version").fetchone()[0] == SCHEMA_VERSION >= 30
            indexes = {row["name"] for row in db.execute("PRAGMA index_list(post_references)")}
            assert "post_references_by_kind" in indexes, name
            conversation_id = start(db, config)
            few, many = (say(db, config, "orchestrator", conversation_id, f"claim {size}") for size in (2, 40))
            for target, size in ((few, 2), (many, 40)):
                for number in range(size):
                    say(db, config, "reviewer", conversation_id, f"check {number}", references=[review(target)])
            shown = messages.references.incoming(db, "assistant", [few["message_id"], many["message_id"]], config)
            assert [[link["kind"] for link in shown[one["message_id"]]] for one in (few, many)] == [["review"]] * 2
        finally:
            db.close()

        raw = sqlite3.connect(config.db_path)
        try:
            steps = []
            for target in (few, many):
                count = [0]
                raw.set_progress_handler(lambda count=count: count.__setitem__(0, count[0] + 1), 1)
                sql, bound = lookup(config, "assistant", [target["message_id"]])
                assert len(raw.execute(sql, bound).fetchall()) == 1
                steps.append(count[0])
            raw.set_progress_handler(None, 1)
            plan = " | ".join(row[3] for row in raw.execute("EXPLAIN QUERY PLAN " + sql, bound))
        finally:
            raw.close()
        assert f"SEARCH v USING COVERING INDEX {BY_KIND}" in plan, (name, plan)
        # Walking the 38 extra reviews to learn there is no correction would add a hundred steps or more.
        assert steps[1] - steps[0] <= 10, (name, steps)
        paths[name] = config.db_path
    assert schema_of(paths["old"]) == schema_of(paths["fresh"])


def test_the_thread_page_links_a_post_to_the_posts_that_reviewed_and_corrected_it(tmp_path) -> None:
    config = page_config(tmp_path)
    conn = connect(config.db_path)

    def send(sender: str, words: str, **fields: Any) -> dict[str, Any]:
        return conversations.send(conn, config, sender=sender, conversation_id=thread, text=words, **fields)

    def marks(body: str, seq: int) -> str:
        """The line of incoming marks inside message `seq`, or an empty string when it has none."""
        item = re.search(rf'<li class="message" id="m-{seq}">(.*?)<p class="text">', body, re.S).group(1)
        found = re.search(r'<p class="reply-to referenced-by">(.*?)</p>', item)
        return found.group(1) if found else ""

    try:
        thread = made(conn, config, "Totals", MINE)
        a = send("orchestrator", "A: which year?")
        b = send("reviewer", "B: the 2024 total is 41")
        c = send("reviewer", "C: the 2023 total is 38")
        send("reviewer", "for the filing", reply_to=a["message_id"])
        send(
            "orchestrator",
            "2024. B matches. C should read 39.",
            reply_to=a["message_id"],
            references=[review(b), correction(c)],
        )
        # The viewer leaves, a correction of B is posted, and the viewer comes back: that source is not its to see.
        conversations.remove(conn, config, thread, "operator", actor="orchestrator")
        send("orchestrator", "B is wrong after all", references=[correction(b)])
        conversations.add(conn, config, thread, "operator", actor="orchestrator")
    finally:
        conn.close()
    body = text(get(config, f"/c/{thread}"))
    assert marks(body, 2) == f'reviewed in <a href="/c/{thread}?after_seq=4#m-5">#5</a>'
    assert marks(body, 3) == f'corrected in <a href="/c/{thread}?after_seq=4#m-5">#5</a>'
    assert (marks(body, 1), marks(body, 4), marks(body, 5)) == ("", "", "")
    assert "B is wrong after all" not in body and "corrected in" not in marks(body, 2)
    copied = get(config, f"/c/{thread}/text").body.decode()
    assert "reviewer · reviewed in #5\nB: the 2024 total is 41" in copied
    assert "reviewer · corrected in #5\nC: the 2023 total is 38" in copied
    assert copied.count("reviewed in") == copied.count("corrected in") == 1
