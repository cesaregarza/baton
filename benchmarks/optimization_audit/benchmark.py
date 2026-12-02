"""Run the optimization audit's synthetic experiments against a separate checkout of their baseline commit.

The experiments are `baseline_runner_5300ff5.py.txt`, kept as the audit wrote them. They import Baton internals
as they stood at the baseline and add the candidate indexes themselves, so they only measure the baseline in a
clean checkout of that commit; this checkout already declares two of those indexes. See README.md.

The optional flag is one of --extended, --graph-load, --storage or --job-receipts. Results print as JSON, and
databases are written only inside a new temporary directory.
"""

import argparse
import runpy
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUNNER = HERE / "baseline_runner_5300ff5.py.txt"
BASELINE = "5300ff53791f19d66b47130c2035be7a35a26c37"
# What the experiments measure or run with: a change to any of these is no longer the baseline.
MEASURED = ("baton", "pyproject.toml", "uv.lock")


def git(base: Path, *arguments: str) -> str:
    return subprocess.run(["git", "-C", str(base), *arguments], capture_output=True, text=True, check=True).stdout


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the optimization audit experiments at their baseline.")
    parser.add_argument("--base", type=Path, required=True, help=f"a separate checkout of {BASELINE}")
    arguments, experiment = parser.parse_known_args()
    base = arguments.base.resolve()
    if base == HERE.parents[1]:
        parser.error("--base must be a separate checkout of the baseline commit, not this one")
    if not (base / "baton" / "__init__.py").is_file():
        parser.error(f"{base} is not a Baton checkout")
    try:
        head = git(base, "rev-parse", "HEAD").strip()
        changed = git(base, "status", "--porcelain", "--untracked-files=all", "--", *MEASURED)
    except (OSError, subprocess.CalledProcessError) as error:
        parser.error(f"cannot read the Git state of {base}: {error}")
    if head != BASELINE:
        parser.error(f"{base} is at {head}, not the baseline {BASELINE}")
    if changed:
        parser.error(f"{base} has changes to the measured source:\n{changed}")
    sys.path.insert(0, str(base))
    import baton

    if not Path(baton.__file__).resolve().is_relative_to(base):
        parser.error(f"baton was imported from {baton.__file__}, not from {base}")
    sys.argv = [str(RUNNER), *experiment]
    runpy.run_path(str(RUNNER), run_name="__main__")


if __name__ == "__main__":
    main()
