"""Entries too large for a response: skipped with their size and what to read instead, never a refusal.

The published graph is the reader tests' synthetic one, read at the real cap. It starts level with its thread.
Each scenario rewrites the stored snapshot to give a decision, a statement or a strand title the size it
needs, because no synthetic batch writes thirty kilobytes and nothing bounds those texts when a graph is
published. One ordinary post then puts the graph behind its thread, and the same snapshot is read again: the
tail it now carries takes room under the same cap.
"""

from __future__ import annotations

import json

import pytest
from test_artifact_reads import reads_config
from test_graph_reader import build_graph, thread
from test_graph_strand_card import CAP, joined, size
from test_index_writer import say

from baton.agents import Agent
from baton.database.store import connect
from baton.errors import BatonError
from baton.experiments.graph import reader
from baton.experiments.graph.source import canonical


@pytest.fixture
def level(tmp_path):
    """A graph level with its thread: reads pinned to its snapshot, an edit of what is stored, and one more post."""
    config = reads_config(tmp_path)
    db = connect(config.db_path)
    conversation_id = thread(db, config, count=5)
    snapshot_id = build_graph(db, config, conversation_id, tmp_path)["versions"][0]["version_id"]

    def answer(operation, *args, **arguments) -> dict:
        """The response, or the refusal in a response's place, so a read that is refused fails an assertion."""
        try:
            found = operation(db, config, "reviewer", conversation_id, *args, snapshot_id=snapshot_id, **arguments)
        except BatonError as error:
            return {"refused": error.code, "why": str(error)}
        assert size(found) <= CAP
        return found

    def edit(change) -> None:
        stored = db.execute("SELECT snapshot FROM graph_snapshots WHERE version_id = ?", (snapshot_id,)).one()
        snapshot = json.loads(stored["snapshot"])
        change(snapshot)
        with db.transaction():
            db.execute(
                "UPDATE graph_snapshots SET snapshot = ? WHERE version_id = ?", (canonical(snapshot), snapshot_id)
            )

    def fill(wanted: str, grow) -> dict:
        """Lengthen one stored text until the read of this id is exactly the cap; that read, which is level."""
        room = CAP - size(answer(reader.read_graph_entries, [wanted]))
        edit(lambda snapshot: grow(snapshot, "x" * room))
        found = answer(reader.read_graph_entries, [wanted])
        assert size(found) == CAP and "tail" not in found and "skipped" not in found and found["entries"], wanted
        return found

    def post() -> dict:
        """One ordinary post; the tail every entry read of this snapshot now carries, as `read_graph` gives it."""
        say(db, config, conversation_id, "A later post.", sender="assistant")
        tail = answer(reader.read_graph)["tail"]
        assert tail["status"] == "unprocessed" and (tail["from_seq"], tail["through_seq"]) == (6, 6)
        return tail

    def history(seq: int) -> list[int]:
        """The seqs `read_history` returns for one post, asked for the way a skipped entry's reason says."""
        return [m["seq"] for m in Agent(db, config, "reviewer").thread(conversation_id).read(seq - 1, 1)["messages"]]

    yield answer, edit, fill, post, history
    db.close()


def grow_decision(snapshot: dict, more: str) -> None:
    snapshot["decisions"]["D1"]["text"] += more


def grow_statement(statement_id: str):
    def grow(snapshot: dict, more: str) -> None:
        snapshot["statements"][statement_id]["text"] += more

    return grow


def test_one_new_post_turns_the_largest_entries_into_notes_beside_the_tail(level) -> None:
    answer, edit, fill, post, history = level
    # A decision, a statement and the two statements of a post, each as large as loads while the graph is level.
    edit(lambda snapshot: grow_statement("3-1")(snapshot, "y" * 15_000))
    whole = {
        "D1": fill("D1", grow_decision),
        "5-1": fill("5-1", grow_statement("5-1")),
        "post:3": fill("post:3", grow_statement("3-2")),
    }
    assert [len(found["entries"]) for found in whole.values()] == [1, 1, 2]
    label = {key: whole["D1"][key] for key in ("snapshot_id", "covered_through_seq", "derived", "authoritative")}
    assert label["covered_through_seq"] == 5 and whole["D1"]["head_seq"] == 5

    # One post later the same snapshot is behind its thread. Nothing about the graph or its entries changed, but
    # the tail is inside the same cap, so none of the three fits any more. Each read still answers: the same
    # label, the tail, and for the id its size and where its content is read instead.
    tail = post()
    behind = label | {"head_seq": 6, "tail": tail, "entries": []}
    bytes_of = {wanted: size(found["entries"][0]) for wanted, found in whole.items()}
    together = size(whole["post:3"]["entries"])
    reasons = {
        "D1": f"its entry is {bytes_of['D1']} bytes and does not fit this response; "
        "read the posts it rests on with read_history: 4",
        "5-1": f"its entry is {bytes_of['5-1']} bytes and does not fit this response; read post 5 with read_history",
        "post:3": f"its 2 entries are {together} bytes together and do not fit this response; "
        "ask for them by id, 3-1 through 3-2, or read post 3 with read_history",
    }
    for wanted, reason in reasons.items():
        assert answer(reader.read_graph_entries, [wanted]) == behind | {"skipped": {wanted: reason}}, wanted
    # The posts the reasons name are there to read.
    assert history(4) == [4] and history(5) == [5] and history(3) == [3]

    # The post's statements load by id, as its reason says, over two reads. Asked after the post id that was
    # skipped, a statement of that post is still answered: only an entry that was returned counts as held.
    first = answer(reader.read_graph_entries, ["3-1", "3-2"])
    assert first == behind | {"entries": whole["post:3"]["entries"][:1], "remaining": ["3-2"]}
    assert answer(reader.read_graph_entries, ["3-2"])["entries"] == whole["post:3"]["entries"][1:]
    after = answer(reader.read_graph_entries, ["post:3", "3-1", "D2"])
    assert after["skipped"] == {"post:3": reasons["post:3"]} and after["tail"] == tail and "remaining" not in after
    assert after["entries"] == [whole["post:3"]["entries"][0], "D2 | S1 | rests on 1-1 | changed at post 5 | Use JSON."]

    # Every id of one read too large: each has its reason, and the tail is still there.
    assert answer(reader.read_graph_entries, ["D1", "5-1", "post:3"]) == behind | {"skipped": reasons}


def test_an_entry_that_fits_only_a_response_of_its_own_is_asked_for_again_alone(level) -> None:
    answer, _, fill, _, _ = level
    whole = fill("D1", grow_decision)
    # Beside an id that names nothing, the decision has no room next to the note on that id. It is not sent to
    # its posts, because the same read with only its id returns it.
    beside = answer(reader.read_graph_entries, ["D1", "nine", "D2"])
    assert beside == whole | {
        "entries": ["D2 | S1 | rests on 1-1 | changed at post 5 | Use JSON."],
        "skipped": {
            "D1": f"its entry is {size(whole['entries'][0])} bytes and does not fit this response; ask for it alone",
            "nine": "no such id; ids look like 120-2, D12, S3 or post:120",
        },
    }
    assert answer(reader.read_graph_entries, ["D1"]) == whole


def test_a_search_skips_a_line_too_large_for_it_and_serves_the_lines_after(level) -> None:
    answer, edit, _, post, _ = level
    strand: dict = {}  # strand S1 as it is stored after the edit below

    def grow_title(more: str):
        def change(snapshot: dict) -> None:
            snapshot["strands"]["S1"]["title"] += more
            strand.update(snapshot["strands"]["S1"])

        return change

    # The first strand's title as long as the outline holds while the graph is level.
    edit(grow_title("x" * (CAP - size(answer(reader.search_graph)))))
    outline = answer(reader.search_graph)
    assert size(outline) == CAP and len(outline["entries"]) == 2 and "tail" not in outline and "skipped" not in outline

    # Behind its thread, the outline has no room for that line. It is skipped under its strand's id, and the
    # reason does not send the reader to a read that would fail: a title is never returned in part.
    tail = post()
    behind = answer(reader.search_graph)
    assert behind == outline | {
        "head_seq": 6,
        "tail": tail,
        "entries": outline["entries"][1:],
        "skipped": {
            "S1": f"its entry is {size(outline['entries'][0])} bytes and does not fit this response; "
            "no read returns its title in part"
        },
    }

    # Asked by id, the strand does not fit either, and the read its reason names opens. A page of the card
    # leaves the title out, so a title that takes the whole cap still leaves room for every part.
    by_id = answer(reader.read_graph_entries, ["S1"])
    assert by_id["entries"] == [] and by_id["tail"] == tail and list(by_id["skipped"]) == ["S1"]
    assert by_id["skipped"]["S1"].endswith("read it in parts with read_graph_strand, collection card")
    card = answer(reader.read_graph_strand, strand_id="S1", collection="card")
    assert "refused" not in card, card
    assert card["strand"] == {key: strand[key] for key in ("id", "state", "summary_through")}
    assert joined(card["items"]) == (strand["summary"], strand["open_work"], strand["evidence"])
    assert card["next_cursor"] is None
