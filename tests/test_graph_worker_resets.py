"""Saved answers across an operator reset: the reset keeps them, and the next answer never collides with one.

Every answer a model call returns is saved before it is checked, and a saved file is never replaced. A reset
starts the attempt count again while the rejected answers stay on disk, so the next answer takes the next free
number for its request instead of the attempt count's. The scripted producers are `test_graph_worker`'s.
"""

from __future__ import annotations

import json

from test_graph_worker import Clock, ScriptedTransport, published, quoting, run_until_idle, two_posts, worker_config
from test_index_writer import converse

from baton.database.store import connect
from baton.experiments.graph import ledger
from baton.experiments.graph.source import load_json
from baton.experiments.graph.worker import Worker, reset


def names(paths) -> list[str]:
    return [path.name for path in paths]


def test_an_answer_after_a_reset_is_saved_beside_the_rejected_ones_and_applied(tmp_path) -> None:
    config, cid = two_posts(tmp_path, "note 1")
    clock = Clock()
    slip = quoting("words the post does not hold")  # refused: the quote is nowhere in its post
    transport = ScriptedTransport([slip, slip, "ok"])
    worker = Worker(config, transport=transport, clock=clock)
    blocked = run_until_idle(worker, clock)[-1]["records"][cid]
    assert (blocked["phase"], blocked["error_category"], blocked["attempts"]) == ("blocked", "extraction_failed", 2)
    request_id = transport.calls[0]["request"]["binding"]["request_id"]
    paths = worker.paths(cid)
    assert names(paths.proposals_for(request_id)) == [f"{request_id}.1.json", f"{request_id}.2.json"]

    # The reset keeps both rejected answers. They are tried again, the later one is sent back as the
    # correction, and the answer to that call is saved after them and applied.
    assert reset(config, cid)["attempts"] == 0
    resumed = worker.cycle()["records"][cid]
    assert len(transport.calls) == 3
    assert transport.calls[2]["request"]["correction"]["rejected_output"] == load_json(paths.proposal(request_id, 2))
    assert names(paths.proposals_for(request_id)) == [f"{request_id}.{number}.json" for number in (1, 2, 3)]
    assert (resumed["accepted_W"], resumed["error_category"]) == (2, None)


def test_saved_answers_are_read_in_the_order_they_were_saved_past_the_ninth(tmp_path) -> None:
    config, cid = two_posts(tmp_path, "note 1")
    clock = Clock()
    transport = ScriptedTransport(["garbage", "ok"])
    worker = Worker(config, transport=transport, clock=clock)
    assert worker.cycle()["records"][cid]["error_category"] == "rejected"
    request_id = transport.calls[0]["request"]["binding"]["request_id"]
    paths = worker.paths(cid)
    for number in (9, 10, 11):  # as left by earlier resets: all refused, and 11 is the latest
        paths.proposal(request_id, number).write_text(json.dumps({"unexpected": number}))
    clock.now += ledger.RETRY_DELAY + 1
    accepted = worker.cycle()["records"][cid]
    assert transport.calls[1]["request"]["correction"]["rejected_output"] == {"unexpected": 11}
    assert names(paths.proposals_for(request_id)) == [f"{request_id}.{number}.json" for number in (1, 9, 10, 11, 12)]
    assert accepted["accepted_W"] == 2


def test_a_compact_view_after_a_reset_is_saved_beside_the_rejected_ones_and_published(tmp_path) -> None:
    limits = {"max_artifact_bytes": 120, "max_citations": 7}  # the rendered view no longer fits: a call is needed
    config = worker_config(tmp_path, limits, conversations=["placeholder"])
    with connect(config.db_path) as db:
        cid, _ = converse(db, config, 2)
    config = worker_config(tmp_path, limits, conversations=[cid])
    clock = Clock()
    uncited = {"evidence": ["post:2"], "strand_ids": []}  # refused: it cites nothing the view records
    transport = ScriptedTransport(["ok", uncited, uncited, "ok"])
    worker = Worker(config, transport=transport, clock=clock)
    blocked = run_until_idle(worker, clock)[-1]["records"][cid]
    assert (blocked["phase"], blocked["error_category"], blocked["attempts"]) == ("blocked", "compact_failed", 2)
    graph_digest = blocked["request_id"].removeprefix("compact:")
    paths = worker.paths(cid)
    saved = [f"{graph_digest}.candidate.{number}.json" for number in (1, 2, 3)]
    assert names(paths.compact_candidates(graph_digest)) == saved[:2]

    assert reset(config, cid)["attempts"] == 0
    done = run_until_idle(worker, clock)[-1]["records"][cid]
    assert len(transport.calls) == 4 and "correction" in transport.calls[3]["request"]
    assert names(paths.compact_candidates(graph_digest)) == saved
    assert (done["phase"], done["published_W"]) == ("idle", 2)
    with connect(config.db_path) as db:
        assert [row[0] for row in published(db, cid)] == [2]
