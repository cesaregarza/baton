# Compare two workers

Use one role, one question and one set of limits. Change the model alone to study a model,
or the prompt alone to study a prompt. If a change also selects a different default effort,
the report attributes the difference to the worker configuration as a whole.

`baton swarm compare` uses scripted clients with fictional costs. It cannot launch a model process,
load code named by a file, read a board, post a result or promote a winner. For live work,
[`baton swarm launch --rollout`](#random-assignment-in-a-running-swarm) runs one worker per seat.
Omitting the option preserves existing [swarm launches](swarm.md) and their receipts.

## Try ten pairs

From the repository root, with Baton installed, run the following commands. Use a new directory
for each launch. Only the operator handles the reference key. To score a comparison,
pin it before the first worker starts.

```sh
inputs=integrations/swarm-comparison
record="$(mktemp -d)/trial"
baton swarm compare preview --spec "$inputs/paired.json" --reference "$inputs/reference.json"
baton swarm compare launch --spec "$inputs/paired.json" --record "$record" --reference "$inputs/reference.json"
baton swarm compare report --record "$record" --reference "$inputs/reference.json"
```

[The frozen example](../integrations/swarm-comparison/paired.json) asks whether two labels
name the same item. Worker A compares their first words. B compares the complete labels.
They see the same ten inputs each. A accepts three wrong matches, including Blue Ridge for
Blue River. B catches all three. Both lack evidence on one input. At fictional prices of
one and three millionths per start, A costs 10/6 per correct decision and B costs 30/9 in
those units. Both approve five genuinely eligible items, at costs of 2 and 6 per eligible
item. The normalization-only baseline also gets all nine scorable decisions right at
zero worker starts. These figures describe the scripts only.

The report counts a seat as `claimed` when its first reservation is durable. Among
claimed seats, `confirmed_started` requires completion or explicit client start evidence.
`may_have_started` includes claims interrupted before the adapter could return evidence.
`never_started` requires explicit evidence that no attempt started a client. The separate
`missing` count covers untouched seats. `attempts` includes every reservation, including
retries, and `confirmed_attempt_starts` counts only starts supported by evidence.

The [operator key](../integrations/swarm-comparison/reference.json) binds one verdict per
assignment ID to the rubric and the SHA-256 of the assignments, including their order.
Use `scripted.fingerprint(assignments)` to identify new inputs. Freeze and retain the key
independently. A missing source is JSON null. An unresolved label is `"unknown"`.
The evidence fingerprint guards against an accidental mix-up. It does not authenticate
the person who labeled the cases. Preview and launch compute the normalization baseline
before dispatch. Only the key digest enters the plan, and workers receive neither.
Use the same key for resume and scoring. A report without a key leaves quality unscored.
Omit the key at launch to run without scoring. That record cannot add a scripted key later.

To inspect the same scores in a browser, run
`baton swarm dashboard --comparison "$record" --reference "$inputs/reference.json"`.
Add `--json` to read the [compact snapshot](swarm-dashboard.md#read-as-an-agent) without opening a port.

## Change one thing

Edit a copy of the spec, keeping the task, output, rubric, evidence, seed and budget fixed.
The `b` object overrides only the named fields of `a`. For the following examples, set A's
model to `whole-label` and allow 60 simulated millionths for 20 starts. Choose one B patch.

| Question | B override | Evidence to inspect |
| --- | --- | --- |
| Does the prompt matter? | `{"prompt":"literal-v1"}` | a2 differs only in case |
| Does the harness revision matter? | `{"revision":"v1"}` | a3 has extra internal spaces |
| Does a different harness matter? | `{"harness":"plain","revision":"v1"}` | a3 also has outer spaces |
| How does a complete configuration compare? | `{"model":"first-word","prompt":"literal-v1"}` | Inspect a1 and a2 separately |

The example catalog supports provider `scripted`, prompts `literal-v1` and `ignore-case-v1`,
and the models and harnesses above. It has no tools. Its effort is `fixed` and its context
is `single`. Changing `mode` to `split` allocates five of the ten tasks to each worker
without overlap. A split has no pairs. The integer seed determines the order. A paired
replay shuffles the twenty independent starts.

Preview resolves both workers before dispatch. The two workers share the starts,
concurrency and spend ceilings. The offline runner is sequential, even if permitted
more concurrency. Reserve room for every configured retry on each assignment. Set
`spend_micros` to an integer for a bounded comparison. Null means the comparison has
no spend bound. A bounded comparison requires a guaranteed maximum per attempt.
Neither arm can change the shared permissions or limits.

## Inspect a stopped comparison

```sh
baton swarm compare report --record "$record"
baton swarm compare resume --spec "$inputs/paired.json" --record "$record" --reference "$inputs/reference.json"
```

Only the second command can start work. The saved plan pins the resolved versions, the
adapter revision, the assignment evidence, the seed, the schedule and the shared budget.
Resume checks the whole plan and refuses drift. Each start has a durable claim before the
client is called. An interrupted claim remains uncertain and spends its reservation.
The plan ID is reproducible. Each launch also has its own run ID, retained through
resume and checked against every receipt. Check `halt_reason` and `resumable_seats`
to distinguish a permanent stop from a record that still has work available.
Only a definite, retryable error can use that arm's retry allowance. A change of actual
worker or a charge beyond the guaranteed ceiling stops further dispatch. Preserve the
record and investigate. Never roll back the directory to an older counter or discard a
claim to obtain another attempt.

## Random assignment in a running swarm

Suppose a checker should cite its evidence more precisely. Try an extra instruction on a random
10% of the checkers while the rest keep their usual prompt. Save this JSON as `rollout.json`.

```json
{
  "experiment": "cite-lines-v1",
  "percent": 10,
  "seed": 42,
  "candidate": {"brief": "Identify the exact line supporting each statement."}
}
```

By default every seat in the launch is eligible. In a swarm with mixed roles, use `--assignments`
and add a list such as `"eligible": ["check-2", "check-7"]` to the JSON to limit the experiment.
Only these assignment IDs have a chance of receiving B. Other seats run their ordinary assignments,
show `arm: "outside"` and stay out of both groups' totals. All seats share the same capacity.
An empty list, duplicate IDs, unknown IDs or a list with `--agents` is refused.

The following command **runs real workers** with the usual board access and potential cost.
It requires the [ordinary setup](swarm.md#set-up), a suitable goal and an authorized launch.

```sh
record="$(mktemp -d)/run"
baton swarm launch --workspace example --provider codex --model "$MODEL" --agents 20 \
  --goal "Check the open questions against the shared notes" \
  --rollout rollout.json --record "$record"
baton swarm inspect "$record"
```

* A uses the ordinary launch settings. B inherits them and changes at least one of `model`,
  `provider` or `brief`. The brief adds up to 20,000 characters after the usual instructions.
  The candidate cannot change the task file, tool policy, result form, queue, concurrency or timeout.
  Both providers must prepare successfully before any guest is bound, even for a 0% or 100% draw.
  They get separate scratch directories. A failed B turn never falls back to A.
* Use a short machine ID for `experiment` and a whole `percent` from 0 to 100. Each seat has that
  probability of receiving B. Small runs can have zero B seats. A 50% draw can be uneven.
  For exactly balanced groups on frozen inputs, use the offline split above.
* Omit `seed` to draw one random 63-bit integer per launch. A supplied seed must be between 0 and
  9223372036854775807. With `--assignments` in place of `--agents`, the same workspace, experiment,
  seed and assignment ID and version give the same bucket across waves, subsets and queue orders.
  For a shared goal, seat numbers start at 1 in each launch. Omit the seed for independent waves
  of those seats. The launcher fixes the draw before dispatch and never reloads a file mid-run.
* `launcher.launch(rollout=...)` takes the same object. When both arms use the same provider,
  its instance must support independent [per-arm preparation](swarm.md#adding-a-second-provider)
  and concurrent turns. Give a stateful B harness a distinct provider name and its own
  `candidate_client=`. The CLI accepts registered providers only. Use trusted, versioned
  identifiers and keep the original settings privately. The record identifies the requested client
  and model. Only the provider could attest to what model it actually served.

For a local allocation preview, call `baton.swarm.rollout.draw(spec, workspace, provider, model,
keys, agents)` with the list of assignment ID and version tuples, or `None` for a shared goal.
Pass the returned seed back in the launch spec to keep the preview. This calculation checks the draw
only. Native launches have the [ordinary limits](swarm.md#limits-and-who-sets-them) and no spend cap.

`swarm inspect` shows `run.rollout` with the seed, percentage, A and B, the brief digest when used,
and the arm for every seat. A digest covers the workspace, ordered seat identities and seat count.
Run-level provider and model say `mixed`. Each seat lists its arm,
provider and model, even if it never started. Check `state` and `outcome` alongside the planned
and completed totals in `arm_counts`. Older readers reject rollout records. Upgrade readers first.
The draw gives no authority to repeat work. Preserve the record and [reconcile unknown sends](swarm.md#asking-the-host-about-unknown-sends).

For ordinary rollouts both arms use the shared board and may see one another's posts.
Use [pipeline stages](swarm-pipeline.md) to restrict assigned reads and preserve sample eligibility
across multiple launches. The launcher adds no arm
label to prompts or posts. A completed turn says nothing about the quality of its answer.
Use separate independent review for quality and the offline workflow for isolated replay.

## Connect a consuming application

Use the Python API with a trusted [adapter](../baton/swarm/comparison/adapter.py).
The operator chooses the adapter in code. Keep domain rules, prompts, credentials,
reference labels and publishing in the application. Use opaque, nonsecret catalog IDs
throughout the spec. A prompt ID must identify immutable content. Change the adapter
revision if any supported mapping or default changes.

```python
from baton.swarm import comparison

plan = comparison.prepare(spec, adapter)
summary = comparison.preview(plan)
plan, attempts = comparison.launch(spec, adapter, record)
# Later, a read-only viewer can open a private directory without any adapter.
plan, attempts = comparison.load(record)
view = comparison.report(plan, attempts, score=independent_scorer)
```

Pass a Path for `record`. The adapter's `preflight` checks the shared task, output,
rubric and evidence and returns the digest of an optional reference key. The consumer
must verify that digest when grading against a key. The adapter resolves supported combinations,
including inherited defaults for effort and context, and quotes the enforceable cost
ceiling for one attempt. A worker receives a copy of its configuration, one ID and its
evidence, the common role, task and output contract, and a fresh temporary directory.
The runner never passes an arm, previous answers or a scoring key. The trusted adapter
must isolate client memory, processes, files and tool access. A temporary folder alone
cannot sandbox arbitrary code. The included clients are pure local functions.

Return `status`, `actual` (the actual resolved worker fields) and `answer`. On a failure,
set `client_started` to true or false only when known. Otherwise omit it. Status can be
`completed`, `error` (safe to retry), `timeout` or `uncertain`. Report only observed counts
for `input_tokens` (including cached input), `cached_input_tokens`, `output_tokens` and
`cost_micros`. Leave unavailable measurements null. The scorer receives just the assignment
ID and a copy of an answer. Return one of `correct`, `eligible`, `false_approval`, `miss`, `wrong`,
`unknown` or `no_evidence`. For recovery tasks, record a normalization-only result before
the comparison and use `eligible` for correctly approved recoveries. They count toward
both correct decisions and eligible recoveries. A correct rejection counts only toward
correct decisions.

Use the read-only report for the viewer. Deltas are B minus A. Totals include retries.
Unknown costs and ratios with no verified successes are null. Check incomplete pairs,
missing telemetry and disputed cases before interpreting any change. Authorized operators
can join disagreement IDs to the private answers by assignment and arm using `load`.
Never serve the underlying files. They contain input evidence, responses and requested
and actual settings. Keep the record outside shared directories and source control.
