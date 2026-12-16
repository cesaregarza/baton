"""The optional read-only dashboard: a page per conversation, served by the host from its own store.

Everything here is synthetic: generic roles and a temporary data directory. The dashboard is off unless the
config enables it, binds only to loopback, shows what one configured viewer role may see, and reads the way
`read_history` does, so viewing marks nothing read and moves no cursor.
"""

from __future__ import annotations

import dataclasses
import http.client
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any

import pytest
from conftest import free_port

from baton import app as app_module
from baton import config as config_module
from baton import conversations, dashboard, messages
from baton.config import Config, ConfigError
from baton.database.store import connect

GROUP = ["orchestrator", "reviewer", "operator"]
OTHERS = ["orchestrator", "assistant"]
WAKE = {"wake": {"command": ["true"]}}
PAYLOAD = '<script>alert(1)</script><img src=x onerror="alert(2)">'
# The one script a thread page loads: the dashboard's own file, for its Copy button. No other page loads any.
COPY_SCRIPT = '<script src="/copy.js" defer></script>'


def view_config(
    tmp_path: Path,
    *,
    view_all: bool = False,
    dashboard_table: dict[str, Any] | None = None,
    conversations_enabled: bool = True,
    port: int = 8766,
) -> Config:
    """Five generic roles; `operator` is the dashboard's viewer, and sees every thread only with the flag."""
    table = (
        {"enabled": True, "viewer_role": "operator", "listen_port": port}
        if dashboard_table is None
        else dashboard_table
    )
    return config_module.parse(
        {
            "host": {"public_url": "http://127.0.0.1:8765", "data_dir": str(tmp_path / "data")},
            "roles": {
                "orchestrator": {"can_create_conversations": True, "can_manage_participants": True, **WAKE},
                "reviewer": WAKE,
                "assistant": WAKE,
                "outsider": WAKE,
                "operator": {"can_view_all_conversations": view_all, "display_only": True},
                "person": {"human": True, "can_create_conversations": True},
            },
            "conversations": {"enabled": conversations_enabled},
            "dashboard": table,
        }
    )


def seeded(config: Config) -> tuple[str, str]:
    """One conversation the viewer is in and one it isn't, each with a message."""
    conn = connect(config.db_path)
    try:
        mine = conversations.create(conn, config, actor="orchestrator", title="Release plan", participants=GROUP)[
            "conversation_id"
        ]
        theirs = conversations.create(
            conn, config, actor="orchestrator", title="Private side thread", participants=OTHERS
        )["conversation_id"]
        conversations.send(conn, config, sender="orchestrator", conversation_id=mine, text="plan is drafted")
        conversations.send(conn, config, sender="assistant", conversation_id=theirs, text="side thread words")
    finally:
        conn.close()
    return mine, theirs


def get(config: Config, target: str, *, method: str = "GET", host: str | None = None) -> Any:
    own = f"127.0.0.1:{config.dashboard.listen_port}"
    return dashboard.respond(config, method, target, own if host is None else host)


def text(response: Any) -> str:
    return response.body.decode()


def snapshot(config: Config) -> dict[str, list[tuple[Any, ...]]]:
    """Every row of every table, so a test can show a page view wrote nothing at all."""
    conn = sqlite3.connect(config.db_path)
    try:
        tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        return {table: sorted(conn.execute(f"SELECT * FROM {table}").fetchall(), key=repr) for table in tables}
    finally:
        conn.close()


# Off by default, loopback only ---------------------------------------------------------------------------


def test_the_dashboard_is_off_by_default_and_serves_nothing(tmp_path) -> None:
    plain = config_module.parse(
        {"host": {"public_url": "http://127.0.0.1:8765", "data_dir": str(tmp_path / "data")}, "roles": {"worker": {}}}
    )
    assert plain.dashboard.enabled is False
    assert dashboard.server(plain) is None
    switched_off = view_config(tmp_path, dashboard_table={"enabled": False, "viewer_role": "operator"})
    assert dashboard.server(switched_off) is None


def test_serve_starts_the_dashboard_only_when_enabled(tmp_path, monkeypatch) -> None:
    """The host's `serve` runs the dashboard beside the MCP server when, and only when, the config enables it."""
    seen: dict[str, Any] = {}

    def fake_run(app: Any, host: str, port: int, **kwargs: Any) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", seen["port"], timeout=5)
        try:
            conn.request("GET", "/")
            seen["status"] = conn.getresponse().status
        except OSError as error:
            seen["status"] = type(error).__name__
        finally:
            conn.close()

    monkeypatch.setattr(app_module.uvicorn, "run", fake_run)
    seen["port"] = free_port()
    app_module.serve(view_config(tmp_path / "on", port=seen["port"]))
    assert seen["status"] == 200
    seen["port"] = free_port()
    app_module.serve(
        view_config(
            tmp_path / "off",
            port=seen["port"],
            dashboard_table={"enabled": False, "viewer_role": "operator", "listen_port": seen["port"]},
        )
    )
    assert seen["status"] == "ConnectionRefusedError"


def test_it_binds_to_loopback_by_default_and_refuses_any_other_address(tmp_path) -> None:
    config = view_config(tmp_path, port=free_port())
    assert config.dashboard.listen_host == "127.0.0.1"
    server = dashboard.server(config)
    try:
        assert server.server_address[0] == "127.0.0.1"
    finally:
        server.server_close()
    for address in ("0.0.0.0", "::", "192.0.2.10", "example.test"):
        with pytest.raises(ConfigError, match="dashboard.listen_host"):
            view_config(tmp_path, dashboard_table={"enabled": True, "viewer_role": "operator", "listen_host": address})


@pytest.mark.parametrize(
    ("table", "conversations_enabled", "field"),
    [
        ({"enabled": True}, True, "dashboard.viewer_role"),
        ({"enabled": True, "viewer_role": "nobody"}, True, "dashboard.viewer_role"),
        ({"enabled": True, "viewer_role": "operator"}, False, "conversations.enabled"),
        ({"enabled": "true", "viewer_role": "operator"}, True, "dashboard.enabled"),
        ({"enabled": True, "viewer_role": "operator", "listen_port": 0}, True, "dashboard.listen_port"),
    ],
)
def test_an_enabled_dashboard_needs_a_configured_viewer_and_conversations(
    tmp_path, table, conversations_enabled, field
) -> None:
    with pytest.raises(ConfigError, match=re.escape(field)):
        view_config(tmp_path, dashboard_table=table, conversations_enabled=conversations_enabled)


def test_the_view_all_flag_is_a_strict_boolean_and_off_by_default(tmp_path) -> None:
    assert view_config(tmp_path).roles["operator"].can_view_all_conversations is False
    with pytest.raises(ConfigError, match="roles.operator.can_view_all_conversations"):
        config_module.parse(
            {
                "host": {"public_url": "http://127.0.0.1:8765", "data_dir": str(tmp_path / "data")},
                "roles": {"operator": {"can_view_all_conversations": "yes"}},
            }
        )


# Visibility ----------------------------------------------------------------------------------------------


def test_a_viewer_sees_only_the_conversations_it_is_in(tmp_path) -> None:
    config = view_config(tmp_path)
    mine, theirs = seeded(config)
    index = text(get(config, "/"))
    assert "Release plan" in index and f"/c/{mine}" in index
    assert "Private side thread" not in index and theirs not in index
    page = get(config, f"/c/{mine}")
    assert page.status == 200 and "plan is drafted" in text(page)
    hidden = get(config, f"/c/{theirs}")
    assert hidden.status == 404
    assert "side thread words" not in text(hidden) and "Private side thread" not in text(hidden)


def test_only_the_explicit_flag_shows_every_conversation(tmp_path) -> None:
    config = view_config(tmp_path, view_all=True)
    mine, theirs = seeded(config)
    index = text(get(config, "/"))
    assert "Release plan" in index and "Private side thread" in index
    assert "side thread words" in text(get(config, f"/c/{theirs}"))
    assert "plan is drafted" in text(get(config, f"/c/{mine}"))


def test_a_viewer_sees_its_own_conversation_from_its_join_point_like_read_history(tmp_path) -> None:
    config = view_config(tmp_path)
    conn = connect(config.db_path)
    try:
        cid = conversations.create(
            conn, config, actor="orchestrator", title="Joined late", participants=["orchestrator", "reviewer"]
        )["conversation_id"]
        conversations.send(conn, config, sender="reviewer", conversation_id=cid, text="before the viewer joined")
        conversations.add(conn, config, cid, "operator", actor="orchestrator")
        conversations.send(conn, config, sender="reviewer", conversation_id=cid, text="after the viewer joined")
    finally:
        conn.close()
    page = text(get(config, f"/c/{cid}"))
    assert "after the viewer joined" in page and "before the viewer joined" not in page


# Read-only and bookmark-neutral --------------------------------------------------------------------------


def test_viewing_moves_no_cursor_and_writes_nothing(tmp_path) -> None:
    config = view_config(tmp_path, view_all=True)
    mine, theirs = seeded(config)
    # The viewer is not a person, so only a post naming it reaches its mailbox for a view to leave unread.
    conn = connect(config.db_path)
    try:
        conversations.send(
            conn, config, sender="orchestrator", conversation_id=mine, text="for the viewer", attention=["operator"]
        )
    finally:
        conn.close()
    before = snapshot(config)
    for target in ("/", f"/c/{mine}", f"/c/{theirs}", f"/c/{mine}?after_seq=0", "/style.css", "/missing"):
        get(config, target)
    assert snapshot(config) == before
    conn = connect(config.db_path)
    try:
        unread = messages.read(conn, "operator")
        assert [m["text"] for m in unread["messages"]] == ["for the viewer"]
    finally:
        conn.close()


def test_there_are_no_write_endpoints(tmp_path) -> None:
    config = view_config(tmp_path, view_all=True)
    mine, _ = seeded(config)
    before = snapshot(config)
    for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
        for target in ("/", f"/c/{mine}", "/c", "/send", "/api/messages"):
            response = get(config, target, method=method)
            assert response.status == 405, (method, target)
            assert response.headers["Allow"] == "GET, HEAD", (method, target)
        assert snapshot(config) == before, method


def test_a_request_for_another_host_name_is_refused(tmp_path) -> None:
    """DNS rebinding: a page on another site can resolve its own name to loopback, but can't fake the Host."""
    config = view_config(tmp_path)
    seeded(config)
    for host in ("attacker.example:8766", "127.0.0.1.attacker.example", "", "localhost:9999"):
        response = get(config, "/", host=host)
        assert response.status == 421
        assert "Release plan" not in text(response)
    for host in ("127.0.0.1:8766", "localhost:8766"):
        assert get(config, "/", host=host).status == 200


# Rendering -----------------------------------------------------------------------------------------------


def test_message_text_title_and_relayed_words_render_inert(tmp_path) -> None:
    config = view_config(tmp_path)
    conn = connect(config.db_path)
    try:
        cid = conversations.create(conn, config, actor="orchestrator", title=f"title {PAYLOAD}", participants=GROUP)[
            "conversation_id"
        ]
        conversations.send(
            conn,
            config,
            sender="orchestrator",
            conversation_id=cid,
            text=f"text {PAYLOAD}",
            relayed=[{"source": f"source {PAYLOAD}", "at": "2026-10-29T08:00:00+00:00", "text": f"relayed {PAYLOAD}"}],
        )
    finally:
        conn.close()
    for target in ("/", f"/c/{cid}"):
        body = text(get(config, target)).replace(COPY_SCRIPT, "")
        assert "<script" not in body and "<img" not in body
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body


def test_every_response_carries_a_strict_csp_and_the_pages_load_nothing_from_elsewhere(tmp_path) -> None:
    config = view_config(tmp_path)
    mine, _ = seeded(config)
    responses = [get(config, target) for target in ("/", f"/c/{mine}", "/style.css", "/missing")]
    responses.append(get(config, "/", method="POST"))
    responses.append(get(config, "/", host="attacker.example"))
    for response in responses:
        policy = response.headers["Content-Security-Policy"]
        directives = dict(part.strip().split(" ", 1) for part in policy.split(";") if part.strip())
        assert directives["default-src"] == "'none'"
        # Only the thread page may run a script, and then only the dashboard's own (see test_dashboard_copy).
        assert directives.get("script-src", "'none'") == ("'self'" if response is responses[1] else "'none'")
        assert directives["style-src"] == "'self'"
        assert directives["frame-ancestors"] == "'none'"
        assert directives["form-action"] == "'none'"
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["X-Frame-Options"] == "DENY"
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers["Referrer-Policy"] == "no-referrer"
    for response in responses[:2]:
        body = text(response).replace(COPY_SCRIPT, "")
        assert "<script" not in body and "<form" not in body and "<textarea" not in body
        links = re.findall(r"""(?:src|href)\s*=\s*["']?([^"'\s>]*)""", body)
        assert links and all(link.startswith("/") and not link.startswith("//") for link in links), links


def test_no_response_grants_another_origin_access(tmp_path) -> None:
    """No CORS headers anywhere, preflight included: a page on another site can't read a response."""
    config = view_config(tmp_path, view_all=True)
    mine, _ = seeded(config)
    for method in ("GET", "HEAD", "OPTIONS", "POST"):
        for target in ("/", f"/c/{mine}", "/style.css", "/missing"):
            response = get(config, target, method=method)
            granted = [name for name in response.headers if name.lower().startswith("access-control-")]
            assert granted == [], (method, target, granted)


def test_relayed_entries_and_participant_notices_render_apart_from_the_senders_text(tmp_path) -> None:
    config = view_config(tmp_path)
    conn = connect(config.db_path)
    try:
        cid = conversations.create(conn, config, actor="orchestrator", title="Relay check", participants=GROUP)[
            "conversation_id"
        ]
        conversations.send(
            conn,
            config,
            sender="orchestrator",
            conversation_id=cid,
            text="my own words",
            relayed=[{"source": "a person", "at": "2026-10-29T08:00:00+00:00", "text": "their exact words"}],
        )
        conversations.add(conn, config, cid, "assistant", actor="orchestrator")
    finally:
        conn.close()
    body = text(get(config, f"/c/{cid}"))
    own = re.search(r'<p class="text">(.*?)</p>', body, re.S)
    assert own and own.group(1) == "my own words"
    relayed = re.search(r'<blockquote class="relayed">(.*?)</blockquote>', body, re.S)
    assert relayed and "their exact words" in relayed.group(1) and "a person" in relayed.group(1)
    assert "my own words" not in relayed.group(1)
    assert '<span class="badge agent">agent</span>' in body and '<span class="role">orchestrator</span>' in body
    notice = re.search(r'<li class="notice">(.*?)</li>', body, re.S)
    assert notice and "assistant" in notice.group(1) and "added" in notice.group(1)
    assert "their exact words" not in notice.group(1)


def test_a_real_loopback_server_serves_the_pages(tmp_path) -> None:
    config = view_config(tmp_path, port=free_port())
    mine, _ = seeded(config)
    server = dashboard.server(config)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        for method, target, status in (("GET", f"/c/{mine}", 200), ("HEAD", "/", 200), ("POST", "/", 405)):
            conn = http.client.HTTPConnection("127.0.0.1", config.dashboard.listen_port, timeout=5)
            conn.request(method, target)
            response = conn.getresponse()
            body = response.read()
            assert response.status == status
            assert "default-src 'none'" in response.getheader("Content-Security-Policy")
            if method == "GET":
                assert b"plan is drafted" in body
            if method == "HEAD":
                assert body == b""
            conn.close()
    finally:
        server.shutdown()
        server.server_close()


# Paging and query input (reviewer findings on d4823b47) ---------------------------------------------------


def test_a_byte_limited_page_still_links_onward_and_the_links_reach_every_message_once(tmp_path) -> None:
    """History pages end at a byte budget as well as a row count: six large messages need more than one page."""
    config = view_config(tmp_path)
    conn = connect(config.db_path)
    try:
        cid = conversations.create(conn, config, actor="orchestrator", title="Large messages", participants=GROUP)[
            "conversation_id"
        ]
        for number in range(1, 7):
            conversations.send(
                conn, config, sender="orchestrator", conversation_id=cid, text=f"message {number} " + "x" * 60_000
            )
    finally:
        conn.close()
    seen: list[int] = []
    target, pages = f"/c/{cid}", 0
    while target is not None:
        pages += 1
        assert pages <= 6, "the links never stop"
        body = text(get(config, target))
        seen += [int(seq) for seq in re.findall(r"· #(\d+)</div>", body)]
        onward = re.search(r'<a href="(/c/[^"]+\?after_seq=\d+)">Later messages</a>', body)
        target = onward.group(1) if onward else None
    assert pages > 1
    assert seen == [1, 2, 3, 4, 5, 6]


def test_the_last_page_has_no_onward_link(tmp_path) -> None:
    config = view_config(tmp_path)
    mine, _ = seeded(config)
    assert "Later messages" not in text(get(config, f"/c/{mine}"))


def test_after_seq_must_be_an_ascii_decimal_within_64_bits(tmp_path) -> None:
    config = view_config(tmp_path)
    mine, _ = seeded(config)
    before = snapshot(config)
    for value in ("%C2%B2", "9223372036854775808", "-1", "", "abc", "1e3", "%201", "0x10", "%EF%BC%91"):
        response = get(config, f"/c/{mine}?after_seq={value}")
        assert response.status == 400, value
        assert response.headers["Content-Security-Policy"].startswith("default-src 'none'"), value
        assert response.headers["X-Frame-Options"] == "DENY", value
        assert "Traceback" not in text(response) and "Error" not in text(response), value
        assert snapshot(config) == before, value


def test_after_seq_accepts_the_largest_64_bit_value(tmp_path) -> None:
    config = view_config(tmp_path)
    mine, _ = seeded(config)
    response = get(config, f"/c/{mine}?after_seq=9223372036854775807")
    assert response.status == 200
    assert "plan is drafted" not in text(response)


# Threads and authorship (after merging reply_to and author_kind) ------------------------------------------


def thread(config: Config) -> tuple[str, dict[str, str]]:
    """A parent with a reply, a reply to that reply, and a separate top-level message."""
    conn = connect(config.db_path)
    try:
        cid = conversations.create(conn, config, actor="orchestrator", title="Threads", participants=GROUP)[
            "conversation_id"
        ]
        ids = {
            "parent": conversations.send(conn, config, sender="orchestrator", conversation_id=cid, text="parent words")[
                "message_id"
            ]
        }
        ids["reply"] = conversations.send(
            conn, config, sender="reviewer", conversation_id=cid, text="reply words", reply_to=ids["parent"]
        )["message_id"]
        ids["nested"] = conversations.send(
            conn, config, sender="orchestrator", conversation_id=cid, text="reply to the reply", reply_to=ids["reply"]
        )["message_id"]
        ids["other"] = conversations.send(conn, config, sender="reviewer", conversation_id=cid, text="a new topic")[
            "message_id"
        ]
    finally:
        conn.close()
    return cid, ids


def item(body: str, words: str) -> str:
    """The rendered list item for the message containing `words`, with everything nested inside it."""
    start = body.rindex('<li class="message"', 0, body.index(words))
    depth = 0
    for tag in re.finditer(r"<(/?)li\b[^>]*>", body[start:]):
        depth += -1 if tag.group(1) else 1
        if depth == 0:
            return body[start : start + tag.end()]
    raise AssertionError("unclosed list item")


@pytest.mark.parametrize("view_all", [False, True])
def test_replies_nest_under_their_parent(tmp_path, view_all) -> None:
    config = view_config(tmp_path, view_all=view_all)
    cid, _ = thread(config)
    body = text(get(config, f"/c/{cid}"))
    parent, reply = item(body, "parent words"), item(body, "reply words")
    assert "reply words" in parent and "reply to the reply" in parent
    assert '<ul class="replies">' in parent
    assert "reply to the reply" in reply
    assert "a new topic" not in parent
    assert body.index(item(body, "a new topic")) >= body.index(parent) + len(parent)


def test_a_reply_whose_parent_the_viewer_cannot_see_shows_parent_unavailable_and_nothing_of_it(tmp_path) -> None:
    config = view_config(tmp_path)
    conn = connect(config.db_path)
    try:
        cid = conversations.create(
            conn, config, actor="orchestrator", title="Joined later", participants=["orchestrator", "reviewer"]
        )["conversation_id"]
        hidden = conversations.send(conn, config, sender="reviewer", conversation_id=cid, text="hidden parent words")[
            "message_id"
        ]
        conversations.add(conn, config, cid, "operator", actor="orchestrator")
        conversations.send(
            conn, config, sender="orchestrator", conversation_id=cid, text="answering it", reply_to=hidden
        )
    finally:
        conn.close()
    body = text(get(config, f"/c/{cid}"))
    assert "hidden parent words" not in body
    answer = item(body, "answering it")
    assert "answering it" in answer
    marker = re.search(r'<p class="reply-to unavailable">(.*?)</p>', answer)
    assert marker and marker.group(1) == "parent unavailable"
    assert "reviewer" not in answer and hidden not in body
    # A viewer allowed every conversation can see that parent, so there the same reply nests under it.
    operator = dataclasses.replace(config.roles["operator"], can_view_all_conversations=True)
    everyone = dataclasses.replace(config, roles={**config.roles, "operator": operator})
    body = text(get(everyone, f"/c/{cid}"))
    assert "parent unavailable" not in body
    assert "answering it" in item(body, "hidden parent words")


def test_the_badge_follows_the_stored_author_kind_and_a_notice_shows_none(tmp_path) -> None:
    config = view_config(tmp_path)
    conn = connect(config.db_path)
    try:
        cid = conversations.create(
            conn, config, actor="person", title="Mixed authors", participants=["person", "orchestrator", "operator"]
        )["conversation_id"]
        conversations.send(conn, config, sender="person", conversation_id=cid, text="written by a person")
        conversations.send(conn, config, sender="orchestrator", conversation_id=cid, text="written by an agent")
        conversations.add(conn, config, cid, "reviewer", actor="orchestrator")
    finally:
        conn.close()
    body = text(get(config, f"/c/{cid}"))

    def entry(words: str) -> str:
        return re.search(r'<li class="message"[^>]*>(?:(?!</li>).)*?' + words + r".*?</li>", body, re.S).group(0)

    human, agent = entry("written by a person"), entry("written by an agent")
    assert '<span class="badge human">human</span>' in human and "badge agent" not in human
    assert '<span class="badge agent">agent</span>' in agent and "badge human" not in agent
    notice = re.search(r'<li class="notice">(.*?)</li>', body, re.S).group(1)
    assert "badge" not in notice


def test_a_reply_whose_parent_is_on_an_earlier_page_names_it(tmp_path) -> None:
    config = view_config(tmp_path)
    conn = connect(config.db_path)
    try:
        cid = conversations.create(conn, config, actor="orchestrator", title="Long thread", participants=GROUP)[
            "conversation_id"
        ]
        first = conversations.send(
            conn, config, sender="orchestrator", conversation_id=cid, text="first " + "x" * 60_000
        )["message_id"]
        for number in range(2, 6):
            conversations.send(
                conn, config, sender="orchestrator", conversation_id=cid, text=f"filler {number} " + "x" * 60_000
            )
        conversations.send(conn, config, sender="reviewer", conversation_id=cid, text="late answer", reply_to=first)
    finally:
        conn.close()
    first_page = text(get(config, f"/c/{cid}"))
    assert "late answer" not in first_page
    onward = re.search(r'<a href="(/c/[^"]+\?after_seq=\d+)">Later messages</a>', first_page).group(1)
    answer = item(text(get(config, onward)), "late answer")
    marker = re.search(r'<p class="reply-to">(.*?)</p>', answer)
    assert marker and marker.group(1).startswith("in reply to ") and ">#1</a>" in marker.group(1)
