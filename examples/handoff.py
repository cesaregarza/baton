"""Run a release review through separate Baton CLI processes in a temporary workspace."""

import argparse
import json
import os
import shutil
import subprocess
import sys
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory


def show_dashboard(path: Path, port: int, thread: str, stack: ExitStack) -> None:
    from baton import config, dashboard

    settings = config.load(path)
    try:
        server = dashboard.start(replace(settings, dashboard=replace(settings.dashboard, listen_port=port)))
    except OSError as error:
        raise SystemExit(f"Cannot start the dashboard ({error}). Try --dashboard with another port.") from error
    if server is None:
        raise SystemExit("The demo requires the dashboard settings in handoff.toml.")
    stack.callback(server.server_close)
    stack.callback(server.shutdown)
    url = f"http://127.0.0.1:{server.server_port}"
    print(f"\nOpen the thread   {url}/c/{thread}")
    print(f"Check the job     {url}/needs#jobs")
    input("Press Enter to let the worker verify the change and the planner close the job. ")


def snapshot(job: dict, post: dict) -> dict:
    """Report observed state without run-specific identifiers, timestamps or credentials."""
    return {
        "job_state": job["state"],
        "revision": job["revision"],
        "waiting_on": job["waiting_on"],
        "post_state": post["resolution"]["state"],
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="Print one JSON object with both handoff states.")
    output.add_argument(
        "--dashboard",
        nargs="?",
        type=int,
        const=8766,
        metavar="PORT",
        help="Pause for a read-only browser view on loopback (default port 8766).",
    )
    args = parser.parse_args()
    if args.dashboard is not None and not 1 <= args.dashboard <= 65535:
        parser.error("Choose a port between 1 and 65535.")

    return args


def main() -> None:
    args = parse_args()
    port = args.dashboard
    with TemporaryDirectory(prefix="baton-demo-") as home, ExitStack() as stack:
        path = Path(home).resolve() / "baton.toml"
        shutil.copyfile(Path(__file__).with_suffix(".toml"), path)
        # Ignore the caller's host, credentials and role, even in an existing Baton session.
        env = {key: value for key, value in os.environ.items() if not key.startswith("BATON_")}
        env.update(HOME=home, BATON_CONFIG=str(path))

        def baton(*args: str) -> dict:
            process = subprocess.run([sys.executable, "-m", "baton.cli", *args], env=env, stdout=subprocess.PIPE)
            if process.returncode:
                raise SystemExit(process.stdout.decode())
            return json.loads(process.stdout)

        def report(line: str) -> None:
            if not args.json:
                print(line, flush=True)

        title = "Release notes review"
        report(f"planner  {title}")
        job = baton("job", "create", "--as", "planner", "--title", title)["job_id"]
        created = baton("conversation", "new", "--as", "planner", "--with", "planner,worker,viewer", "--title", title)
        thread = created["conversation_id"]

        def post(role: str, text: str, *options: str) -> None:
            baton("message", "--as", role, "--conversation", thread, "--job", job, "--text", text, *options)

        post("planner", "Can someone upgrading from the last release follow these notes?", "--attention", "worker")
        baton("job", "move", "--as", "worker", job, "working")
        post(
            "worker",
            "The upgrade steps are missing. Please add them.",
            "--attention",
            "planner",
            "--resolution",
            "open",
        )
        baton("job", "move", "--as", "worker", job, "review")

        # A plain reply leaves both the post and the linked job open.
        (message,) = baton("read", "--as", "planner")["messages"]
        report(f"{message['sender']:<9}{message['text']}")
        reply = ("--reply-to", message["message_id"])
        post(
            "planner",
            "Added a backup step and the migration command. Ready for a second look.",
            *reply,
            "--attention",
            "worker",
        )

        def read_request() -> dict:
            history = baton("conversation", "history", "--as", "planner", thread)
            return next(item for item in history["messages"] if item["message_id"] == message["message_id"])

        current = baton("job", "show", message["job_id"])
        request = read_request()
        report(f"job      {current['state']} (waiting on {current['waiting_on']})")
        report(f"request  {request['resolution']['state']} after a reply")
        if port is not None:
            show_dashboard(path, port, thread, stack)

        post(
            "worker",
            "Verified both steps on a clean install.",
            *reply,
            "--resolution",
            "resolve",
            "--resolution-seen",
            message["message_id"],
        )
        updated = read_request()
        if updated["resolution"]["state"] != "resolved":
            raise SystemExit("The release review is still open.")
        report(f"worker   {updated['resolution']['state']}")
        result = baton("job", "move", "--as", "planner", job, "done", "--expected-revision", str(current["revision"]))
        report(f"planner  {result['state']}")
        if args.json:
            print(json.dumps({"before": snapshot(current, request), "after": snapshot(result, updated)}))
        if port is not None:
            input("Refresh the pages to see the resolved post and cleared job. Press Enter to stop. ")


if __name__ == "__main__":
    try:
        main()
    except EOFError:
        raise SystemExit("The dashboard demo needs an interactive terminal. Use --json for unattended runs.") from None
    except KeyboardInterrupt:
        raise SystemExit(130) from None
