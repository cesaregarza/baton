# Keep a sample in one experiment across launches

Use the Python launcher with a `Stage` on **every** step of a pipeline, including steps without
a rollout. Intake identifies the original sample. Later assignments name only their immediate
inputs. The trusted supervisor keeps a private directory for this workspace and pipeline run,
alongside the separate [records](swarm.md) for its launches.

## Try it offline

Run the examples from the repository root. They use temporary records, fictional inputs and
scripted clients. The menu example starts a temporary local Baton host.

```sh
uv run --locked pytest -q tests/test_swarm_rollout.py
```

The fictional Valley Table example reserves menu Y. In workspace `demo`, experiment `pipeline`,
seed 7 and 50%, the ordinary allocator would give `validate-Y` version 1 worker B. With the
pipeline, the validator targets the extractor's committed post and automatically uses its own
baseline. The jobs example carries private references through four stages, including two
branches, a join, first enrollment at stage three and a retry.

## Supervisor contract

```python
from baton.swarm import launcher, receipts
from baton.swarm.pipeline import Pipeline, PrivateOutput, Stage


def intake(directory, source_message_id):
    pipeline = Pipeline.create(directory, "demo", "batch-42", control_percent=10, seed=7)
    pipeline.intake("Y", source_message_id, protected=True)
    pipeline.intake("Z", "private:scan-92")
    return pipeline


def validate(pipeline, host, guest, client, adapter, tasks, record):
    # Each assignment in tasks targets its actual source post(s) by message ID.
    return launcher.launch(
        host,
        guest,
        workspace="demo",
        provider="checker",
        model="normal",
        client=client,
        goal="Verify each assigned observation.",
        assignments=tasks,
        adapter=adapter,
        record=str(record),
        record_schema=receipts.EVIDENCE,
        stage=Stage(pipeline, "validate", "checker-v3"),
        rollout={"experiment": "pipeline", "percent": 50, "candidate": {"model": "alternate"}},
    )
```

Use a new directory under a checked parent. Keep launch records outside this directory. Reopen the pipeline with
`Pipeline(directory, "demo", "batch-42")`. Keep **one original store** for all supervisors.
The workspace, run, database identity and first launcher endpoint must stay fixed. Use opaque
machine IDs for samples, runs, stages and baseline revisions. Choose `protected=True` or
`False` at intake to override the share. Otherwise a stable bucket of the workspace, run,
seed and sample determines control membership. The share defaults to zero. A missing seed
is generated once per pipeline. An individual rollout can supply its own seed.

* The first use of a stage pins its baseline revision, provider, model and explicit goal.
  The supervisor owns the immutable mapping from that revision to its harness and instructions.
  Assign distinct IDs to separate jobs, including independent readers. Use the same assignment
  ID and version only for the same work, stage, inputs, seat settings and experiment.
* A write transaction resolves the parents and reserves the first eligible assignment for
  each root before a worker can start. Within one launch assignment order breaks ties. Across
  supervisors the first committed reservation wins. A failed start keeps its decision.
  A retry reuses it. A new job for that root runs its own stage's baseline.
* An ordinary step or a seat outside an explicit `eligible` list leaves an eligible sample
  available. A 0% rollout enrolls every qualifying root in the measured A arm. Protected roots
  never qualify, including when explicitly listed. If none qualify, the launch omits the
  rollout and prepares only the baseline.
* The bridge offers at most identity, exact assigned reads, a pinned send or a result form,
  and an explicitly permitted private conclusion. The supervisor's policy and the host can
  narrow access further. A free send requires a pinned conversation. Any allowed parent or
  review must be pinned to assigned targets. Exact reads return just ID, sequence and text
  after recording the read. A worker cannot browse the board or follow unrelated links.
  Choose the inputs before launch, even for a seat that chooses among compatible targets.
* Keep roles, tasks, adapter briefs and provider context free of experiment labels and
  unrelated evidence. The supervisor must isolate clients, retain private inputs and verify
  their contents. The bridge cannot police a separate channel, a client with direct access
  to credentials, or unrelated material embedded in an allowed post.

## Private answers, recovery and results

For a tool-free reader, the trusted application stores the answer and attests to its immutable
reference after a confirmed successful turn. Never accept a worker's claim of a producer ID.
Pass the reference separately from the task. The application supplies the actual content to
the intended worker. The registry stores no prompts, answers, credentials or host URLs.

```python
def handoff(pipeline, record, launch):
    answer = PrivateOutput(launch["run"], "read-Z", 1, "private:answer-92")
    pipeline.collect(record, private=[answer])
    return Stage(pipeline, "check", "review-v2", {"check-Z": (answer.ref,)})
```

A normal return imports committed posts from [seat evidence](swarm.md) automatically.
After a crash or lost reply, use `pipeline.collect(record, reconciled=[report])` with the
matching supervisor [reconciliation](swarm.md#asking-the-host-about-unknown-sends).
An unknown send creates no link. Repeated evidence for one output keeps one link.
A reference cannot move to a different producer. A post seen before the seat's outcome
stays `pending` until collected with that outcome. The supervisor remembers a proven
post even if the local reply never arrives. A read only counts for a post if the
receipt precedes its send intent, or its submission for a result form. A later read cannot
qualify an earlier post. Conflicting host proofs quarantine the affected attempt and its
descendants, even across separate collections. `collect` returns the disputed seat numbers
in the supplied launch. Check `disputed` on attempts and `proof_conflict` on outputs.

For [continuation](swarm-resume.md), supply the same stage and rollout on the original
record with `Recovery.resume` set to the launch ID. The authorization callback receives the
selected `SeatPlan.provider` and `model` so it can check the actual routing before admission.
Only pristine seats can start. A separate authorized retry in a new record is another attempt.
Experiment assignment grants no permission to repeat a turn or send.

`pipeline.report()` gives a private snapshot. Look up a final reference in `outputs`, then
join its `run` and `seat` to `attempts` for the assignment, stage, baseline and immediate
`parents`. Follow those references to intake. The output's `samples` name its roots directly.
Each entry in `roots` carries the original enrollment, including experiment, stage and arm.
`cohorts` counts distinct roots. `attempts` includes planned seats and their recorded state.
`descendants` counts distinct produced references. `clean_control_roots` counts protected
roots with at least one clean output. Check the individual output's `clean_control` for
a final result. Mixed inputs, unknown ancestry or missing exact reads carry an exclusion
reason. Their descendants stay outside new draws and clean control results. These are
routing and receipt counts. Independent evaluation still determines quality.

This is single-host coordination on trusted private storage. A rollback or an independent
second store can lose reservations. Keep the original database and all records together
through recovery. Upgrade launchers, bridges and readers together before opting in. The
additional `pipeline` digest in the private EVIDENCE plan binds each launch to its decisions.
Older readers reject these plans. Existing launch formats and isolated comparison records
are unchanged. To opt out, finish or stop the pipeline and omit `stage` on a new run.
