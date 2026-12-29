"""Strict, data-only workspace profiles and the snapshots kept by swarm launch records."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from .models import ConfigError

REVISION_HEADER = "Baton-Swarm-Revision"
EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max")


@dataclass(frozen=True)
class Profile:
    name: str
    tier: int
    reasoning: str | None = None
    reads_per_hour: int | str = "inherit"

    def snapshot(self) -> dict[str, Any]:
        """Hash the selected job only. Keep its settings so inspection never needs the current YAML."""
        settings = {
            "name": self.name,
            "tier": self.tier,
            "reasoning": self.reasoning,
            "reads_per_hour": self.reads_per_hour,
        }
        revision = hashlib.sha256(json.dumps(settings, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return {**settings, "revision": revision}


def _positive(value: Any) -> bool:
    return type(value) is int and 1 <= value <= 2**31 - 1


def _profile(name: str, value: Any) -> Profile:
    if name == "kind":
        raise ConfigError("kind is reserved and cannot appear in swarm profiles")
    if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name):
        raise ConfigError("swarm profile names must be lowercase identifiers of up to 32 characters")
    if not isinstance(value, dict) or value.keys() - {"tier", "reasoning", "limits"}:
        raise ConfigError(f"profiles.{name} takes only tier, reasoning and limits (no kind)")
    if not _positive(value.get("tier")):
        raise ConfigError(f"profiles.{name}.tier must be a positive integer")
    if "reasoning" in value and value["reasoning"] not in EFFORTS:
        raise ConfigError(f"profiles.{name}.reasoning must be one of {', '.join(EFFORTS)}")
    limits = value.get("limits", {})
    if not isinstance(limits, dict) or limits.keys() - {"reads_per_hour"}:
        raise ConfigError(f"profiles.{name}.limits takes only reads_per_hour")
    reads = limits.get("reads_per_hour", "inherit")
    if not _positive(reads) and reads not in ("inherit", "unlimited"):
        raise ConfigError(f"profiles.{name}.limits.reads_per_hour must be inherit, unlimited or a positive integer")
    return Profile(name, value["tier"], value.get("reasoning"), reads)


def from_snapshot(value: Any) -> Profile | None:
    """Check types as well as the digest on a host reply or a saved plan."""
    if not isinstance(value, dict):
        return None
    settings = {"tier": value.get("tier"), "limits": {"reads_per_hour": value.get("reads_per_hour")}}
    if value.get("reasoning") is not None:
        settings["reasoning"] = value["reasoning"]
    try:
        profile = _profile(value.get("name"), settings)
    except ConfigError:
        return None
    return profile if profile.snapshot() == value else None


def load(path: Path) -> dict[str, Profile]:
    """Read one bounded file per profiled call. Reuse parsing only for byte-identical inputs."""
    from baton import datadir

    try:
        with datadir.checked_parent(path.parent) as directory:
            fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022 or info.st_uid not in (0, os.geteuid()):
                    raise ConfigError("use a regular swarm profiles file writable only by its owner (root or you)")
                content = stream.read(65537)
    except ConfigError:
        raise
    except (OSError, ValueError):
        raise ConfigError("cannot read the workspace swarm profiles file") from None
    if len(content) > 65536:
        raise ConfigError("swarm profiles must fit in 64 KiB")
    return _parse(content).copy()


@lru_cache(maxsize=8)
def _parse(content: bytes) -> dict[str, Profile]:
    import yaml

    class Loader(yaml.SafeLoader):
        def construct_mapping(self, node, deep=False):
            keys = [self.construct_object(key) for key, _ in node.value]
            if not all(isinstance(key, str) for key in keys) or len(set(keys)) != len(keys):
                raise ConfigError("swarm profiles require unique string keys")
            return super().construct_mapping(node, deep=deep)

        def compose_node(self, parent, index):
            event = self.peek_event()
            if event.anchor or event.tag:
                raise ConfigError("swarm profiles do not accept YAML anchors, aliases or tags")
            node = super().compose_node(parent, index)
            # YAML 1.1 also reads 010 as eight and 2:00 as 120. Refuse ambiguous allowances.
            if node.tag == "tag:yaml.org,2002:int" and not re.fullmatch(r"[1-9][0-9]*", node.value):
                raise ConfigError("swarm profile integers must use positive decimal notation")
            return node

    try:
        document = yaml.load(content.decode("utf-8"), Loader=Loader)
    except ConfigError:
        raise
    except (ValueError, RecursionError, yaml.YAMLError):
        raise ConfigError("cannot read swarm profiles as UTF-8 YAML") from None
    if not isinstance(document, dict) or document.keys() != {"profiles"} or not isinstance(document["profiles"], dict):
        raise ConfigError("expected one profiles mapping in swarm profiles YAML")
    return {name: _profile(name, value) for name, value in document["profiles"].items()}
