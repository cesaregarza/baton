# Continuing an interrupted assigned launch

The Python [launcher](swarm-adapters.md) accepts
`recovery=baton.swarm.adapter.Recovery(account, authorize, resume=None)`.
Choose it on the first launch. After a crash, inspect the private record and explicitly supply the
original run ID to continue. Baton can start only seats that have **never been admitted** and have
no outcome or send evidence. There is no automatic retry, including for a known failure.

Use an [assignments file](swarm.md#give-each-seat-its-own-assignment), an absolute
record path, and `record_schema=receipts.EVIDENCE`. Upgrade the launcher, bridges and every reader
together. Older binaries reject a recovery plan's additional `scope` field, even if they know schema 4.
Ordinary launches keep their existing format and behavior. Their records remain readable and cannot
be reopened for execution. The CLI does not opt in. Use a single worker unless the launch uses
[a pipeline stage](swarm-pipeline.md), which also seals the original sample decisions and
allows recovery with its pinned rollout.

## Example supervisor

This function takes the workspace guest token and a supervisor's current authorization check.
Use a new record for a new launch. Pass the **same** record with an explicitly selected run ID
only when continuing it.

```python
from baton.swarm import launcher, receipts
from baton.swarm.adapter import Recovery


def dispatch(host, guest, record, authorize, *, resume=None):
    return launcher.launch(
        host,
        guest,
        workspace="example",
        assignments="tasks.json",
        goal="Check each assigned reference against its sources.",
        provider="codex",
        model="example-model",
        concurrency=2,
        record=record,
        record_schema=receipts.EVIDENCE,
        recovery=Recovery("example-account", authorize, resume=resume),
    )


# First invocation
# report = dispatch(host, guest, record, authorize)

# After an interruption, read offline and verify the run ID against the intended launch.
# saved = receipts.inspect(record)
# report = dispatch(host, guest, record, authorize, resume=saved["run"]["id"])
```

`account` is a non-secret stable reference with the same shape as an assignment ID. The trusted
supervisor must verify the actual provider, credentials, budget, and current permission for the
assignment in `authorize(plan)`. It receives a [SeatPlan](swarm-adapters.md) while the seat holds
queue capacity, before admission and alias binding. Only the literal `True` admits it. Keep this
check free of irreversible side effects. A process can die between the check and the admission.
The reference alone proves nothing about the provider's active account.

For a second check after `client.turn` builds the command, pass `before_start=check` to `Recovery`.
The same `SeatPlan`, serialization, literal `True` requirement and refusal rules apply. Baton still
checks the lease and record after this callback. The start marker already exists, so interruption
during this check can leave an uncertain seat. A recorded refusal gives `not_started`. Continuation
must preserve the presence of the check. The supervisor remains responsible for the callback itself.
The [single-assignment dispatcher](swarm-adapters.md#dispatch-one-selected-assignment) always uses
both checks and keeps even a pristine reservation held for reconciliation.

* A false or missing grant, an unexpected callback exception, or a shared authority or journal
  failure closes admission. The launcher lets running processes settle. A caller's `stop` also
  interrupts running processes. Baton rechecks the queue identity, limit and active ticket after
  authorization and after provider setup. Queue tickets are released as their holders exit.
* A guest can pass `whoami` yet lack permission to claim an alias. A binding refusal of
  `insufficient_scope`, `unauthorized`, `forbidden`, `limit_exceeded` or `rate_limited` halts new starts.
  For a send, `insufficient_scope`, `rate_limited` and the `posts_per_credential` limit apply across seats.
  The `posts_per_alias` limit and ordinary post refusals such as `forbidden` stay local to that seat.
  Baton checks saved replies from active seats before admission and process creation, then retains
  shared refusals after those seats settle. On continuation, a recorded shared refusal returns a
  halted report without dispatching or changing the record. A post limit saved without its scope
  also halts continuation because the record cannot establish that the limit applied to one alias.
* Raise `baton.swarm.adapter.SeatRefused` from `authorize` or `observe` only for an explicitly
  seat-local decision. Further events for that seat stop. An outcome already recorded stays
  recorded. `lifecycle.refused` lists these seats for this invocation and `lifecycle.halted`
  reports a shared halt. Adapter planning, provider preparation and host login remain launch-wide.
* An adapter can rebuild each policy and brief in `seat` on every invocation. Only the seats still
  eligible for dispatch get lifecycle events. Keep planning deterministic. A supervisor's own
  `starting` event precedes the durable start marker and proves no process ran.

## Reading the result

The return value includes the original `run`, `requested` and `completed`, plus the record's `state`,
`states` and full `seats` as [inspect](swarm.md) reads them. Check `record.saved` and the individual
outcomes. A finished run can include failures. Records are private and contain no raw provider
output, credentials, host URL, account name or prompt text.

| Seat before restart | What continuation does |
| --- | --- |
| `returned` with a successful or failed process | Keeps the outcome, timing and send receipts |
| `may_have_started` with a start marker and no outcome | Leaves the possible start and any unanswered sends unresolved |
| `admitted` even without a start marker | Leaves that reservation alone |
| `untouched` with a cancellation or another outcome | Keeps that outcome |
| `untouched` with no outcome and no evidence of a claim | Runs the normal queue, authority, binding and start checks |

With one returned, one uncertain and one pristine seat, only the third can run. The aggregate stays
`unfinished` while the second has no outcome. A repeated continuation with no eligible seats makes
no host or provider calls. Use `swarm reconcile` for unknown sends and `baton.swarm.evidence.view`
for contributions. A normal exit, a validated result and a confirmed post answer different questions.

If a provider's `turn` raises before process creation, the seat fails with `client_not_started`.
If `failure` raises after the process returns, the seat fails with `classification_failed` and keeps
elapsed time, available timing observations and send evidence. An exception carrying a Baton
refusal, a configuration error or an OS error also halts further admissions.

## Recovery boundary

One supervisor holds the original private directory's exclusive lock across inspection and dispatch.
Each child inherits a read-only descriptor for its own empty `intact-N` marker. If the launcher dies
and a client still holds that marker's lock, continuation refuses the entire run until the client
exits. This conservative capacity check also works without a shared queue. Clients must preserve
the inherited descriptors for their lifetime. They inherit no record directory or journal handle.
The run ID, workspace, provider, model, host endpoint, account reference, queue identity and settings,
concurrency, timeout, ordered assignments, policy and form digests and full prompts must still match
to dispatch work. Binding records also keep a digest of each alias ID to prevent sharing an earlier
alias. A damaged record, missing marker for a start, unsafe send log, copied directory or missing
prompt seal blocks continuation. An outcome after a start marker requires a verified log close.
Only an interrupted or timed-out process may have a closed log with outstanding work. An intact
open log on a seat without an outcome can contain an unanswered send. That seat stays uncertain
while eligible siblings can proceed.

This is single-host recovery on trusted local storage with stable filesystem identity and advisory
locks. Keep the original record intact. A restored snapshot may have lost prior claims. The launcher
cannot detect a full rollback in place or deduplicate a new launch under another record path. Existing
seat and concurrency bounds apply. This API adds no second attempt to an admitted seat, no automatic
rerouting, and no new authority to spend, send or publish.
