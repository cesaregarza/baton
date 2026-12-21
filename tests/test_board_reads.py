"""Every tool that serves the board declares its guarantees, and the shared cases hold the readers to them.

`baton/app/tool_policy.py` holds the declarations. The first tests compare them with the tool bodies, the CLI, the
swarm bridge and the matrix in docs/board-reads.md. The rest run one small board through every shared reader.

Synthetic and offline: generic roles, a temporary data directory and in-process MCP dispatch.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
import test_guest_posting
from test_aliases import dispatch, payload, rpc
from test_conversations import group_config, refused, say, start

from baton import conversations, messages, search
from baton.agents import Agent
from baton.app.tool_policy import BY_NAME, CORE_ONLY, POLICIES, BoardRead, Exempt, ToolPolicy
from baton.app.tools import Tools
from baton.cli.main import _parser
from baton.config import Config, Role
from baton.database.store import connect
from baton.swarm import bridge, policy

guest_host = test_guest_posting.guest_host
posting_host = test_guest_posting.posting_host

TESTS = Path(__file__).parent
MATRIX = TESTS.parent / "docs" / "board-reads.md"
RULES = ("visibility", "size", "paging", "views")
WORD, HIDDEN = "harbour", "unseen"  # in every post, and only in the posts the late reader may not read
EVIDENCE = {"resolution", "references", "referenced_by"}


@dataclass(frozen=True)
class Board:
    config: Config
    thread: str
    target: str
    claim: str = ""
    step: str = ""
    hidden: tuple[str, ...] = ()


@dataclass(frozen=True)
class Walk:
    """Where one reader keeps its items, and what its next call adds. None ends the walk."""

    items: str
    following: Callable[[dict[str, Any]], dict[str, Any] | None]


def in_thread(board: Board) -> dict[str, Any]:
    return {"conversation_id": board.thread}


# How each shared reader is asked about the board. A reader listed here runs every case that fits its declaration.
READS: dict[str, Callable[[Board], dict[str, Any]]] = {
    "read_history": in_thread,
    "read_context": in_thread,
    "list_open_posts": in_thread,
    "list_references": lambda board: {"message_id": board.target},
    "get_message": lambda board: {"message_id": board.target},
    "search": lambda board: {"query": WORD, "limit": 50},
    "read_messages": lambda board: {"after_seq": 0},
}
# Each surface keeps its own cursor. History and the mailbox end on an empty page, and the others say so.
WALKS = {
    "read_history": Walk("messages", lambda page: {"after_seq": page["next_seq"]} if page["messages"] else None),
    "read_context": Walk("messages", lambda page: page["continuation"]),
    "list_open_posts": Walk("posts", lambda page: {"cursor": page["next_cursor"]} if page["next_cursor"] else None),
    "list_references": Walk("references", lambda page: {"after_seq": page["next_seq"]} if page["next_seq"] else None),
    "read_messages": Walk("messages", lambda page: {"after_seq": page["next_seq"]} if page["messages"] else None),
}
FIXED = ("read_history", "read_context")
# Readers whose cases need other state than one small board, with the file that owns them.
ELSEWHERE = {
    "wait": "test_open_posts.py",
    "list_conversations": "test_conversations_mcp.py",
    "inspect_open_post": "test_open_post_attention.py",
    "reconcile_send": "test_open_post_activity.py",
    "read_artifacts": "test_artifact_reads.py",
    "read_graph": "test_graph_reader.py",
    "read_graph_strand": "test_graph_reader.py",
    "read_graph_statement": "test_graph_reader.py",
    "search_graph": "test_graph_reader.py",
    "read_graph_entries": "test_graph_reader.py",
    "read_secretary_summaries": "test_secretary_archive.py",
    "read_for_you": "test_for_you.py",
}
# The tool each `baton conversation` command answers as.
COMMANDS = {
    "new": "create_conversation",
    "list": "list_conversations",
    "topic": "set_topic",
    "history": "read_history",
    "open-posts": "list_open_posts",
    "references": "list_references",
    "context": "read_context",
    "add": "add_participant",
    "remove": "remove_participant",
}


# The declarations -----------------------------------------------------------------------------------------


BODIES = frozenset(name for name in dir(Tools) if not name.startswith("_"))


def problems(
    policies: tuple[ToolPolicy, ...] = POLICIES,
    offered: tuple[str, ...] = bridge.TOOLS,
    bodies: frozenset[str] = BODIES,
) -> list[str]:
    """What is missing from, or wrong with, the declarations of these tool bodies and registrations."""
    found = [f"{name}: no registration" for name in sorted(bodies - {tool.name for tool in policies})]
    for tool in policies:
        board = tool.board
        if tool.read_only and tool.effect != "read":
            found.append(f"{tool.name}: registered read-only and declared a {tool.effect}")
        if tool.effect == "read" and board is None:
            found.append(f"{tool.name}: no board declaration")
        if tool.effect in ("launch", "network") and (tool.guest != "no" or tool.seat != "no"):
            found.append(f"{tool.name}: a {tool.effect} is open to a guest or a seat")
        if tool.seat != "no" and tool.guest not in ("yes", "binding"):
            found.append(f"{tool.name}: declared for a seat, which acts as a guest that may not call it")
        if not isinstance(board, BoardRead):
            continue
        found += [f"{tool.name}: no {rule} rule" for rule in RULES if not getattr(board, rule)]
        if board.size == CORE_ONLY and tool.guest != "no":
            found.append(f"{tool.name}: a guest may call it, so its size needs a rule")
        if tool.name not in READS and tool.name not in ELSEWHERE:
            found.append(f"{tool.name}: no board cases")
        # A guest page bound, and a walk or fixed head of a shared reader, is proven here and nowhere else.
        paged = board.size == "guest_page" or (tool.name in READS and isinstance(board.paging, str))
        if paged and tool.name not in WALKS:
            found.append(f"{tool.name}: no page walk")
        if tool.name in READS and ("fixed" in board.views) != (tool.name in FIXED):
            found.append(f"{tool.name}: its views and the fixed head cases disagree")
    declared = {tool.name for tool in policies if tool.seat != "no"}
    found += [f"{name}: the bridge and its seat declaration disagree" for name in sorted(declared ^ set(offered))]
    return found


def matrix() -> str:
    """The coverage table of docs/board-reads.md, from the registrations and the cases above."""

    def shown(rule: Any) -> str:
        return f"exempt, {rule.reason}" if isinstance(rule, Exempt) else str(rule)

    lines = [
        "| Tool | Guest | Visibility | Guest page size | Continues by | Views | Cases |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for tool in POLICIES:
        if isinstance(tool.board, BoardRead):
            board = tool.board
            cells = (tool.guest, board.visibility, shown(board.size), shown(board.paging), ", ".join(board.views))
            cases = "shared" if tool.name in READS else f"`{ELSEWHERE[tool.name]}`"
            lines.append(f"| `{tool.name}` | {' | '.join(map(str, cells))} | {cases} |")
    return "\n".join(lines)


def conversation_commands() -> dict[str, argparse.ArgumentParser]:
    def commands(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
        [group] = [action for action in parser._actions if isinstance(action, argparse._SubParsersAction)]
        return dict(group.choices)

    return commands(commands(_parser())["conversation"])


def test_every_registration_declares_what_it_does_and_the_matrix_matches() -> None:
    assert problems() == []
    assert BY_NAME.keys() <= BODIES, "a registration needs a tool body"
    boards = {tool.name for tool in POLICIES if isinstance(tool.board, BoardRead)}
    assert READS.keys() | ELSEWHERE.keys() == boards and not READS.keys() & ELSEWHERE.keys()
    assert all((TESTS / name).is_file() for name in ELSEWHERE.values())
    # The tools a seat's policy can hold to exact targets are the ones declared so.
    assert {tool.name for tool in POLICIES if tool.seat == "pinned"} == {policy.SEND, policy.OPEN, *policy.BY_ID}
    assert conversation_commands().keys() == COMMANDS.keys(), "name the tool a new conversation command answers as"
    assert set(COMMANDS.values()) <= BY_NAME.keys()
    assert matrix() in MATRIX.read_text(), f"docs/board-reads.md should hold this table\n{matrix()}"


def test_the_check_reports_an_undeclared_reader_an_omitted_rule_and_an_implicit_seat_tool() -> None:
    assert problems(bodies=BODIES | {"list_fictional_posts"}) == ["list_fictional_posts: no registration"]
    with pytest.raises(TypeError, match="effect"):
        ToolPolicy("list_fictional_posts")
    fictional = ToolPolicy("list_fictional_posts", group="conversation", guest="yes", effect="read")
    assert problems((*POLICIES, fictional)) == ["list_fictional_posts: no board declaration"]
    # Declared like the open list, it still has no cases and no page walk of its own.
    declared = replace(fictional, board=BY_NAME["list_open_posts"].board)
    assert problems((*POLICIES, declared)) == [
        "list_fictional_posts: no board cases",
        "list_fictional_posts: no page walk",
    ]

    def changed(name: str, **fields: Any) -> tuple[ToolPolicy, ...]:
        return tuple(replace(tool, **fields) if tool.name == name else tool for tool in POLICIES)

    for rule in ("visibility", "size", "paging"):
        partial = replace(BY_NAME["list_open_posts"].board, **{rule: None})
        assert problems(changed("list_open_posts", board=partial)) == [f"list_open_posts: no {rule} rule"]
    excused = replace(BY_NAME["read_history"].board, size=CORE_ONLY)
    assert problems(changed("read_history", board=excused)) == [
        "read_history: a guest may call it, so its size needs a rule"
    ]

    # The bridge cannot offer a tool that its registration did not declare for a seat.
    assert problems(offered=(*bridge.TOOLS, "wiki_history")) == [
        "wiki_history: the bridge and its seat declaration disagree"
    ]
    for effect in ("launch", "network"):
        acts = ToolPolicy("fictional_action", read_only=False, guest="yes", effect=effect, seat="offered")
        assert problems((*POLICIES, acts), (*bridge.TOOLS, acts.name)) == [
            f"fictional_action: a {effect} is open to a guest or a seat"
        ]


# The shared cases -----------------------------------------------------------------------------------------


def link(kind: str, message_id: str) -> dict[str, str]:
    return {"kind": kind, "message_id": message_id}


def with_guest(config: Config, *, sees_all: bool) -> Config:
    return replace(config, roles={**config.roles, "guest": Role(name="guest", can_view_all_conversations=sees_all)})


def hidden_board(config: Config) -> Board:
    """The assistant joins after one post, leaves, misses three posts and comes back.

    What it may read answers, resolves and corrects a post it may not read. What it missed resolves and corrects
    a post it may read.
    """
    db = connect(config.db_path)
    try:
        thread = start(db, config, ["orchestrator", "reviewer"])

        def post(sender: str, text: str, **fields: Any) -> str:
            return say(db, config, sender, thread, f"{WORD} {text}", **fields)["message_id"]

        look = {"attention": ["assistant"]}
        early = post("orchestrator", HIDDEN, resolution="open")
        conversations.add(db, config, thread, "assistant", actor="orchestrator")
        target = post("orchestrator", "target", resolution="open", **look)
        claim = post("reviewer", "claim", references=[link("review", target)], **look)
        settles = {"reply_to": early, "resolution": "resolve", "references": [link("correction", early)]}
        step = post("reviewer", "step", **settles, **look)
        conversations.remove(db, config, thread, "assistant", actor="orchestrator")
        missed = (
            post("reviewer", HIDDEN, reply_to=target, resolution="resolve"),
            post("reviewer", HIDDEN, references=[link("correction", target)]),
            post("reviewer", HIDDEN, resolution="open"),
        )
        conversations.add(db, config, thread, "assistant", actor="orchestrator")
    finally:
        db.close()
    return Board(config, thread, target, claim, step, (early, *missed))


def ask(board: Board, name: str, role: str, **changes: Any) -> dict[str, Any]:
    """What the tool's own body answers `role`, before the guard and MCP wrap it."""
    return getattr(Tools(board.config), name)(role, **{**READS[name](board), **changes})


def leaks(board: Board, answer: Any) -> list[str]:
    shown = json.dumps(answer)
    return [one for one in (*board.hidden, HIDDEN) if one in shown]


async def walk(
    name: str, first: dict[str, Any], call: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
) -> list[list[dict[str, Any]]]:
    """The items of each page, following the reader's own continuation from the first call to its end."""
    pages: list[list[dict[str, Any]]] = []
    added: dict[str, Any] | None = {}
    while added is not None:
        assert len(pages) < 200, f"{name} does not come to an end"
        page = await call({**first, **added})
        pages.append(page[WALKS[name].items])
        added = WALKS[name].following(page)
    return pages


def test_hidden_posts_leave_no_trace_in_any_current_view(tmp_path) -> None:
    board = hidden_board(with_guest(group_config(tmp_path), sees_all=True))
    # A reader that was there for all of it is shown the hidden posts, so the check below can see them.
    for name in READS.keys() - {"read_messages"}:
        assert leaks(board, ask(board, name, "orchestrator")), name
        if BY_NAME[name].guest != "no":
            assert leaks(board, ask(board, name, "guest")), name

    def check(name: str, page: list[dict[str, Any]], *, on_board: bool) -> None:
        shown = {message["message_id"]: message for message in page}
        target, step = shown[board.target], shown[board.step]
        assert step["reply_to"] is None and not EVIDENCE & step.keys(), name
        if on_board:
            assert target["resolution"] == {"state": "open"}, name
            assert [one["message_id"] for one in target["referenced_by"]] == [board.claim], name
        else:
            assert not any(EVIDENCE & message.keys() for message in page), name

    answers = {name: ask(board, name, "assistant") for name in READS}
    for name, answer in answers.items():
        assert leaks(board, answer) == [] and board.target in json.dumps(answer), name
    for name in ("read_history", "read_context", "read_messages"):
        check(name, answers[name]["messages"], on_board=True)
    assert answers["get_message"]["resolution"] == {"state": "open"}
    assert {hit["message_id"] for hit in answers["search"]["hits"]} == {board.target, board.claim, board.step}

    # A full page says nothing of what was left out after it, and one item a page finds the same items in order.
    [opened] = ask(board, "list_open_posts", "assistant", limit=1)["posts"]
    assert opened["message_id"] == board.target
    assert ask(board, "list_open_posts", "assistant", limit=1)["next_cursor"] is None
    assert ask(board, "list_references", "assistant", limit=1)["next_seq"] is None
    for name, surface in WALKS.items():

        async def call(arguments: dict[str, Any], name: str = name) -> dict[str, Any]:
            return ask(board, name, "assistant", **arguments)

        pages = asyncio.run(walk(name, {"limit": 1}, call))
        assert all(len(page) <= 1 for page in pages), name
        assert [item for page in pages for item in page] == answers[name][surface.items], name

    # The host's CLI gives a persistent role the same answers.
    commands = conversation_commands()
    for command, name in COMMANDS.items():
        if name in READS:
            [asked] = READS[name](board).values()
            args = commands[command].parse_args([asked, "--as", "assistant"])
            assert args.handler(board.config, args) == answers[name], command

    # Readers with no place on the board, one that has just lost its place included, are shown none of it.
    db = connect(board.config.db_path)
    try:
        conversations.remove(db, board.config, board.thread, "assistant", actor="orchestrator")
    finally:
        db.close()
    narrow = replace(board, config=with_guest(board.config, sees_all=False))
    for role in ("assistant", "outsider", "guest"):
        refused("not_a_participant", ask, narrow, "read_history", role)
        refused("forbidden" if role == "guest" else "not_a_participant", ask, narrow, "read_context", role)
        refused("unknown_conversation", ask, narrow, "list_open_posts", role)
        assert ask(narrow, "list_open_posts", role, conversation_id=None) == {"posts": [], "next_cursor": None}, role
        for name in ("list_references", "get_message"):
            refused("unknown_message", ask, narrow, name, role)
        assert ask(narrow, "search", role)["hits"] == [], role
    # The mailbox keeps its copies, now without anything only the board could say.
    kept = ask(narrow, "read_messages", "assistant")
    assert leaks(board, kept) == []
    check("read_messages after leaving", kept["messages"], on_board=False)


def test_a_fixed_head_ignores_later_events_that_current_views_follow(tmp_path) -> None:
    config = with_guest(group_config(tmp_path), sees_all=True)
    db = connect(config.db_path)
    try:
        thread = start(db, config)

        def post(text: str, **fields: Any) -> str:
            return say(db, config, "reviewer", thread, f"{WORD} {text}", **fields)["message_id"]

        target = post("target", resolution="open")
        post("claim", references=[link("review", target)])
        board = Board(config, thread, target)
        head = {"after_seq": 0, "through_seq": 2}

        def fixed() -> dict[tuple[str, str], Any]:
            readers = [(name, role) for name in FIXED for role in ("assistant", "guest")]
            return {
                (name, role): ask(board, name, role, **head)
                for name, role in readers
                if role != "guest" or BY_NAME[name].guest != "no"
            }

        def current() -> tuple[str, list[str], bool, int]:
            """The target's state and the kinds of its latest sources, whether it is listed, and its sources."""
            [shown] = [one for one in ask(board, "read_history", "guest")["messages"] if one["message_id"] == target]
            assert shown == ask(board, "get_message", "guest")
            listed = [one["message_id"] for one in ask(board, "list_open_posts", "guest")["posts"]]
            sources = ask(board, "list_references", "guest")["references"]
            kinds = [one["kind"] for one in shown["referenced_by"]]
            return shown["resolution"]["state"], kinds, target in listed, len(sources)

        before = fixed()
        assert len(before) == 3 and current() == ("open", ["review"], True, 1)
        events: list[tuple[str, dict[str, Any], Any]] = [
            ("resolve", {"reply_to": target, "resolution": "resolve"}, ("resolved", ["review"], False, 1)),
            ("reopen", {"reply_to": target, "resolution": "reopen"}, ("open", ["review"], True, 1)),
            ("correct", {"references": [link("correction", target)]}, ("open", ["review", "correction"], True, 2)),
        ]
        for name, fields, after in events:
            post(name, **fields)
            assert fixed() == before, name
            assert current() == after, name
    finally:
        db.close()


# A page of multilingual posts costs less on the wire than Baton counts, because Baton counts escaped JSON. An entry
# of `list_references` holds only ids and names, so the text copy's indentation puts it above its count.
WIRE = {"read_history": 1.0, "list_open_posts": 1.0, "list_references": 1.5}
BOUND, POSTS = 6_000, 40


def oversize(name: str, result: dict[str, Any], items: list[dict[str, Any]], bound: int) -> str | None:
    """Why this MCP result is over a guest's page bound, or None. One item alone always arrives."""
    counted = sum(2 * len(json.dumps(item)) for item in items)
    # The whole result as compact UTF-8, with the structured copy and the text copy.
    wire = len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode())
    if len(items) <= 1 or (counted <= bound and wire <= WIRE[name] * bound):
        return None
    return f"{name} counts {counted} and encodes to {wire} bytes for {len(items)} items against {bound}"


def test_encoded_guest_pages_keep_the_bound_and_return_every_item_once(posting_host) -> None:
    host = posting_host
    bounded = [tool.name for tool in POLICIES if isinstance(tool.board, BoardRead) and tool.board.size == "guest_page"]
    assert bounded == list(WIRE), "say how a new bounded reader's encoded page compares with its count"

    def end_pages_at(bound: int) -> None:
        settings = replace(host.config.conversations, max_messages_per_hour=200, guest_history_page_bytes=bound)
        host.config = replace(host.config, conversations=settings)

    end_pages_at(BOUND)
    db = connect(host.config.db_path)
    try:
        made = conversations.create(
            db, host.config, actor="planner", title="Harbour", participants=["planner", "worker"]
        )
        thread = made["conversation_id"]
        target = say(db, host.config, "planner", thread, f"{WORD} 源🔎", resolution="open")["message_id"]
        for number in range(POSTS):
            tracked = {"resolution": "open", "references": [link("review", target)]}
            # One post among the small ones is over the bound by itself, so history gives it its own page.
            text = "x" * BOUND if number == POSTS // 2 else "源🔎" * 30
            say(db, host.config, "worker", thread, f"{number} {text}", **tracked)
    finally:
        db.close()
    board = Board(host.config, thread, target)

    async def scenario(client: Any) -> None:
        bound = host.config.conversations.guest_history_page_bytes

        async def fetch(name: str, arguments: dict[str, Any], role: str) -> tuple[dict[str, Any], dict[str, Any]]:
            asked = {"name": name, "arguments": arguments}
            result = (await rpc(client, host, "tools/call", asked, role=role))["result"]
            page = payload({"result": result})
            assert "structuredContent" in result and json.loads(result["content"][0]["text"]) == page, name
            return result, page

        for name in bounded:
            first = {**READS[name](board), "limit": 50}
            result, page = await fetch(name, first, "planner")
            whole = page[WALKS[name].items]
            # A persistent role's page is not held to the bound, which also shows that the check can fail.
            assert len(whole) >= POSTS and oversize(name, result, whole, bound), name

            async def call(arguments: dict[str, Any], name: str = name) -> dict[str, Any]:
                result, page = await fetch(name, arguments, "guest")
                over = oversize(name, result, page[WALKS[name].items], bound)
                assert over is None, over
                return page

            pages = await walk(name, first, call)
            assert [item for one in pages for item in one] == whole, f"{name} should return every item once, in order"
            assert (max(len(one) for one in pages) == 1) == (bound == 1), name

    dispatch(host, scenario)
    # Every item is now larger than the bound. Each still arrives, alone on its page.
    end_pages_at(1)
    dispatch(host, scenario)


@pytest.mark.parametrize("store", ["fresh", "upgraded"])
def test_added_links_add_no_work_to_a_read_of_a_post_with_no_link_or_a_rare_one(tmp_path, store) -> None:
    """Counted in SQLite's own steps, on a fresh database and on one upgraded from schema 29."""
    config = group_config(tmp_path, max_messages_per_hour=1000)
    config.data_dir.mkdir(mode=0o700)
    if store == "upgraded":
        raw = sqlite3.connect(config.db_path)
        raw.executescript((TESTS / "fixtures" / "schema_v29.sql").read_text())
        raw.close()
        config.db_path.chmod(0o600)
    db = connect(config.db_path)
    try:
        thread = start(db, config)
        absent, rare, other = (
            say(db, config, "orchestrator", thread, text, resolution="open")["message_id"]
            for text in ("no links", "one correction", "many links")
        )
        for kind in ("correction", "review"):
            say(db, config, "reviewer", thread, kind, references=[link(kind, rare)])
        reader = Agent(db, config, "assistant")
        reads: dict[str, Callable[[], Any]] = {
            "open posts": lambda: reader.open_posts(conversation_id=thread),
            "history without a link": lambda: reader.thread(thread).read(0, 1),
            "history with a rare link": lambda: reader.thread(thread).read(1, 1),
            "sources of a post with none": lambda: reader.references(absent, limit=1),
            "sources of a post with a rare one": lambda: reader.references(rare, limit=1),
            "exact read without a link": lambda: search.get_message(db, config, "assistant", absent),
            "exact read with a rare link": lambda: search.get_message(db, config, "assistant", rare),
        }
        before = {name: work(db, read) for name, read in reads.items()}
        for number in range(40):
            both = [link("review", rare), link("review", other)]
            say(db, config, "reviewer", thread, f"check {number}", references=both)
        assert "referenced_by" not in reads["exact read without a link"]()
        shown = reads["exact read with a rare link"]()["referenced_by"]
        assert [one["kind"] for one in shown] == list(messages.references.KINDS)
        for name, read in reads.items():
            # Walking the 40 new links would add well over a hundred steps.
            assert work(db, read) - before[name] <= 20, name
    finally:
        db.close()


def work(db: Any, read: Callable[[], Any]) -> int:
    """How many steps SQLite takes to run `read`, whose statements a first call has already prepared."""
    read()
    taken = [0]

    def step() -> int:
        taken[0] += 1
        return 0

    driver = db._driver_connection()
    driver.set_progress_handler(step, 1)
    try:
        read()
    finally:
        driver.set_progress_handler(None, 1)
    return taken[0]
