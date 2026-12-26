"""Run a scripted handoff through separate CLI processes, using a disposable SQLite database."""

import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

CONFIG = Path(__file__).resolve().parents[1] / "baton.example.toml"


def main() -> None:
    with TemporaryDirectory(prefix="baton-demo-") as home:
        # The example config places its data directory under ~.
        env = dict(os.environ, HOME=home, USERPROFILE=home, BATON_CONFIG=str(CONFIG))
        env.pop("BATON_HOST", None)  # A configured remote would take precedence over the local database.

        def baton(*args: str) -> dict:
            process = subprocess.run([sys.executable, "-m", "baton.cli", *args], env=env, stdout=subprocess.PIPE)
            if process.returncode:
                raise SystemExit(process.stdout.decode())
            return json.loads(process.stdout)

        title = "Review release notes"
        print(f"planner  {title}", flush=True)
        job = baton("job", "create", "--as", "planner", "--title", title)
        job_id = job["job_id"]
        baton("job", "move", "--as", "worker", job_id, "working")
        baton(
            "message",
            "--as",
            "worker",
            "--to",
            "planner",
            "--job",
            job_id,
            "--text",
            "The upgrade steps are missing. Please add them.",
        )
        baton("job", "move", "--as", "worker", job_id, "review")

        # The planner returns in a fresh process. Reading mail leaves the job open.
        (message,) = baton("read", "--as", "planner")["messages"]
        print(f"{message['sender']:<9}{message['text']}", flush=True)
        current = baton("job", "show", message["job_id"])
        print(f"job      {current['state']} (waiting on {current['waiting_on']})", flush=True)
        result = baton("job", "move", "--as", "planner", job_id, "done", "--note", "Added upgrade steps.")
        print(f"planner  {result['state']}")


if __name__ == "__main__":
    main()
