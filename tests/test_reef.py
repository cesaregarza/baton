"""The reef: what it takes from a workspace, what it leaves out, and where the page puts it."""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import re
import shutil
import stat
import subprocess
import sys
import threading
from http.client import HTTPConnection
from pathlib import Path

import pytest
from test_aliases import dispatch, guest_host  # noqa: F401 -- synthetic credential fixture
from test_guest_posting import board, call, claim, posting_host  # noqa: F401 -- imported pytest fixture

from baton.errors import InvalidRequest
from baton.experiments.reef import __main__, demo, facts, page
from baton.experiments.reef.server import Server

PRIVATE = ("lane-a", "lane-b", "Reviews", "the first finding", "a second look")


def records(folder: Path) -> list[str]:
    return [hashlib.sha256((folder / name).read_bytes()).hexdigest() for name in ("baton.db", "audit.jsonl")]


@pytest.fixture
def workspace(posting_host):  # noqa: F811 -- imported pytest fixture
    """Two agents that take turns: the second reads the board and answers the first."""

    async def scenario(client):
        conversation = await board(client, posting_host)

        async def post(name, text, **more):
            token = (await claim(client, posting_host, name))["binding_token"]
            await call(client, posting_host, "read_history", {"conversation_id": conversation, "token": token})
            await call(client, posting_host, "search", {"query": "finding", "token": token})
            sent = {"conversation_id": conversation, "text": text, "token": token}
            return (await call(client, posting_host, "send_message", {**sent, **more}))["message_id"]

        first = await post("lane-a", "the first finding")
        await post("lane-b", "a second look", reply_to=first)

    dispatch(posting_host, scenario)
    return posting_host.config.data_dir


def test_a_batch_says_who_was_there_and_what_answers_what_without_a_word_of_it(workspace):
    before = records(workspace)
    batch = facts.read(workspace)
    assert records(workspace) == before

    (first, arrived), (second, _) = batch["agents"]
    assert [post[2:] for post in batch["posts"]] == [[first, None], [second, batch["posts"][0][0]]]
    visits = {agent: (last, reads, searches) for agent, last, reads, searches in batch["visits"]}
    assert visits[first][1:] == visits[second][1:] == (1, 1)
    assert arrived <= batch["posts"][0][1] <= visits[first][0]

    ids = [row["alias_id"] for row in map(json.loads, (workspace / "audit.jsonl").open()) if "alias_id" in row]
    saved = page.standalone(batch)
    assert ids and not [each for each in (*PRIVATE, *ids) if each in json.dumps(batch) or each in saved]


def test_saved_numbers_do_not_show_what_was_left_out():
    """The database's numbers have gaps where direct messages and notices were."""
    batch = {
        "schema": facts.SCHEMA,
        "cursor": "900-31-12",
        "agents": [[4, 1000], [12, 2000]],
        "visits": [[12, 2600, 1, 0]],
        "posts": [[7, 1500, 4, None], [9, 2500, 12, 7], [31, 2600, None, 9]],
    }
    said = {9: {"text": "a second look"}, 40: {"text": "written since the batch was read"}}
    assert facts.renumbered(batch, said) == (
        {
            "schema": facts.SCHEMA,
            "agents": [[1, 1000], [2, 2000]],
            "visits": [[2, 2600, 1, 0]],
            "posts": [[1, 1500, 1, None], [2, 2500, 2, 1], [3, 2600, None, 2]],
        },
        {2: {"text": "a second look"}},
    )


def test_a_saved_page_holds_the_text_only_when_asked_and_stays_private(workspace, tmp_path, monkeypatch):
    def export(name, *more):
        monkeypatch.setattr(sys, "argv", ["reef", str(workspace), "--export", str(tmp_path / name), *more])
        return __main__.main()

    assert export("numbers.html") == export("text.html", "--with-text") == 0
    assert 'type="text/plain"' not in (tmp_path / "numbers.html").read_text()
    saved = (tmp_path / "text.html").read_text()
    packed = re.search(r'<script type="text/plain" id="words">([^<]+)</script>', saved)
    said = json.loads(gzip.decompress(base64.b64decode(packed[1])))
    assert said == {str(post): words for post, words in facts.words(workspace).items()}
    assert [each["text"] for each in said.values()] == ["the first finding", "a second look"]
    assert stat.S_IMODE((tmp_path / "text.html").stat().st_mode) == 0o600
    assert export("text.html", "--with-text") == 1, "an existing file is kept"
    with pytest.raises(SystemExit):
        monkeypatch.setattr(sys, "argv", ["reef", str(workspace), "--with-text"])
        __main__.main()


def test_reading_goes_on_from_a_cursor_and_waits_for_a_line_that_is_still_being_written(workspace):
    start = facts.read(workspace)
    cursor = facts.Cursor.parse(start["cursor"])
    later = facts.read(workspace, cursor)
    assert later == {**start, "agents": [], "visits": [], "posts": []}

    log = workspace / "audit.jsonl"
    call_line = next(line for line in reversed(log.read_text().split("\n")) if "alias_id" in line)
    with log.open("a") as handle:
        handle.write(call_line[:40])
    assert facts.read(workspace, cursor) == later
    with log.open("a") as handle:
        handle.write(call_line[40:] + "\n")
    with log.open("a") as handle:  # Neither a line cut short nor one that only mentions the key stops the reading.
        handle.write(
            call_line[:40] + call_line + "\n" + json.dumps({"tool": "create_job", "request": "alias_id"}) + "\n"
        )
    news = facts.read(workspace, cursor)
    assert [visit[0] for visit in news["visits"]] == [start["agents"][1][0]]
    assert not news["agents"] and not news["posts"]

    for refused in ("", "1-2", "1-2-x", f"{log.stat().st_size + 1}-0-0"):
        with pytest.raises(InvalidRequest):
            facts.read(workspace, facts.Cursor.parse(refused))


def test_a_page_that_follows_is_told_each_thing_once(posting_host):  # noqa: F811 -- imported pytest fixture
    def news(server, batch):
        return server.batch(batch["cursor"])

    def held(batch):
        return [len(batch[kind]) for kind in ("agents", "visits", "posts")]

    with Server(None) as server:
        swarm = server.batch(None)
        assert all(held(swarm)) and held(news(server, swarm)) == held(news(server, news(server, swarm))) == [0, 0, 0]

    async def scenario(client):
        with Server(posting_host.config.data_dir) as server:
            assert server.batch(None)["cursor"] == str(facts.START), "nothing has happened yet"
            conversation = await board(client, posting_host)
            token = (await claim(client, posting_host))["binding_token"]
            sent = {"conversation_id": conversation, "text": "the first finding", "token": token}
            await call(client, posting_host, "send_message", sent)
            first = news(server, server.batch(None))  # A page opened now starts from the same empty board.
            assert held(first) == [1, 1, 1] and held(news(server, first)) == [0, 0, 0]

    dispatch(posting_host, scenario)


def test_the_page_answers_only_its_own_link_and_only_reads(workspace, capsys):
    with Server(workspace) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def ask(path, method="GET", host=server.host):
            connection = HTTPConnection("127.0.0.1", server.server_port, timeout=10)
            connection.request(method, path, headers={"Host": host})
            answer = connection.getresponse()
            return answer, answer.read()

        index, html = ask(server.prefix)
        assert index.status == 200 and "script-src 'self'" in index.headers["Content-Security-Policy"]
        for name in re.findall(rb'(?:src|href)="([^"]+)"', html):
            assert ask(server.prefix + name.decode())[0].status == 200
        batch = json.loads(ask(server.prefix + "facts.json")[1])
        assert batch == facts.read(workspace)
        first, second = (post[0] for post in batch["posts"])
        said = json.loads(ask(f"{server.prefix}words.json?posts={second},999")[1])
        assert [(post, each["text"], each["author"]) for post, each in said.items()] == [
            (str(second), "a second look", "lane-b")
        ]
        assert set(json.loads(ask(f"{server.prefix}words.json?posts={first},{second}")[1])) == {str(first), str(second)}

        assert ask("/")[0].status == ask("/facts.json")[0].status == 404
        for refused in ("", "?posts=", "?posts=1,x", "?posts=" + ",".join(["1"] * 301)):
            assert ask(server.prefix + "words.json" + refused)[0].status == 404
        assert ask(server.prefix, host="elsewhere.example")[0].status == 421
        assert ask(server.prefix, method="POST")[0].status == 405
        assert ask(server.prefix + "facts.json?after=nonsense")[0].status == 503
        (workspace / "baton.db").write_bytes(b"")  # As with a locked one, SQLite itself refuses.
        for _ in range(2):
            assert ask(server.prefix + "facts.json?after=" + batch["cursor"])[0].status == 503
        assert capsys.readouterr().err.count("reef: cannot read the database") == 1
        server.shutdown()


def test_the_model_places_and_counts_every_post(tmp_path):
    """Growth, packing and the counts, run by Node on the made-up swarm in two batches."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("the page's model needs Node to run outside a browser")
    batch = demo.batch()
    (tmp_path / "batch.json").write_text(json.dumps(batch))
    script = Path(__file__).with_name("reef_model.js")
    ran = subprocess.run([node, script, tmp_path / "batch.json"], capture_output=True, text=True, timeout=60)
    assert ran.returncode == 0, ran.stderr
    counted = json.loads(ran.stdout)

    arrived = dict(batch["agents"])
    left = {agent: last for agent, last, _, _ in batch["visits"]}
    author = {post: agent for post, _, agent, _ in batch["posts"]}
    replies = [(agent, author[answers]) for _, _, agent, answers in batch["posts"] if answers]
    assert counted == {
        "agents": len(arrived),
        "present": 0,
        "posts": len(batch["posts"]),
        "replies": len(replies),
        "apart": sum(arrived[agent] > left[answered] for agent, answered in replies),
    }
