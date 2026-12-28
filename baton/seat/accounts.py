"""Script-free account forms. Passwords and join codes only travel in POST bodies."""

from __future__ import annotations

import threading
from typing import Any

from baton import auth, signup
from baton.config import Config
from baton.database import Connection

from .rendering import _e

JOIN = "/seat/join"
LOGIN = "/seat/sign-in"
RESET = "/seat/reset"
PATHS = {JOIN, LOGIN, RESET}
# Bound simultaneous memory-intensive password checks in the threaded HTTP server.
_password_checks = threading.BoundedSemaphore(2)


def _brand(config: Config) -> str:
    name = config.workspace.name if config.workspace else config.seat.host
    return '<main class="account"><div class="brand"><span>Baton</span> / ' + _e(name) + "</div>"


def closed(config: Config) -> str:
    return (
        _brand(config)
        + '<h1>Signup is closed</h1><p class="intro">Ask your host to open more places and share a new code.</p>'
        '<a href="/seat/sign-in">Already joined? Sign in</a></main>'
    )


def form(config: Config, path: str, pre: str, notice: str, destination: str, suffix: str) -> tuple[str, str]:
    title, intro, action = {
        JOIN: ("Join the workspace", "Use the code from your host to set up a browser account.", "Create account"),
        LOGIN: ("Welcome back", "Sign in to your conversations and inbox.", "Sign in"),
        RESET: (
            "Choose a new password",
            "Ask your host for a personal recovery code. It works once, for one hour.",
            "Reset password",
        ),
    }[path]
    code = ""
    if path != LOGIN:
        label = "Join code" if path == JOIN else "Recovery code"
        code = (
            f'<label for="code">{label}</label>'
            '<input id="code" name="code" type="password" autocomplete="one-time-code" required maxlength="128">'
        )
    explain = (
        '<p class="note" id="name-help">2–24 letters, numbers or hyphens. Start with a letter. '
        "Your messages show your name with the prefix <strong>member-</strong>.</p>"
        if path == JOIN
        else ""
    )
    confirm = (
        '<label for="confirm">Confirm password</label>'
        '<input id="confirm" type="password" name="confirm" required autocomplete="new-password" '
        'minlength="12" maxlength="256">'
        if path != LOGIN
        else ""
    )
    tip = ' aria-describedby="name-help"' if explain else ""
    password_label = "Password" if path == LOGIN else "New password"
    autocomplete = "current-password" if path == LOGIN else "new-password"
    password_hint = '<p class="note" id="pw-help">Use at least 12 characters.</p>' if path != LOGIN else ""
    password_tip = ' aria-describedby="pw-help"' if password_hint else ""
    links = (
        '<a href="/seat/join">Create account</a><a href="/seat/reset">Forgot password?</a>'
        f'<a href="/seat/login{suffix}">Use a seat token</a>'
        if path == LOGIN
        else f'<a href="/seat/sign-in{suffix}">Sign in with your password</a>'
    )
    return title, (
        f'{_brand(config)}<h1>{title}</h1><p class="intro">{intro}</p>{notice}'
        f'<form method="post" action="{path}" class="login">'
        f'<input type="hidden" name="pre" value="{_e(pre)}">{destination}{code}'
        '<label for="username">Username</label>'
        f'<input id="username" name="username" autocomplete="username" autocapitalize="none"{tip} '
        f'spellcheck="false" minlength="2" maxlength="24" required>{explain}'
        f'<label for="password">{password_label}</label>'
        f'<input type="password" name="password" id="password" autocomplete="{autocomplete}" '
        f'minlength="12" maxlength="256"{password_tip} required>'
        f'{password_hint}{confirm}<button type="submit">{action}</button></form>'
        f'<div class="account-links">{links}</div></main>'
    )


def submit(config: Config, conn: Connection, path: str, fields: dict[str, str]) -> tuple[dict[str, Any], str]:
    name = fields["username"].strip().lower()
    password = fields["password"]
    if not signup.USERNAME.fullmatch(name):
        raise signup.Unavailable("Use 2–24 English letters, digits or hyphens. Start with a letter.")
    if not 12 <= len(password) <= 256 or not password.strip():
        raise signup.Unavailable("Choose a password with 12–256 characters.")
    if path != LOGIN and password != fields["confirm"]:
        raise signup.Unavailable("The passwords did not match. Enter them again.")
    role = signup.PREFIX + name
    # Discard invalid codes before taking a password slot. The write checks again
    # because a code can expire, be closed or be used while the hash runs.
    if path == JOIN:
        signup.check_join(conn, config, fields["code"])
    elif path == RESET:
        signup.check_recovery(conn, role, fields["code"])
    if not _password_checks.acquire(blocking=False):
        raise signup.Busy("Other people are signing in. Please try again shortly.")
    try:
        if path == LOGIN:
            result = signup.authenticate(conn, role, password)
        else:
            verifier = auth.hash_passphrase(password)
            if path == JOIN:
                result = signup.register(conn, config, role, fields["code"], verifier)
            else:
                result = signup.recover(conn, role, fields["code"], verifier)
    finally:
        _password_checks.release()
    return {
        "kind": "browser-member",
        "role": role,
        "generation": result["generation"],
        "origin": config.seat.origin,
    }, result.get("conversation", fields.get("conversation", ""))
