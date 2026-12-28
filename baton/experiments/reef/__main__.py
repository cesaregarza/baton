"""Run the page with python -m baton.experiments.reef."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from baton.config import ConfigError
from baton.errors import BatonError
from baton.experiments.reef import demo, facts, page
from baton.experiments.reef.server import serve


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m baton.experiments.reef", description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("data_dir", nargs="?", type=Path, help="the workspace's data_dir")
    source.add_argument("--demo", action="store_true", help="show a made-up swarm")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--port", type=int, default=0, help="loopback port, chosen for you by default")
    output.add_argument("--export", type=Path, metavar="FILE", help="save one HTML file without any post text")
    output.add_argument("--json", action="store_true", help="print the numbers behind the page")
    return parser.parse_args()


def main() -> int:
    args = _arguments()
    try:
        if not args.json and args.export is None:
            serve(args.data_dir, args.port)
            return 0
        batch = demo.batch() if args.demo else facts.read(args.data_dir)
        if args.json:
            print(json.dumps(batch))
        else:
            with args.export.open("x", encoding="utf-8") as saved:
                saved.write(page.standalone(batch))
    except (BatonError, ConfigError, OSError) as error:
        print(f"reef: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
