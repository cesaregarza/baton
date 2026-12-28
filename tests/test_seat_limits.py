"""Review findings on the seat: every message reachable by paging, bad input refused cleanly, limits that hold."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from seat_helpers import (
    agent_says,
    conversation,
    get,
    hidden,
    log_in,
    make_seat_host,
    post,
    stored_by_seat,
)

try:
    from baton import seat
except ImportError:  # written before the module: each test then fails on its own instead of the whole run stopping
    seat = None  # type: ignore[assignment]


@pytest.fixture
def room(tmp_path: Path):
    host = make_seat_host(tmp_path)
    cid = conversation(host)
    _, cookies = log_in(host.config, host.seat_token)
    return host, cid, cookies


def _form(host, cid, cookies) -> dict[str, str]:
    page = get(host.config, f"/seat/c/{cid}", cookies=cookies)
    return {"csrf": hidden(page.body, "csrf"), "request_id": hidden(page.body, "request_id")}


@pytest.mark.parametrize(
    ("first", "same_visitor", "other"),
    [
        ("192.0.2.1", "::ffff:192.0.2.1", "192.0.2.2"),
        ("2001:db8:1:2::1", "2001:db8:1:2:abcd::42", "2001:db8:1:3::1"),
    ],
)
def test_signup_form_limits_leave_room_for_other_visitors_and_expire(tmp_path, monkeypatch, first, same_visitor, other):
    from seat_helpers import SEAT_HOST

    from baton import signup
    from baton.database import connection

    host = make_seat_host(tmp_path)
    cfg = host.reload(host.path.read_text() + "\n[signup]\nenabled=true\n")
    with connection(cfg.db_path) as conn:
        signup.issue(conn, cfg, "orchestrator", None, 2, 1)
        assert 0 < seat.MAX_SOURCE_PRE < seat.MAX_GROUP_PRE == 200
        monkeypatch.setattr(seat, "MAX_GROUP_PRE", 8)
        monkeypatch.setattr(seat, "MAX_SOURCE_PRE", 4)
        paths = ("/seat/join", "/seat/sign-in", "/seat/reset", "/seat/login")

        def visit(path, address, peer="127.0.0.1"):
            headers = [("Host", SEAT_HOST), ("X-Forwarded-For", address)]
            return seat.respond(cfg, "GET", path, headers, b"", peer=peer)

        for path in paths:
            assert visit(path, first).status == 200
        for path in paths:
            refused = visit(path, same_visitor)
            assert refused.status == 429 and not refused.cookies
            assert visit(path, other, peer=first).status == 429
            assert visit(path, other, peer="::1").status == 200
        assert visit(paths[0], "192.0.2.3").status == 429
        assert conn.execute("SELECT COUNT(*) FROM seat_prelogin").one()[0] == 8
        now = seat._now()
        monkeypatch.setattr(seat, "_now", lambda: now + seat.PRE_TTL + 1)
        assert visit(paths[0], first).status == 200


def test_a_byte_limited_history_page_links_to_the_rest(room) -> None:
    host, cid, cookies = room
    for n in range(9):
        agent_says(host, cid, f"long {n:02d} " + "x" * 30_000)
    seen, target = set(), f"/seat/c/{cid}"
    for page_number in range(9):
        body = get(host.config, target, cookies=cookies).body.decode()
        shown = {n for n in range(9) if f"long {n:02d} " in body}
        if page_number == 0:
            assert 0 < len(shown) < 9, "the first page must cross the real byte limit"
        assert seen.isdisjoint(shown), (target, shown, seen)
        seen |= shown
        marker = f'href="/seat/c/{cid}?after_seq='
        newer = [part.split('"')[0] for part in body.split(marker)[1:] if part.split("</a>")[0].endswith('">Newer')]
        if not newer:
            break
        target = f"/seat/c/{cid}?after_seq={newer[0]}"
    assert seen == set(range(9))


def test_non_ascii_csrf_values_are_refused_not_raised(room) -> None:
    host, cid, cookies = room
    for value in ("é", "ñ" * 64, " "):
        fields = _form(host, cid, cookies) | {"text": "hi", "csrf": value}
        response = post(host.config, f"/seat/c/{cid}/send", fields, cookies=cookies)
        assert response.status == 403, repr(value)
        assert stored_by_seat(host) == [], repr(value)


def test_a_non_ascii_pre_login_value_is_refused_not_raised(room) -> None:
    host, _, _ = room
    form = get(host.config, "/seat/login")
    pre = [c.split(";", 1)[0].split("=", 1)[1] for c in form.cookies if c.startswith(seat.PRE_COOKIE + "=")][0]
    response = post(
        host.config, "/seat/login", {"token": host.seat_token, "pre": "é" + pre}, cookies={seat.PRE_COOKIE: pre}
    )
    assert response.status == 403


def test_a_cursor_past_sqlite_range_is_a_client_error(room) -> None:
    host, cid, cookies = room
    assert get(host.config, f"/seat/c/{cid}?after_seq={2**63}", cookies=cookies).status == 400


def test_the_hourly_quota_holds_when_two_sends_overlap(room, monkeypatch) -> None:
    """With one quota slot left, an overlapping second send cannot use the first send's reserved slot."""
    host, cid, cookies = room
    monkeypatch.setattr(seat, "SENDS_PER_HOUR", 3)
    for n in range(2):
        post(host.config, f"/seat/c/{cid}/send", _form(host, cid, cookies) | {"text": f"early {n}"}, cookies=cookies)
    first, second = _form(host, cid, cookies), _form(host, cid, cookies)
    real_send = seat.conversations.send
    overlapped = []

    def send_with_a_second_arriving(*args, **kwargs):
        if not overlapped:  # the second request lands after the first passed its check, before it is stored
            overlapped.append(None)
            overlapped[0] = post(host.config, f"/seat/c/{cid}/send", second | {"text": "second"}, cookies=cookies)
        return real_send(*args, **kwargs)

    monkeypatch.setattr(seat.conversations, "send", send_with_a_second_arriving)
    accepted = post(host.config, f"/seat/c/{cid}/send", first | {"text": "first"}, cookies=cookies)
    assert accepted.status == 303
    [refused] = overlapped
    assert refused.status == 429 and hidden(refused.body, "request_id") == second["request_id"]
    assert b"second" in refused.body
    assert [row[2] for row in stored_by_seat(host)] == ["early 0", "early 1", "first"]


def test_a_refused_send_frees_its_place_in_the_quota(room, monkeypatch) -> None:
    host, cid, cookies = room
    monkeypatch.setattr(seat, "SENDS_PER_HOUR", 1)
    bad = _form(host, cid, cookies) | {"text": "to nowhere", "reply_to": "msg_000000000000000000000000"}
    assert post(host.config, f"/seat/c/{cid}/send", bad, cookies=cookies).status == 400
    good = _form(host, cid, cookies) | {"text": "counted"}
    assert post(host.config, f"/seat/c/{cid}/send", good, cookies=cookies).status == 303


def test_a_resubmitted_form_is_not_counted_twice(room, monkeypatch) -> None:
    host, cid, cookies = room
    monkeypatch.setattr(seat, "SENDS_PER_HOUR", 1)
    fields = _form(host, cid, cookies) | {"text": "once"}
    assert post(host.config, f"/seat/c/{cid}/send", fields, cookies=cookies).status == 303
    assert post(host.config, f"/seat/c/{cid}/send", fields, cookies=cookies).status == 303
    assert len(stored_by_seat(host)) == 1


def _rows(host, *, ended: bool = False) -> int:
    """Form ids still live, which the bound is on; or, with `ended`, those that ended, which are kept."""
    conn = sqlite3.connect(host.config.db_path)
    return conn.execute(
        f"SELECT COUNT(*) FROM seat_requests WHERE ended_at IS {'NOT ' if ended else ''}NULL"
    ).fetchone()[0]


def test_form_ids_kept_per_session_never_pass_the_bound(room, monkeypatch) -> None:
    host, cid, cookies = room
    monkeypatch.setattr(seat, "MAX_REQUESTS", 4)
    monkeypatch.setattr(seat, "SENDS_PER_HOUR", 2)
    for n in range(2):
        post(host.config, f"/seat/c/{cid}/send", _form(host, cid, cookies) | {"text": f"m{n}"}, cookies=cookies)
    for _ in range(4):
        get(host.config, f"/seat/c/{cid}", cookies=cookies)
    assert _rows(host) <= 4 and _rows(host, ended=True) > 0, "the bound ends form ids and keeps them"
    assert len(stored_by_seat(host)) == 2
    # the latest form still works after the trimming
    assert (
        post(host.config, f"/seat/c/{cid}/send", _form(host, cid, cookies) | {"text": "late"}, cookies=cookies).status
        == 429
    )  # the quota, not a lost binding


def test_form_ids_in_all_never_pass_the_bound(tmp_path: Path, monkeypatch) -> None:
    host = make_seat_host(tmp_path)
    cid = conversation(host)
    monkeypatch.setattr(seat, "MAX_REQUESTS", 3)
    monkeypatch.setattr(seat, "MAX_SESSIONS", 2)
    for _ in range(3):
        _, cookies = log_in(host.config, host.seat_token)
        for _ in range(3):
            get(host.config, f"/seat/c/{cid}", cookies=cookies)
    assert _rows(host) <= 2 * 3 and _rows(host, ended=True) > 0


def test_pages_keep_the_origin_on_same_origin_form_posts(room) -> None:
    """Under `no-referrer` Chromium sends `Origin: null` on a form post, which the exact Origin check refuses."""
    host, cid, cookies = room
    for page in (get(host.config, "/seat/login"), get(host.config, f"/seat/c/{cid}", cookies=cookies)):
        assert page.headers["Referrer-Policy"] == "same-origin"


def test_each_inbox_item_names_its_conversation(room) -> None:
    host, cid, cookies = room
    other = conversation(host, title="Weekly notes")
    agent_says(host, cid, "from the first")
    agent_says(host, other, "from the second")
    body = get(host.config, "/seat/inbox", cookies=cookies).body.decode()
    first, second = body.index("from the first"), body.index("from the second")
    assert body.rfind("Example", 0, first) > body.rfind("</li>", 0, first)
    assert body.rfind("Weekly notes", 0, second) > body.rfind("</li>", 0, second)


def test_sends_older_than_the_hour_are_trimmed_too(room, monkeypatch) -> None:
    host, cid, cookies = room
    monkeypatch.setattr(seat, "MAX_REQUESTS", 4)
    for n in range(2):
        post(host.config, f"/seat/c/{cid}/send", _form(host, cid, cookies) | {"text": f"m{n}"}, cookies=cookies)
    start = seat._now()
    # Keep the session active across its one-hour idle timeout while the sends age out of quota.
    for minutes in (50, 100):
        monkeypatch.setattr(seat, "_now", lambda m=minutes: start + m * 60)
        assert get(host.config, "/seat/", cookies=cookies).status == 200
    for _ in range(4):
        get(host.config, f"/seat/c/{cid}", cookies=cookies)
    assert _rows(host) <= 4 and _rows(host, ended=True) > 0


def test_a_retry_that_stores_while_its_failed_twin_releases_is_still_counted(room, monkeypatch) -> None:
    """At the quota's last place: attempt A (a bad parent) reserves it; the corrected retry B, same form id, passes
    its check while A holds it; A fails and gives the place back; then B stores. B must still count, so the next
    new form is refused."""
    import threading

    host, cid, cookies = room
    monkeypatch.setattr(seat, "SENDS_PER_HOUR", 2)
    post(host.config, f"/seat/c/{cid}/send", _form(host, cid, cookies) | {"text": "one"}, cookies=cookies)
    form = _form(host, cid, cookies)
    real_send = seat.conversations.send
    b_waiting, a_done, results = threading.Event(), threading.Event(), {}

    def send(*args, **kwargs):
        if threading.current_thread().name == "retry":
            b_waiting.set()
            a_done.wait(30)  # B has passed its check; it stores only after A has failed and released
            return real_send(*args, **kwargs)
        retry = threading.Thread(
            name="retry",
            target=lambda: results.setdefault(
                "b", post(host.config, f"/seat/c/{cid}/send", form | {"text": "two"}, cookies=cookies)
            ),
        )
        retry.start()
        b_waiting.wait(30)
        results["retry"] = retry
        return real_send(*args, **kwargs)  # A: its parent doesn't exist, so this raises and stores nothing

    monkeypatch.setattr(seat.conversations, "send", send)
    a = post(
        host.config,
        f"/seat/c/{cid}/send",
        form | {"text": "two", "reply_to": "msg_000000000000000000000000"},
        cookies=cookies,
    )
    a_done.set()
    results["retry"].join(30)
    monkeypatch.setattr(seat.conversations, "send", real_send)
    assert a.status == 400 and results["b"].status == 303
    assert [row[2] for row in stored_by_seat(host)] == ["one", "two"]
    third = post(host.config, f"/seat/c/{cid}/send", _form(host, cid, cookies) | {"text": "three"}, cookies=cookies)
    assert third.status == 429 and len(stored_by_seat(host)) == 2


def test_a_new_form_cannot_take_a_place_still_held_by_a_retry_in_flight(room, monkeypatch) -> None:
    """A reserves the last place and fails while its retry B is still in flight; a new form C arriving then is
    refused, because B still holds the place; B stores. The hour ends at the quota, never past it."""
    import threading

    host, cid, cookies = room
    monkeypatch.setattr(seat, "SENDS_PER_HOUR", 2)
    post(host.config, f"/seat/c/{cid}/send", _form(host, cid, cookies) | {"text": "one"}, cookies=cookies)
    form, other = _form(host, cid, cookies), _form(host, cid, cookies)
    real_send = seat.conversations.send
    b_waiting, a_done, results = threading.Event(), threading.Event(), {}

    def send(*args, **kwargs):
        if threading.current_thread().name == "retry":
            b_waiting.set()
            a_done.wait(30)
            return real_send(*args, **kwargs)
        if kwargs.get("text") == "three":
            return real_send(*args, **kwargs)
        retry = threading.Thread(
            name="retry",
            target=lambda: results.setdefault(
                "b", post(host.config, f"/seat/c/{cid}/send", form | {"text": "two"}, cookies=cookies)
            ),
        )
        retry.start()
        b_waiting.wait(30)
        results["retry"] = retry
        return real_send(*args, **kwargs)

    monkeypatch.setattr(seat.conversations, "send", send)
    a = post(
        host.config,
        f"/seat/c/{cid}/send",
        form | {"text": "two", "reply_to": "msg_000000000000000000000000"},
        cookies=cookies,
    )
    c = post(host.config, f"/seat/c/{cid}/send", other | {"text": "three"}, cookies=cookies)
    a_done.set()
    results["retry"].join(30)
    assert (a.status, c.status, results["b"].status) == (400, 429, 303)
    assert [row[2] for row in stored_by_seat(host)] == ["one", "two"]
