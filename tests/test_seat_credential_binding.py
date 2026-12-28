"""A seat session is bound to the exact token it logged in with, and checked again on every request."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest
from seat_helpers import SESSION_COOKIE, get, log_in, make_seat_host, seat_config_text

from baton import auth
from baton.auth import new_token


@pytest.fixture
def seat_host(tmp_path: Path):
    return make_seat_host(tmp_path)


def test_the_seat_token_opens_a_session(seat_host) -> None:
    response, cookies = log_in(seat_host.config, seat_host.seat_token)
    assert response.status == 303 and cookies
    assert get(seat_host.config, "/seat/", cookies=cookies).status == 200


@pytest.mark.parametrize("which", ["agent", "garbage", "empty"])
def test_any_other_token_is_refused_the_same_way(seat_host, which: str) -> None:
    token = {"agent": seat_host.agent_token, "garbage": "baton_not-a-real-token", "empty": ""}[which]
    response, cookies = log_in(seat_host.config, token)
    assert (response.status, cookies) == (401, {})
    assert b"not accepted" in response.body
    if token:
        assert token.encode() not in response.body


def test_a_revoked_token_cannot_log_in(seat_host) -> None:
    auth.revoke_token(seat_host.config, "operator-phone")
    assert log_in(seat_host.config, seat_host.seat_token)[0].status == 401


def test_only_the_binding_is_stored_never_the_token(seat_host) -> None:
    _, cookies = log_in(seat_host.config, seat_host.seat_token)
    session = cookies[SESSION_COOKIE]
    stored = b"".join(path.read_bytes() for path in seat_host.config.data_dir.iterdir() if path.is_file())
    assert seat_host.seat_token.encode() not in stored
    assert session.encode() not in stored  # the session id is kept only as a digest
    conn = sqlite3.connect(seat_host.config.db_path)
    [row] = conn.execute("SELECT authority FROM seat_sessions").fetchall()
    assert seat_host.seat_digest in row[0] and "operator-phone" in row[0]


def test_the_session_is_not_an_mcp_bearer(seat_host) -> None:
    _, cookies = log_in(seat_host.config, seat_host.seat_token)
    assert auth.static_token(seat_host.config, cookies[SESSION_COOKIE]) is None


def _rewrite(seat_host, tmp_path: Path, **overrides) -> None:
    _, agent_digest = new_token()
    seat_host.reload(
        seat_config_text(tmp_path, overrides.pop("seat_digest", seat_host.seat_digest), agent_digest, **overrides)
    )


@pytest.mark.parametrize("change", ["revoked", "removed", "rotated", "renamed", "reassigned"])
def test_a_change_to_the_credential_ends_its_sessions(seat_host, tmp_path: Path, change: str) -> None:
    _, cookies = log_in(seat_host.config, seat_host.seat_token)
    if change == "revoked":
        auth.revoke_token(seat_host.config, "operator-phone")
    elif change == "removed":
        _rewrite(seat_host, tmp_path, include_seat_token=False)
    elif change == "rotated":
        _rewrite(seat_host, tmp_path, seat_digest=new_token()[1])
    elif change == "renamed":
        _rewrite(seat_host, tmp_path, seat_token_name="operator-laptop")
    elif change == "reassigned":  # the same digest now belongs to an agent role
        _rewrite(seat_host, tmp_path, seat_token_role="reviewer")
    response = get(seat_host.config, "/seat/", cookies=cookies)
    assert response.status in (303, 401)
    assert b"/seat/login" in response.body or response.headers.get("Location") == "/seat/login"
    conn = sqlite3.connect(seat_host.config.db_path)
    assert conn.execute("SELECT end_reason FROM seat_sessions").fetchall() == [("lapsed",)], "kept, and ended by state"


def test_a_session_cookie_sent_before_login_is_never_adopted(seat_host) -> None:
    planted = {SESSION_COOKIE: "seat_planted-by-someone-else"}
    from seat_helpers import PRE_COOKIE, cookie_value, hidden, post

    form = get(seat_host.config, "/seat/login", cookies=planted)
    pre = cookie_value(form, PRE_COOKIE)
    response = post(
        seat_host.config,
        "/seat/login",
        {"token": seat_host.seat_token, "pre": hidden(form.body, "pre")},
        cookies={**planted, PRE_COOKIE: pre},
    )
    issued = cookie_value(response, SESSION_COOKIE)
    assert issued and issued != planted[SESSION_COOKIE]
    assert get(seat_host.config, "/seat/", cookies=planted).status != 200


def test_the_session_cookie_is_host_only_and_strict(seat_host) -> None:
    from seat_helpers import cookies_set

    response, _ = log_in(seat_host.config, seat_host.seat_token)
    attributes = [part.strip().lower() for part in cookies_set(response)[SESSION_COOKIE].split(";")[1:]]
    assert {"secure", "httponly", "samesite=strict", "path=/"} <= set(attributes)
    assert not any(part.startswith("domain") for part in attributes)


def test_individual_browser_access_and_invited_thread(seat_host) -> None:
    from seat_helpers import PRE_COOKIE, conversation, cookie_value, hidden, post

    host = seat_host
    other, digest = new_token()
    text = (
        host.path.read_text()
        + f"""
[roles.reader]
human = true
browser = true
[[auth.tokens]]
name = "reader-device"
role = "reader"
sha256 = "{digest}"
"""
    )
    host.reload(text)
    original = conversation(host)
    path = "/seat/c/" + conversation(host, participants=("orchestrator", "reader"))
    _, operator = log_in(host.config, host.seat_token)
    login = get(host.config, path)
    page = get(host.config, login.headers["Location"])
    invite = post(
        host.config,
        "/seat/login",
        {"token": other, "pre": hidden(page.body, "pre"), "conversation": hidden(page.body, "conversation")},
        cookies={PRE_COOKIE: cookie_value(page, PRE_COOKIE)},
    )
    assert invite.headers["Location"] == path
    reader = {SESSION_COOKIE: cookie_value(invite, SESSION_COOKIE)}
    assert get(host.config, path, cookies=reader).status == 200
    assert get(host.config, path, cookies=operator).status == 403
    assert get(host.config, "/seat/c/" + original, cookies=reader).status == 403
    host.reload(text.replace("browser = true", "browser = false"))
    assert get(host.config, path, cookies=reader).status == 303
    assert log_in(host.config, other)[0].status == 401
    assert get(host.config, "/seat/c/" + original, cookies=operator).status == 200


def _submit(config, path, name, password, code=None, *, form=None, source=None):
    from seat_helpers import PRE_COOKIE, cookie_value, hidden, post

    if form is None:
        form = get(config, path)
    fields = {"pre": hidden(form.body, "pre"), "username": name, "password": password}
    if code is not None:
        fields.update(code=code, confirm=password)
    extra = [("X-Forwarded-For", source)] if source else []
    return post(config, path, fields, cookies={PRE_COOKIE: cookie_value(form, PRE_COOKIE)}, extra=extra)


def test_join_recovery_revocation_and_token_login_stay_independent(seat_host):
    from seat_helpers import agent_says, conversation, cookie_value

    from baton import signup
    from baton.database import connection

    host = seat_host
    assert get(host.config, "/seat/join").status == 404
    config = host.reload(host.path.read_text() + "\n[signup]\nenabled=true\n")
    cid = conversation(host)
    agent_says(host, cid, "Before signup")
    password = "personal sample passphrase"
    with connection(config.db_path) as conn:
        code, _ = signup.issue(conn, config, "orchestrator", cid, 2, 4)
        assert _submit(config, "/seat/join", "alex", password, "incorrect").status == 401
        result = _submit(config, "/seat/join", "alex", password, code)
        assert result.status == 303 and result.headers["Location"] == "/seat/c/" + cid
        cookies = {SESSION_COOKIE: cookie_value(result, SESSION_COOKIE)}
        thread = get(config, "/seat/c/" + cid, cookies=cookies)
        assert b"Before signup" not in thread.body and b"added member-alex" in thread.body
        assert _submit(config, "/seat/join", "ALEX", password, code).status == 401
        assert signup.status(conn, config)["remaining"] == 1
        waiting = get(config, "/seat/join")
        sam = _submit(config, "/seat/join", "sam", password, code)
        sam_cookies = {SESSION_COOKIE: cookie_value(sam, SESSION_COOKIE)}
        refused = _submit(config, "/seat/join", "pat", password, code, form=waiting)
        assert refused.status == 401 and b"Signup is closed" in refused.body
        closed = get(config, "/seat/join")
        assert b"Already joined? Sign in" in closed.body and b"<form" not in closed.body
        assert not signup.status(conn, config)["open"]
        stored = str(conn.execute("SELECT verifier FROM seat_members WHERE role='member-alex'").one()[0])
        assert stored.startswith("scrypt$") and password not in stored
        _, legacy = log_in(config, host.seat_token)
        assert get(config, "/seat/", cookies=legacy).status == 200
        assert _submit(config, "/seat/sign-in", "alex", "another passphrase").status == 401
        fresh = _submit(host.reload(), "/seat/sign-in", "alex", password)
        assert fresh.status == 303
        untouched = {SESSION_COOKIE: cookie_value(fresh, SESSION_COOKIE)}
        reset = signup.manage(conn, config, "reset", "alex")
        assert get(config, "/seat/", cookies=cookies).status == 303
        assert _submit(config, "/seat/sign-in", "alex", password).status == 401
        changed = "new personal passphrase"
        assert _submit(config, "/seat/reset", "sam", changed, reset["code"]).status == 401
        assert _submit(config, "/seat/reset", "alex", changed, reset["code"]).status == 303
        # This second session never saw the interim disabled password. Check it only after recovery.
        assert get(config, "/seat/", cookies=untouched).status == 303
        assert _submit(config, "/seat/reset", "alex", changed, reset["code"]).status == 401
        assert _submit(config, "/seat/sign-in", "alex", changed).status == 303
        signup.manage(conn, config, "revoke", "alex")
        assert _submit(config, "/seat/sign-in", "alex", changed).status == 401
        assert get(config, "/seat/", cookies=sam_cookies).status == 200
        assert get(config, "/seat/", cookies=legacy).status == 200


def test_one_remaining_signup_place_survives_a_refusal_and_is_claimed_once(seat_host, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from baton import signup
    from baton.database import connection
    from baton.errors import InvalidRequest

    config = seat_host.reload(seat_host.path.read_text() + "\n[signup]\nenabled=true\n")
    with connection(config.db_path) as conn:
        code, _ = signup.issue(conn, config, "orchestrator", None, 1, 1)

        def refused(*args, **kw):
            raise InvalidRequest("changed")

        with monkeypatch.context() as patch:
            patch.setattr(signup.Conversation, "create", refused)
            with pytest.raises(signup.Unavailable):
                signup.register(conn, config, "member-alex", code, "unused")
        assert signup.status(conn, config)["remaining"] == 1 and "member-alex" not in config.roles
        barrier = Barrier(2)

        def join(name):
            with connection(config.db_path) as db:
                barrier.wait(10)
                try:
                    signup.register(db, config, "member-" + name, code, auth.hash_passphrase("example passphrase"))
                    return True
                except signup.Unavailable:
                    return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(join, ["alex", "sam"])) == [False, True]
        assert len(signup.status(conn, config)["members"]) == 1
        assert conn.execute("SELECT COUNT(*) FROM conversations").one()[0] == 1
        code, _ = signup.issue(conn, config, "orchestrator", None, 1, 1)
        conn.execute("UPDATE seat_signup SET expires_at=0")
        with pytest.raises(signup.Unavailable):
            signup.register(conn, config, "member-lee", code, "unused")


def test_browser_members_have_separate_sign_in_limits_and_recovery_expires(seat_host):
    from baton import seat, signup
    from baton.database import connection

    config = seat_host.reload(seat_host.path.read_text() + "\n[signup]\nenabled=true\n")
    password = "example member passphrase"
    with connection(config.db_path) as conn:
        code, _ = signup.issue(conn, config, "orchestrator", None, 2, 1)
        for name in ("alex", "sam"):
            assert _submit(config, "/seat/join", name, password, code).status == 303
        for _ in range(seat.FAILURES_PER_HOUR):
            assert _submit(config, "/seat/sign-in", "Alex", "example typo").status == 401
        assert _submit(config, "/seat/sign-in", "alex", password).status == 429
        assert _submit(config, "/seat/sign-in", "alex", password, source="192.0.2.2").status == 303
        assert _submit(config, "/seat/sign-in", "sam", password).status == 303
        for _ in range(seat.FAILURES_PER_HOUR):
            assert _submit(config, "/seat/reset", "alex", password, "expired").status == 401
        reset = signup.manage(conn, config, "reset", "alex")
        changed = "replacement member password"
        assert _submit(config, "/seat/reset", "alex", changed, reset["code"]).status == 303
        assert _submit(config, "/seat/sign-in", "alex", changed).status == 303
        reset = signup.manage(conn, config, "reset", "alex")
        conn.execute("UPDATE seat_members SET reset_until = 0 WHERE role='member-alex'")
        assert _submit(config, "/seat/reset", "alex", password, reset["code"]).status == 401
        assert signup.status(conn, config)["remaining"] == 0


def test_password_pause_is_shared_within_one_ipv6_prefix(seat_host, monkeypatch):
    from baton import seat, signup
    from baton.database import connection

    cfg = seat_host.reload(seat_host.path.read_text() + "\n[signup]\nenabled=true\n")
    with connection(cfg.db_path) as conn:
        code, _ = signup.issue(conn, cfg, "orchestrator", None, 1, 1)
    password = "a personal passphrase"
    assert _submit(cfg, "/seat/join", "alex", password, code).status == 303
    monkeypatch.setattr(seat, "FAILURES_PER_HOUR", 1)
    path = "/seat/sign-in"
    assert _submit(cfg, path, "alex", "incorrect password", source="2001:db8:1:2::1").status == 401
    assert _submit(cfg, path, "alex", password, source="2001:db8:1:2:ffff::1").status == 429
    assert _submit(cfg, path, "alex", password, source="2001:db8:1:3::1").status == 303


def test_busy_and_invalid_forms_do_not_pause_sign_in_or_spend_password_work(seat_host, monkeypatch):
    from baton import seat, signup
    from baton.database import connection

    cfg = seat_host.reload(seat_host.path.read_text() + "\n[signup]\nenabled=true\n")
    password = "a personal passphrase"
    with connection(cfg.db_path) as conn:
        code, _ = signup.issue(conn, cfg, "orchestrator", None, 2, 1)
        assert _submit(cfg, "/seat/join", "alex", password, code).status == 303
        waiting = get(cfg, "/seat/join")
        with monkeypatch.context() as patch:
            patch.setattr(auth, "hash_passphrase", lambda *a, **kw: pytest.fail("an invalid code reached scrypt"))
            assert _submit(cfg, "/seat/join", "pat", password, "wrong").status == 401
            assert _submit(cfg, "/seat/reset", "alex", password, "wrong").status == 401
            signup.manage(conn, cfg, "close", None)
            assert _submit(cfg, "/seat/join", "pat", password, code, form=waiting).status == 401
        slots = seat.accounts._password_checks
        with slots, slots:
            for _ in range(seat.FAILURES_PER_HOUR):
                busy = _submit(cfg, "/seat/sign-in", "alex", password)
                assert busy.status == 503 and b"try again shortly" in busy.body
                assert _submit(cfg, "/seat/sign-in", "alex", "short").status == 401
        assert _submit(cfg, "/seat/sign-in", "alex", password).status == 303


def test_shared_thread_attributes_replies_to_each_member_and_hides_jobs(seat_host):
    from dataclasses import replace

    from seat_helpers import conversation, cookie_value, hidden, post

    from baton import jobs, messages, signup
    from baton.database import connection

    cfg = seat_host.reload(seat_host.path.read_text() + "\n[signup]\nenabled=true\n")
    cid = conversation(seat_host)
    path = "/seat/c/" + cid
    with connection(cfg.db_path) as conn:
        code, _ = signup.issue(conn, cfg, "orchestrator", cid, 2, 1)
        members = {}
        for name in ("alex", "sam"):
            joined = _submit(cfg, "/seat/join", name, "personal password " + name, code)
            members[name] = {SESSION_COOKIE: cookie_value(joined, SESSION_COOKIE)}
        for name, cookies in members.items():
            page = get(cfg, path, cookies=cookies)
            fields = {key: hidden(page.body, key) for key in ("csrf", "request_id")}
            fields.update(text="Hello from " + name, notify="orchestrator")
            assert post(cfg, path + "/send", fields, cookies=cookies).status == 303
        inbox = messages.read(conn, "orchestrator")["messages"]
        assert [(m["from_role"], m["author_kind"], m["text"]) for m in inbox] == [
            ("member-alex", "human", "Hello from alex"),
            ("member-sam", "human", "Hello from sam"),
        ]

        # A join notice also names the member. Check the label on the post itself.
        def check_author(page, name, label):
            assert page.status == 200
            items = re.findall(r"<li\b[^>]*>(.*?)</li>", page.body.decode(), re.DOTALL)
            [post_item] = [item for item in items if f'<p class="text">Hello from {name}</p>' in item]
            assert f'<span class="role">{label}</span>' in post_item
            assert '<span class="person">person</span>' in post_item

        _, operator = log_in(cfg, seat_host.seat_token)
        for viewer, cookies in {**members, "operator": operator}.items():
            thread = get(cfg, path, cookies=cookies)
            inbox_page = get(cfg, "/seat/inbox", cookies=cookies)
            for name in members:
                check_author(thread, name, "You" if viewer == name else "member-" + name)
                if viewer != name:
                    check_author(inbox_page, name, "member-" + name)

        initial = cfg.jobs.initial
        graph = replace(cfg.jobs, states={initial: replace(cfg.jobs.states[initial], waiting_on="member-alex")})
        jobs.create(conn, graph, request_id="job", actor="orchestrator", title="Private work item")
        assert jobs.count_jobs(conn, waiting_on="member-alex") == 1
        needs = get(cfg, "/seat/needs", cookies=members["alex"])
        assert needs.status == 200 and b"Private work item" not in needs.body
        assert b' id="jobs"' not in needs.body and b"job is waiting" not in needs.body
