"""A strand's card in the graph reads: sent whole while it is small, read in numbered parts when it is not.

The published graph is the reader tests' synthetic one. Each scenario then rewrites the stored snapshot to give
a strand the summary, open work or statement text it needs, because no synthetic batch writes forty kilobytes.
Nothing bounds a summary when it is written, so the reads have to serve whatever size was stored.
"""

from __future__ import annotations

import json

import pytest
from test_aliases import dispatch
from test_artifact_reads import reads_config
from test_graph_reader import TEXTS, build_graph, call, guest_graph_host, refused, thread
from test_index_writer import say

from baton import conversations
from baton.database.store import connect
from baton.experiments.graph import reader
from baton.experiments.graph.source import canonical

CAP = reader.MAX_RESPONSE_BYTES
IDENTITY = {"id", "title", "state", "summary_through"}
CARD = {"summary", "open_work", "evidence"}
PARAGRAPH = "The reader keeps receipts for one hour. Files replace the index, and nothing else moves. " * 6


def size(value) -> int:
    return len(canonical(value).encode("utf-8"))


def prose(least: int) -> str:
    """Paragraphs of whole sentences, at least `least` characters in all."""
    paragraphs = [PARAGRAPH.strip()] * (least // len(PARAGRAPH) + 1)
    return "\n\n".join(paragraphs)


def rewrite(db, snapshot_id: str, *, statements=None, **fields) -> dict:
    """Store the graph again with these fields of strand S2 and these statement texts; S2 as it is now stored."""
    stored = db.execute("SELECT snapshot FROM graph_snapshots WHERE version_id = ?", (snapshot_id,)).one()
    snapshot = json.loads(stored["snapshot"])
    for statement_id, text in (statements or {}).items():
        snapshot["statements"][statement_id]["text"] = text
    snapshot["strands"]["S2"].update(fields)
    with db.transaction():
        db.execute("UPDATE graph_snapshots SET snapshot = ? WHERE version_id = ?", (canonical(snapshot), snapshot_id))
    return snapshot["strands"]["S2"]


@pytest.fixture
def graph(tmp_path):
    config = reads_config(tmp_path)
    db = connect(config.db_path)
    conversation_id = thread(db, config)
    snapshot_id = build_graph(db, config, conversation_id, tmp_path)["versions"][0]["version_id"]
    say(db, config, conversation_id, "A later post.", sender="assistant")  # the graph is now behind its thread

    def read(collection="statements", strand_id="S2", **arguments) -> dict:
        page = reader.read_graph_strand(
            db, config, "reviewer", conversation_id, snapshot_id, strand_id, collection=collection, **arguments
        )
        assert size(page) <= CAP
        return page

    def entries(ids: list[str]) -> dict:
        found = reader.read_graph_entries(db, config, "reviewer", conversation_id, ids)
        assert size(found) <= CAP
        return found

    def change(**fields) -> dict:
        return rewrite(db, snapshot_id, **fields)

    yield read, change, entries, {"conversation_id": conversation_id, "snapshot_id": snapshot_id}
    db.close()


def card_parts(read) -> list[dict]:
    """Every part of strand S2's card, paged to the end; each page names the strand without its title or card."""
    parts, cursor = [], None
    while True:
        page = read("card", limit=50, cursor=cursor)
        assert set(page["strand"]) == IDENTITY - {"title"}
        parts += page["items"]
        cursor = page["next_cursor"]
        if cursor is None:
            return parts


def joined(parts: list[dict]) -> tuple[str, list[str], list[str]]:
    """The summary, open work and evidence that a run of parts spells out."""
    assert [part["part"] for part in parts] == list(range(1, len(parts) + 1))
    sections = [part["section"] for part in parts]
    assert sections == sorted(sections, key=("summary", "open_work", "evidence").index)
    summary = "".join(part["text"] for part in parts if part["section"] == "summary")
    work: dict[int, str] = {}
    for part in parts:
        if part["section"] == "open_work":
            work[part["item"]] = work.get(part["item"], "") + part["text"]
    refs = [ref for part in parts if part["section"] == "evidence" for ref in part["refs"]]
    return summary, [work[item] for item in sorted(work)], refs


def test_a_card_over_the_cap_is_pointed_to_and_read_in_parts(graph) -> None:
    read, change, entries, target = graph
    work = ["Implement the reader using files.", "Pick an owner for the migration."]
    strand = change(summary=prose(40_000), open_work=work)
    card_bytes = size({key: strand[key] for key in CARD})
    assert card_bytes > CAP

    # Both row collections still page. The header says how large the card is and how to read it.
    pointer = {
        "bytes": card_bytes,
        "read_graph_strand_args": {**target, "strand_id": "S2", "collection": "card"},
        "notice": read()["strand"]["card"]["notice"],
    }
    statements = read()
    assert [row["id"] for row in statements["items"]] == ["2-1", "3-2", "4-1", "5-1"]
    assert statements["strand"] == {key: strand[key] for key in IDENTITY} | {"card": pointer}
    assert "in parts" in pointer["notice"]
    decisions = read("decisions")
    assert [row["id"] for row in decisions["items"]] == ["D1"] and decisions["strand"]["card"] == pointer

    # The card collection returns everything the card holds, in order, and nothing is cut silently.
    first = read("card")
    assert first["next_cursor"] and len(first["items"]) < 20  # the byte cap ends the page before the limit does
    parts = card_parts(read)
    assert joined(parts) == (strand["summary"], work, strand["evidence"])
    summary_parts = [part["text"] for part in parts if part["section"] == "summary"]
    assert len(summary_parts) > 8 and all(size(text) <= reader.PART_BYTES for text in summary_parts)
    assert all(text.endswith("\n") for text in summary_parts[:-1])  # each part ends where a paragraph does
    assert read("card", limit=2)["items"] == parts[:2]

    # By id, the strand is skipped with the read that returns it, and the other ids are still answered. Asked
    # after an entry that fits, it is first left for the next read, like any entry there was no room for.
    found = entries(["S2", "4-1"])
    assert [line.split(" | ")[0] for line in found["entries"]] == ["4-1"]
    assert "does not fit" in found["skipped"]["S2"] and "read_graph_strand, collection card" in found["skipped"]["S2"]
    later = entries(["4-1", "S2"])
    assert later["entries"] == found["entries"] and later["remaining"] == ["S2"] and "skipped" not in later


def test_a_small_card_comes_whole_on_the_first_page_and_not_again(graph) -> None:
    read, change, entries, _ = graph
    first = read(limit=3)
    assert set(first["strand"]) == IDENTITY | CARD and first["next_cursor"]
    assert set(read(limit=3, cursor=first["next_cursor"])["strand"]) == IDENTITY
    assert set(read("decisions")["strand"]) == IDENTITY | CARD

    # Half the cap is the most a card may be to come whole; one byte more and it is pointed to instead.
    empty = size({"summary": "", "open_work": [], "evidence": change(open_work=[])["evidence"]})
    change(summary="x" * (CAP // 2 - empty))
    assert set(read()["strand"]) == IDENTITY | CARD
    assert entries(["S2"])["entries"][0].startswith("S2 | active | ") and "skipped" not in entries(["S2"])
    change(summary="x" * (CAP // 2 - empty + 1))
    assert read()["strand"]["card"]["bytes"] == CAP // 2 + 1 and not CARD & set(read()["strand"])
    # By id the same strand still loads whole: its entry fits a response of its own.
    assert entries(["S2"])["entries"][0].startswith("S2 | active | ") and "skipped" not in entries(["S2"])


def test_a_card_that_leaves_no_room_for_the_first_row_is_pointed_to(graph) -> None:
    read, change, _, _ = graph
    strand = change(summary="x" * 15_000, statements={"2-1": "y" * 18_000})
    assert size({key: strand[key] for key in CARD}) <= CAP // 2
    page = read()
    assert page["items"][0]["id"] == "2-1" and len(page["items"][0]["text"]) == 18_000
    assert page["strand"]["card"]["bytes"] == size({key: strand[key] for key in CARD})
    assert not CARD & set(page["strand"])
    # With no row to make room for, the same card comes whole.
    assert set(read("decisions")["strand"]) == IDENTITY | CARD


def test_a_strand_loads_by_id_whenever_its_entry_fits_and_is_never_refused(graph) -> None:
    read, change, entries, _ = graph
    # An entry holds the summary and open work, never the evidence: a card that is large only by its evidence
    # is pointed to on the strand read and still loads by id. The card collection pages every reference.
    refs = [f"post:{seq}" for seq in range(1, 2_500)]
    summary = change(evidence=refs)["summary"]
    assert read()["strand"]["card"]["bytes"] > CAP // 2 and "skipped" not in entries(["S2"])
    evidence = [part["refs"] for part in card_parts(read) if part["section"] == "evidence"]
    assert [len(part) for part in evidence] == [200] * 12 + [99] and sum(evidence, []) == refs

    # The largest entry that fits loads, on a graph that is behind its thread and says so. One byte more and
    # the strand is pointed to in parts instead of refused.
    room = CAP - size(entries(["S2"]))
    change(summary=summary + "x" * room)
    largest = entries(["S2"])
    assert size(largest) == CAP and "tail" in largest and "skipped" not in largest
    change(summary=summary + "x" * (room + 1))
    over = entries(["S2"])
    reason = f"its entry is {size(largest['entries'][0]) + 1} bytes and does not fit this response; "
    assert over["entries"] == [] and over["skipped"]["S2"].startswith(reason)
    assert over["skipped"]["S2"].endswith("read it in parts with read_graph_strand, collection card")

    # Asked first of twelve ids, the largest entry no longer fits beside the notes on the others. It is
    # pointed to like the larger one, and the rest are answered.
    change(summary=summary + "x" * room)
    mixed = entries(["S2", "4-1", *[f"none-{number}" for number in range(10)]])
    assert [line.split(" | ")[0] for line in mixed["entries"]] == ["4-1"]
    assert "read_graph_strand" in mixed["skipped"]["S2"] and len(mixed["skipped"]) == 11


@pytest.mark.parametrize(
    ("unit", "ending"),
    [
        ("x", None),  # one unbroken run: no paragraph, sentence or space to end a part at
        ("données — 日本語のテキスト。\U0001f642", None),  # multi-byte characters and no ASCII space after a sentence
        ('"quoted" \\path\\ and a\ttab\n', "\n"),  # every one of these grows when written as JSON
        ("Receipts are kept one hour. Is that enough? Yes! ", " "),  # one paragraph: parts end with a sentence
        ("words without any sentence end ", " "),
    ],
    ids=["unbroken", "multibyte", "escapes", "sentences", "words"],
)
def test_parts_join_to_the_exact_summary_whatever_it_holds(graph, unit, ending) -> None:
    read, change, _, _ = graph
    summary = unit * (40_000 // len(unit) + 1)
    work = [unit * (9_000 // len(unit) + 1), "Short item."]  # an item longer than a part is split the same way
    strand = change(summary=summary, open_work=work)
    parts = card_parts(read)
    assert joined(parts) == (summary, work, strand["evidence"])
    texts = [part["text"] for part in parts if part["section"] != "evidence"]
    assert all(0 < size(text) <= reader.PART_BYTES for text in texts)
    summary_parts = [part["text"] for part in parts if part["section"] == "summary"]
    if ending is not None:
        assert all(text.endswith(ending) for text in summary_parts[:-1])
    if unit.startswith("Receipts"):  # a sentence end, not just any space
        assert all(text.rstrip().endswith((".", "?", "!")) for text in summary_parts[:-1])
    # Ending at a break costs little: the summary takes at most twice the parts its bytes alone would need.
    assert len(summary_parts) <= 2 * (size(summary) // reader.PART_BYTES + 1)


def test_a_cursor_for_card_parts_is_bound_like_any_other(graph) -> None:
    read, change, _, _ = graph
    change(summary=prose(12_000))
    first = read("card", limit=1)
    assert [part["part"] for part in first["items"]] == [1] and first["next_cursor"]
    second = read("card", limit=1, cursor=first["next_cursor"])
    assert [part["part"] for part in second["items"]] == [2]
    for collection in ("statements", "decisions"):
        error = refused("invalid_request", read, collection, cursor=first["next_cursor"])
        assert "different tool, conversation, collection or target" in str(error)
    assert "statements, decisions, card" in str(refused("invalid_request", read, "summary"))


def test_a_guest_follows_the_pointer_through_mcp_to_the_whole_card(tmp_path) -> None:
    host = guest_graph_host(tmp_path)
    config = host.config
    with connect(config.db_path) as db:
        cid = conversations.create(db, config, actor="planner", title="Board", participants=["planner", "worker"])[
            "conversation_id"
        ]
        for text in TEXTS:
            say(db, config, cid, text, sender="planner")
        snapshot_id = build_graph(db, config, cid, tmp_path / "graph")["versions"][0]["version_id"]
        strand = rewrite(db, snapshot_id, summary=prose(40_000))

    async def scenario(client):
        target = {"conversation_id": cid, "snapshot_id": snapshot_id, "strand_id": "S2"}
        page = await call(client, host, "read_graph_strand", target)
        assert [row["id"] for row in page["items"]] == ["2-1", "3-2", "4-1", "5-1"], page
        # The pointer's arguments are the tool's own: passed back unchanged, they page the card to its end.
        arguments = page["strand"]["card"]["read_graph_strand_args"]
        assert arguments == target | {"collection": "card"}
        parts = []
        while True:
            card = await call(client, host, "read_graph_strand", arguments)
            assert "error" not in card and size(card) <= CAP, card
            parts += card["items"]
            if card["next_cursor"] is None:
                break
            arguments = {**arguments, "cursor": card["next_cursor"]}
        assert joined(parts) == (strand["summary"], strand["open_work"], strand["evidence"])
        by_id = await call(client, host, "read_graph_entries", {"conversation_id": cid, "ids": ["S2", "5-1"]})
        assert "read_graph_strand" in by_id["skipped"]["S2"] and len(by_id["entries"]) == 1

    dispatch(host, scenario)
