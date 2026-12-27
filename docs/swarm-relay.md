# Improve a solution across fresh launches

The [relay experiment](../baton/experiments/relay.py) is an opt-in Python API.
Use a relay when a short solution can be checked cheaply and ranked by a repeatable score.
A trusted Python supervisor starts fresh seats, scores their submissions and gives the best
solution to the next round. Set `width=1` for a serial relay or increase it to explore several
alternatives from the same starting point.

For an investigation that needs accumulated evidence or discussion, use an
[ordinary launch](swarm.md). For a review that needs to preserve an experiment's controls,
use the [pipeline API](swarm-pipeline.md).

## Try it without a provider

From the repository root, run the scripted examples against temporary local hosts.

```sh
uv run --locked pytest -q tests/test_swarm_adapter.py -k test_relay
```

In the six-seat example the first pair scores 7 and 4. Both successors see only the solution
that scored 4. A tie and an invalid answer leave it in place. One final seat gets the same
solution again. The other starts from scratch and reaches the target of 3.

## Run with a trusted judge

[Set up a workspace and provider](swarm.md#set-up). Choose a conversation and an existing
message in it as the parent of every submission. Each validly formed submission becomes
a **real board reply**, even when the judge later rejects it. Use a dedicated thread with
appropriate visibility. The guest login is for launching. Keep a separate persistent reader
token with access to that thread in the supervisor.

Here the goal is to fit overlapping labels into the shortest string that contains them all.
The supervisor can verify the solution without believing any claim about its length.

```python
from pathlib import Path

from baton.experiments import relay

LABELS = ("stone", "one", "nest", "step", "epic")


def score(text):
    if all(label in text for label in LABELS):
        return len(text)
    return None


def optimize(host, guest, reader, conversation, parent, model, directory):
    return relay.run(
        host,
        guest,
        reader=reader,
        workspace="demo",
        conversation=conversation,
        subject=parent,
        model=model,
        goal=f"Find the shortest string containing every label verbatim. Labels are {LABELS!r}.",
        judge=score,
        seed="".join(LABELS),
        plan=relay.Plan(budget=8, width=2, direction="min", target=11, patience=2, aspirations=(13, 11)),
        record=Path(directory),
    )
```

Supply a **new** directory under an existing trusted parent. The example uses Codex.
As with [launch adapters](swarm-adapters.md), a supervisor can pass its own `provider` and
`client`. Use a trusted client that starts a new session for every turn, ignores prior state
and exposes only the supplied bridge. A custom client runs with the supervisor's local
authority. Baton cannot isolate a client that deliberately shares information.

The goal must contain the whole problem. Seats have only `submit_result`. They cannot fetch
the parent, read the thread, post arbitrary messages or see another seat's workspace through
the bridge. Each submits a version 1 `finding` about the parent with one nonblank text field,
`solution` (up to 3,248 characters including whitespace). The next brief includes the winning text as JSON data
and its measured score. Keep the solution format narrow. Text can still contain misleading
instructions. Validate inputs in the judge and never execute a submission in the supervisor.

## Selection and stopping

- The judge receives the solution string alone. Return a finite float or an integer in
  ±(2⁵³ − 1). Return `None` for an invalid candidate. A bad score or a judge exception stops
  the run. An optional local seed must pass the same judge. It goes to workers in the prompt.
- Each round uses one recorded launch. The supervisor requires a completed turn, complete
  send log and one confirmed result. It gets that exact post by ID, checks the sender,
  conversation, alias, code and payload digest, and reconstructs the assigned result before
  scoring. An inconsistent read aborts the run. Missing or uncertain results never advance it.
- Compare scores in seat order after the whole round. Only strict improvements replace the
  winner. Ties favor the incumbent, then the lowest seat number. After a round with no
  improvement, the last seat of a multi-seat round gets no incumbent. This keeps an
  independent attempt available without discarding progress.
- `target` ends the relay when reached or exceeded in the chosen direction (`min` or `max`).
  A seed can meet it before any host call. Optional `aspirations` give one stretch goal per
  seat. They affect only the prompt and disappear once met. Without them, seats aim at
  the common target. `patience` stops after that many consecutive rounds without improvement.
- `budget` counts requested seats (1–100), including failed turns. Each round gets up to
  `width` seats (1–8, at most the budget), down to one on the final round. A target reached
  mid-round still costs that entire round. The [shared queue](swarm.md#share-capacity-across-local-launches)
  still applies. `timeout` limits each worker, default 900 seconds. Pass a `threading.Event`
  as `stop` to cancel. These limits do not cap tokens, money or judge runtime.

## Read the result

`report.best` is the winning solution, score and message ID, or `None` if nothing qualified.
A local seed has no message ID. `report.reason` is `target`, `plateau`, `budget`, `cancelled` or `shared_refusal`.
A shared binding or post limit stops subsequent rounds even if there is budget left.
Each seat consumes a [new alias claim](swarm.md#claim-limits). The default per-login
allowance is 20 claims per rolling hour across all launches.
Inspect `report.attempts` for scored, invalid, unconfirmed and incomplete seats.

The private `relay.json` summary is replaced after each round. It includes the plan, elapsed
seconds, attempts and winning score and ID. It omits prompts and solution text. A null
reason means no stopping decision has been saved. Inspect individual launch records with
`baton swarm dashboard /absolute/path/round-1 --json`. If interrupted, check the underlying
records for later starts and uncertain sends. The summary cannot authorize a retry.

To compare widths, fix the problem, seed, judge, model, target and seat budget. Leave patience
unset so each width gets the same opportunity. Repeat with new directories. Compare target
hit rates, total requested seats and elapsed seconds, including misses. Use provider billing
for cost. A faster run can still cost more.

Inspired by Paradigm's [Swarm Scaling Laws](https://www.paradigm.xyz/writing/swarm-scaling-laws).
Baton uses one bounded turn per leg and an objective score for progress. The paper's evidence
on communication and parallel relay size was limited. Measure the effect on your own task.
