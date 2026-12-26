# Swarm dashboard

`baton swarm dashboard` reads one saved launch, one offline comparison, or both. It runs on the
operator's machine. Opening a page never starts a worker, retries a send, changes a record or contacts
a host. The [conversation dashboard](people.md#read-only-dashboard) is a separate service.

## Try the example

From a checkout, choose the browser or a single JSON snapshot.

```sh
uv run --locked baton swarm dashboard --demo
uv run --locked baton swarm dashboard --demo --json
```

The first command prints a private loopback link. Open it, select seat **04** to find the client error,
then inspect **09** for the timeout and **11** for the missing outcome. Press Ctrl+C to stop.
The second command prints one object to stdout and exits without binding a port.

The [example generator](../examples/swarm.py) writes a synthetic 12-seat rollout in a temporary directory
through Baton's recorder. It separately runs [ten scripted pairs](swarm-comparison.md#try-ten-pairs)
and scores them against the pinned key. To reproduce the [bundled snapshot](../baton/swarm/dashboard/demo.json),
run `uv run --locked python examples/swarm.py`. The demo reads no operator files.

## Read your own records

With Baton installed, use the directory supplied to [`swarm launch --record`](swarm.md#saved-runs) as
`RUN_DIR` and the one supplied to [`swarm compare launch --record`](swarm-comparison.md) as `TRIAL_DIR`.
Choose the command for the record you have.

```sh
baton swarm dashboard "$RUN_DIR"
baton swarm dashboard --comparison "$TRIAL_DIR"
baton swarm dashboard "$RUN_DIR" --comparison "$TRIAL_DIR" --reference "$KEY_FILE"
```

The last command combines two independent views. `KEY_FILE` must be the reference pinned before a
scripted comparison started. Omit `--reference` for unscored results. A wrong key fails the read.
A [live rollout](swarm-comparison.md#random-assignment-in-a-running-swarm) assigns one worker per seat.
Its A/B completion counts cannot establish which answers were correct.

The browser rereads the selected sources on reload. Choose **Refresh every 10s** to follow a run
and **Pause refresh** to inspect a snapshot. The two reads can reflect different instants. If a
record becomes unavailable, the page reports the failed read. Check the record locally and reload.

## Interpret the evidence

| Observation | Next check |
| --- | --- |
| `completed` | The client finished a turn. Review the [attributed output](swarm-collector.md) to assess its quality. |
| `failed`, `timed_out` or `interrupted` | Inspect the reason and send log before deciding whether more work is needed. The client may already have posted. |
| `may_have_started` | The record cannot establish the outcome. A worker might still be running. Check the [recovery guide](swarm.md#recovering-after-a-death) before starting another. |
| `untouched` | No admission is recorded. A [supervisor](swarm-adapters.md#execute-a-prepared-assignment) may already have consumed a reservation. Check the original decision before taking action. |
| `unknown_sends` above zero, or an incomplete send log | Check [individual sends](swarm.md#asking-the-host-about-unknown-sends). A zero only covers the records present. |
| `damaged_records` above zero | Preserve the original directory and investigate the missing or conflicting evidence. |
| A comparison reports disagreements | Inspect the assignment IDs and the independent verdicts. Two answers can differ even when both have the same verdict. |
| An arm reports errors or timeouts | Check the attempt counts, including retries. A successful retry can coexist with an earlier error. |

## Read as an agent

Add `--json` to any of the commands above. The page also advertises `report.json` through
`link[rel="alternate"][type="application/json"]`. Each request reads a fresh snapshot.
Check `schema` for `swarm-dashboard/v1`, then read `demo`, `record` and `comparison`.
An omitted source has a null value. The demo omits the temporary comparison UUID by setting `run_id` to null.

- `record.run` identifies the workspace, run, overall state, seat count and damaged records.
  `record.seats[]` preserves the seat number, start evidence in `state`, `outcome`, optional `reason`,
  send-log coverage and recorded unknown sends. For a rollout, look for `arm` and `record.arm_counts`.
- `record.states` and `record.outcomes` count the same seats in different ways. Never add them together.
- `comparison.arms.A` and `comparison.arms.B` separate execution, scoring and cost.
  Missing costs and unscored quality measures are null. Cost units in the scripted example are fictional.
  Check `scored`, `halt_reason`, `incomplete` and `disagreements` before interpreting totals.
  Each arm earns scores only for completed turns. The normalization baseline covers every input,
  including those assigned to the other arm in a split trial.
- Use `baton swarm status "$RUN_DIR"` for local queue pressure, `baton swarm inspect "$RUN_DIR"`
  for individual receipts, and `baton swarm compare report --record "$TRIAL_DIR"` for all comparison
  metrics. Supervisors can [read observed progress](swarm-adapters.md#read-progress-without-waking-the-supervisor)
  from their own observer, pipeline and archive with `progress.report`.

## Keep the link private

The server binds only to `127.0.0.1`. It chooses an available port unless you supply `--port PORT`.
Each invocation creates a new random URL. Anyone who can reach the port and has the URL can read the
snapshot, including workspace names, run IDs and comparison case IDs. Keep the terminal output, browser
history and JSON private. Stop the server when you finish. See [browser security](../SECURITY.md#browser-interfaces).
