"""One reading of a clock that two processes of one machine can compare, or nothing where there is none.

`now` gives the nanoseconds of Linux's `CLOCK_BOOTTIME` beside a digest that names the clock: this boot and this
time namespace. Two readings are in one order only when their digests are equal. Then they came from the same
running kernel and the same view of its clock, which never goes back and counts through a suspend. A reading
from another machine, another boot or a container with its own time namespace has another digest and compares
with nothing.

It is never the wall clock, which an operator or a sync can move, and never a file's time. The digest is of
two values the kernel made up for this boot. It names no machine, user or path, and nothing is read back
from it.
"""

from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path

BOOT = Path("/proc/sys/kernel/random/boot_id")
SPACE = "/proc/self/ns/time"


def now() -> tuple[str, int] | None:
    """The clock's digest and its reading now, or None where this machine cannot name such a clock."""
    clock = getattr(time, "CLOCK_BOOTTIME", None)
    if clock is None:
        return None
    try:
        boot, space = BOOT.read_text().strip(), os.readlink(SPACE)
        ticks = time.clock_gettime_ns(clock)
    except (OSError, ValueError):
        return None
    if not boot or not space or ticks < 0:
        return None
    named = hashlib.sha256(f"baton-boottime-v1\x00{boot}\x00{space}".encode())
    return named.hexdigest(), ticks
