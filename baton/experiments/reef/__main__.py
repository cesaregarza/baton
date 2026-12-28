"""Run the page with python -m baton.experiments.reef."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from baton.config import ConfigError
from baton.errors import BatonError
from baton.experiments.reef import demo, facts, page
from baton.experiments.reef.server import serve


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m baton.experiments.reef", description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "data_dir",
        nargs="?",
        type=Path,
        help="the workspace's data_dir. The page shows all its board threads, also those limited to certain roles",
    )
    source.add_argument("--demo", action="store_true", help="show a made-up swarm")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--port", type=int, default=0, help="loopback port, chosen for you by default")
    output.add_argument("--export", type=Path, metavar="FILE", help="save the page as one HTML file, without post text")
    output.add_argument("--json", action="store_true", help="print the numbers behind the page")
    parser.add_argument("--with-text", action="store_true", help="with --export, also save what every post says")
    args = parser.parse_args()
    if args.with_text and (args.export is None or args.demo):
        parser.error("--with-text goes with --export and a data_dir")
    return args


def _private(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)


def main() -> int:
    args = _arguments()
    try:
        if not args.json and args.export is None:
            serve(args.data_dir, args.port)
            return 0
        words = None
        if args.demo:
            batch = demo.batch()
        else:
            read = facts.read(args.data_dir)
            batch, words = facts.renumbered(read, facts.words(args.data_dir) if args.with_text else None)
        if args.json:
            print(json.dumps(batch))
        else:
            whole = page.standalone(batch, words)
            with open(args.export, "x", encoding="utf-8", opener=_private) as saved:
                saved.write(whole)
    except (BatonError, ConfigError, OSError) as error:
        print(f"reef: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
