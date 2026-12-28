"""First-run setup, before there is a local config or database."""

from __future__ import annotations

import os
import shlex
import tempfile
import tomllib
from importlib.resources import files
from pathlib import Path
from typing import Any

from baton import config
from baton.cli.identity import issue_token


def initialize(explicit: str | None, *, with_tokens: bool) -> dict[str, Any]:
    path = config.config_path(explicit)
    text = files("baton.config").joinpath("starter.toml").read_text(encoding="utf-8")
    tokens = {}
    if with_tokens:
        for role in ("planner", "worker"):
            tokens[role], entry = issue_token(f"{role}-client", role)
            text += f"\n{entry}\n"

    starter = config.parse(tomllib.loads(text), base=path.parent)
    _create(path, text)
    command = ["baton"]
    if explicit or os.environ.get(config.CONFIG_ENV):
        command.extend(["--config", str(path)])
    result: dict[str, Any] = {
        "config": str(path),
        "data_dir": str(starter.data_dir),
        "roles": list(starter.roles),
        "next": shlex.join(command + (["serve"] if with_tokens else ["job", "list"])),
    }
    if with_tokens:
        result.update(
            mcp_url=starter.resource_url,
            note="Save these tokens privately now. Give each client only its own token. They are shown just once.",
            tokens=tokens,
        )
    return result


def _create(path: Path, text: str) -> None:
    """Publish a complete private file only if nothing occupies the target name."""
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent) as staged:
            staged.write(text)
            staged.flush()
            os.link(staged.name, path)
    except FileExistsError:
        raise config.ConfigError(
            f"{path} already exists. Left it unchanged. To add a client, use `baton token new`."
        ) from None
    except OSError as error:
        raise config.ConfigError(f"cannot create config at {path}: {error.strerror}") from None
