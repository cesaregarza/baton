# Restricted launches with a launch adapter

A launch adapter lets a program you trust shape and watch an
[assigned swarm launch](swarm.md#give-each-seat-its-own-assignment) without touching Baton's internals. Your
program calls `baton.swarm.launcher.launch` itself and passes an adapter object. The adapter does three things.

- It gives each seat a brief, which is extra words in that one seat's prompt.
- It gives each seat a policy, which takes tools and `send_message` arguments away from that seat.
- It is told each step of each seat as the launcher takes it.

It can also hold a seat to [one validated result](#one-validated-result) in place of free-form posts.

`baton swarm launch` on the command line is unchanged and sets no adapter. Assignments, their IDs, versions
and targets, the saved record, `swarm inspect`, `swarm status` and `swarm reconcile` all work as
[Launching a swarm](swarm.md) describes. The adapter adds to them and replaces none of them.

## The supported interface

These names are the interface. Everything else in `baton/swarm`, and every name that starts with an
underscore, can change without notice.

| Name | What it is |
|---|---|
| `baton.swarm.launcher.launch(..., adapter=, client=)` | The launcher. `adapter` is your launch adapter. `client` is your own provider object. |
| `baton.swarm.adapter.LaunchAdapter` | The base class to subclass. It has `interface`, `seat` and `observe`. |
| `baton.swarm.adapter.Seat` | What `seat` returns: an optional `brief`, an optional `policy` and an optional `form`. |
| `baton.swarm.adapter.SeatPlan` | What `seat` is given: `run`, `seat`, `agents`, `workspace` and the seat's `assignment`. |
| `baton.swarm.adapter.INTERFACE` | The revision of this interface. It is 1. See [Interface revision](#interface-revision). |
| `baton.swarm.policy.Policy` | One seat's limits. |
| `baton.swarm.planning` | `Goal`, `Gap`, `Observation`, `Proposal`, `Decision` and `dry_run` for [checking proposals offline](#check-planner-proposals-offline). |
| `baton.swarm.standing` | [Standing assignments](#continue-a-standing-assignment) with `Controls`, `Spec`, `Revision`, `Evidence` and `Batch.commit`. |
| `baton.swarm.observer` | `Observer.create`, `Observer.advance`, `Observer.cursor`, `Cursor` and `Result` for a [private cursor](#keep-a-private-observer-cursor) over verified `feedback.Snapshot` inputs. |
| `baton.swarm.reservation` | [Book one private child](#reserve-without-starting-a-worker) with `one`, `Offer`, `Request` and `parent_ref`. [Prepare the reserved assignment](#prepare-a-reserved-assignment) with `prepare`, `record_digest`, `Claim`, `Preparation` and `Prepared`. Check it with `inspect_claim` and `ClaimEvidence`. |
| `baton.swarm.dispatch` | `one`, `Selection`, `Request` and `record_path` for [one reserved assignment](#dispatch-one-selected-assignment). |
| `baton.swarm.results.ResultForm` | The one result a seat may post. See [One validated result](#one-validated-result). |
| `baton.swarm.providers.Provider` and `Turn` | The three methods of a model client. See [Adding a second provider](swarm.md#adding-a-second-provider). |
| `baton.swarm.capacity.project` | Compare measured use, outstanding commitments and a proposed amount to one limit in a single unit. |
| `baton.swarm.queue.tickets()` | Each live reservation in the [shared local queue](swarm.md#share-capacity-across-local-launches), by its local ID. |
| `baton.swarm.receipts.inspect` and `summary` | The offline reads behind `swarm inspect` and `swarm status`. |
| `baton.swarm.readings.Readings` | Share one record inspection across `evidence.view`, `recovery.reconcile` and `attention.rounds` for [one decision](design.md#choosing-the-assignment-boundary). Use `verify_snapshot` on `attention.rounds` to reject a stale board position before scoring. |
| `launch(..., record_schema=receipts.ATTEMPTS)` | Opt-in schema 2 of the record. It saves each `submit_result` when it arrives, each read by ID of an assigned target, and a digest of each seat's policy and form that its bridge must match. Upgrade every reader first. See [Ordered attempts and exact reads](swarm.md#ordered-attempts-and-exact-reads). |
| `launch(..., record_schema=receipts.DIAGNOSTICS)` | Opt-in schema 3. Schema 2, with the field and reason of each rejected result and the cause of each blocked one. Upgrade every reader first. See [Field and reason codes](swarm.md#field-and-reason-codes-for-rejected-results). |
| `ResultForm(..., kinds=, reasons=)`, `ResultForm.record_schema()` and `results.RESTRICTIONS` | The kinds one seat may submit, the reason codes its check may give, the least record schema such a form needs, and the revision of the `kinds` restriction. It is 1. See [Naming the kinds a seat may submit](#naming-the-kinds-a-seat-may-submit). |

## Check planner proposals offline

Run the [scripted planner](../integrations/swarm-adapter/plan.py) from this checkout. It uses two synthetic
gaps in a map legend. One is still on hold. No host, model, credentials or file of assignments is needed.

```console
$ uv run --locked python integrations/swarm-adapter/plan.py
east 9 held
north 9 eligible
```

The planner selects gaps and proposes work. Keep the following inputs under independent control.

- Supply `Goal` from the standing workspace goal and one approved worker route. Pin the instruction,
  role identities, allowed risks, seat policy with explicit tools and conversation, reviewer and worst-case
  cost including review. Bump the goal revision when steering it and the policy revision when changing limits.
- Supply `Observation` from a complete, trusted snapshot for that workspace and goal revision. The adapter
  maps each gap to a stable key, exact message targets, risk and prerequisites. Use prior native
  `assignment_id` values across **all** revisions for pending, held, uncertain and completed work.
  Supply accepted facts separately. Only accepted, unblocked dependencies count. Include only reachable
  independent reviewers, and the actual slots and budget remaining under the approved limits.

`Proposal.dump()` gives private `swarm-proposal/v1` JSON. Store it with the caller's private inputs if needed.
It contains the task and planner text. Keep both out of receipts and public logs. `Proposal.read()` checks
the saved record again. Its `assignment` object uses the same reader as an entry in `--assignments`.
Its ID is the gap key, its version the evidence revision, and its task must match the approved instruction
exactly. Rationale and expected outcome are untrusted descriptions. Never feed them to a worker as commands.

`dry_run(goal, observation, records)` reads the JSON strings and raises `InvalidRequest` for the whole batch
if any is malformed. Otherwise it returns one decision per proposal in descending priority, then key, then
input order. Only the first eligible proposal per key counts against simulated capacity. No decision
reserves a slot, records a claim, contacts a provider, posts a result or authorizes execution or release.
Repeated reads of the same snapshot give the same answer. The caller must establish snapshot completeness
and freshness. Dispatch must check current authority and availability again at claim time.

### Dispatch one selected assignment

Use `dispatch.one` from a trusted Python supervisor. It can contact the host, bind a guest and run
a process. There is no CLI, schedule or automatic retry. The [fictional scenarios](../tests/test_swarm_dispatch.py)
use temporary storage, local test hosts and scripted clients. An atlas editor reads one assigned post.
A vacancy researcher uses a private listing with no board tools. Run them offline with
`uv run --locked pytest -q tests/test_swarm_dispatch.py`.

A simultaneous queue update can briefly prevent the supervisor from reading its active ticket.
At admission and process start, dispatch waits up to one FIFO polling interval for that read.
It checks the same queue, reservation, deadline and stop signal. It never reruns a grant callback,
reserves another seat or repeats an assignment to recover the read. If the lock stays busy and
the receipts confirm no start, the dispatch result is `held` with `outcome=not_started` and
`reason=queue_busy`. The durable reservation still counts. Snapshot readers remain nonblocking.

```python
from baton.swarm import dispatch, planning


def offer(host, guest, *, read_snapshot, inputs, authorize, store, client, stop, now):
    def select():
        # Reopen and authenticate the same reviewed snapshot on each call.
        goal, seen, records, expires = read_snapshot()
        for decision in planning.dry_run(goal, seen, records):
            if decision.reason == "eligible":
                proposal = decision.proposal
                stage, aliases, brief = inputs(proposal.assignment.id)
                return dispatch.Selection(
                    goal=goal,
                    seen=seen,
                    proposal=proposal,
                    stage=stage,
                    aliases=frozenset(aliases),
                    brief=brief,
                    expires=expires,
                )
        return None

    return dispatch.one(
        host,
        guest,
        store=store,
        account="pool-7",
        provider="reader",
        model="baseline",
        client=client,
        select=select,
        authorize=authorize,
        stop=stop,
        now=now,
    )
```

The application supplies a complete observation and the first eligible proposal. Choose a permanent
assignment ID for the work and include every equivalent ID in `aliases`. Use a distinct ID for a
different task, including a second reader. Pin the reviewed inputs in the policy revision. Pass
only the intended private context as the brief. Keep planner text, secrets and unrelated evidence out.
The selector must be deterministic and safe to call from both supervisor and launcher threads.
It can return `None` for an idle snapshot. A changed selection stops this call, even if another
proposal is eligible. The launcher also accepts a single native `Assignment` directly in Python.

Provide the original [pipeline stage](swarm-pipeline.md) with its pinned baseline. Register sources
through intake first. Board parents come from assignment targets. Tool-free work needs a registered
private reference in `Stage.private_inputs`. Missing or disputed ancestry blocks dispatch. The pipeline
keeps sample control and prior enrollment. This route makes no experimental draw.

Use an absolute, existing owner-only 0700 record store, separate from the pipeline and the
[shared queue](swarm.md#share-capacity-across-local-launches). All writers must share the same
original stores, host, queue and identity map. Baton checks every known name, including dangling
links. Under the pipeline write lock it checks prior decisions across versions and exclusively
creates the [recovery record](swarm-resume.md) at `record_path(store, workspace, key)`, named
`workspace.key`. It commits before host login. A crash between creation and commit can leave a
record without a decision. Keep it held. The lock ends before waiting in the queue.

Return exactly `True` from `authorize(request)` only for a current grant covering the exact
`request.selection`, host, account, provider, model, store and queue. There are three checks.

| Phase | What the caller can verify |
|---|---|
| `reserve` | Before attempting the record. No run or ticket yet. |
| `admit` | The native run and active queue ticket, before alias binding. |
| `start` | The same run and active ticket after turn construction, before final lease and record checks. |

At each phase Baton repeats dry admission on the reloaded selection and checks identity, STOP and
expiry using the supplied aware clock. Use a shared `threading.Event` for STOP. The authority owns
current credentials, route and review availability, complete cross-writer history and coordinated
budget including review. A preview cannot reserve spend. Maintain the grant through process creation.
Keep provider preparation and turn construction free of external effects. A bridge policy cannot
isolate a client from the filesystem or network.

For a credential with a [workspace profile](swarm-profiles.md), pass `profile=turn.profile` from
`launcher.profiled` for that same credential. Anything but that validated object is refused. Each
`request.profile` shows it to the authority, which must also cover it. The launcher confirms it with one
pinned `whoami` before the record, pins its revision on every host request and saves it in the plan.
A changed or different profile found by that check stops the dispatch, held with no record, reservation
or worker. A later revision change, while binding aliases or running, can leave records and held
reservations. Reconcile them before any new offer and never repeat uncertain work. A `returned` result requires the saved profile to match. Without `profile`, dispatch is unchanged.

`idle` means the selector returned no work. `refused` means preflight failed. `held` covers a
collision, refusal after reservation, failure or missing confirmation. Even a completed turn stays
held if a send has an unknown outcome or the policy did not offer sends. Inspect the original record
and reconcile uncertainty. A record name alone does not prove the record exists. `returned` requires
a completed turn and matching saved evidence. It grants no review credit. Use `Pipeline.collect`
for separately attested private outputs. Validation, acceptance, new observations and publication
stay with the caller.

Upgrade readers before opting in. Compare legacy records, aliases and holds against the same
fictional cases before retiring a wrapper. To roll back, stop new dispatches and preserve all
records and pipeline history. Never move, prune or replay a reservation. Independent stores,
omitted aliases, rollback or writers bypassing this contract can defeat duplicate prevention.

### Follow a finding into the next assignment

Run the [offline example](../integrations/swarm-adapter/iteration.py) with a scripted planner, reader,
reviewer and host replies. It reads only the fictional pages passed to the reader and reviewer.

```console
$ uv run --locked python integrations/swarm-adapter/iteration.py
verified 0 planned
menu eligible
verified 1 planned
ingredients.msg_fedcba9876543210 eligible
menu.msg_fedcba9876543210 queue_full
verified 2 planned
menu.msg_fedcba9876543210 eligible
verified 3 idle
```

The initial observation has one missing menu and an unrelated unresolved reservation. The reader finds a
branch source on the page. Only independent acceptance exposes that source to `discover`. A link back to
the same page creates no branch work. Each new assignment depends on the first key and targets the branch
source and the accepted result post. A goal change gives the ingredient check the one available slot first.
Each verified field costs four simulated units including review.
Inspect the returned snapshot's `outcomes` for assignments, result post IDs, review post IDs and statuses.

`baton.swarm.feedback.observe` takes the original root gaps, other occupied keys and remaining limits in
`base`. Supply a complete, disjoint set of `Attempt` inputs with their original goal, admission snapshot,
proposal JSON and latest evidence. It rechecks each assignment, applies the native finding form and checks
both scripted receipts. The review must come from the designated reviewer, name the exact post with a
review reference and explicitly accept its payload. A link alone grants nothing. The fixture uses
deterministic, expired request IDs to bind each reply to the proposal, role and send. It assumes the caller
authenticated those inputs. There is no host lookup, durable verdict or publication.

`tick` compares the event position and snapshot with the last one processed. Supply both again after a
restart. A duplicate or unchanged wake skips planning. An interrupted attempt or unresolved receipt keeps
its key uncertain. A returned post awaits review. A refusal or rejection holds the key, including a refused
review send (`review_refused`). A missing or malformed review receipt stays uncertain (`unconfirmed_review`).
`recheck` applies STOP, freshness, scope and capacity again just before the scripted read. The observer owns the cursor,
completeness of the evidence, revisions and resource accounting. The example stores nothing and cannot
detect an omitted attempt. Real claims, recovery, receipt reconciliation and live adapters remain separate.

## Keep a private observer cursor

Use one trusted supervisor host and one private local directory per workspace. Initialize it **once** with
`Observer.create(directory, workspace)`. Reopen the same directory on each event or scheduled reconciliation.
The supervisor owns the schedule, authenticates owner controls and supplies a monotonically increasing
event position. A position may skip ahead because every observation must include the complete history.

```python
from baton.swarm import feedback
from baton.swarm.observer import Observer


def wake(directory, workspace, position, pin, replay, planner, *, stopped, grant=None):
    def preview(at, previous):
        current = replay(at, pin)
        return current, feedback.tick(current, planner, previous)

    observer = Observer(directory, workspace)
    return observer.advance(position, pin, preview, replay, stopped=stopped, grant=grant)
```

The adapter retains immutable inputs under independently authenticated SHA-256 pins. Its local
`replay(position, pin)` must reopen and verify that exact input, including receipt references,
all referenced evidence and the original assessment time, and reconstruct the snapshot without planning.
Use `feedback.observe` for the scripted receipts above. Verify freshness and completeness of each new input
independently. No cursor can discover a missing first observation, unauthenticated role or omitted private
record. Both callbacks must be deterministic, local and free of external effects.

The private SQLite store records positions, pins, snapshot digests and STOP state. A writer checks the
previous snapshot against its saved digest, including adapter dataclass fields. A missing archive, a
conflicting position, a backwards revision, a dropped occupied key or a changed confirmed review blocks
advance. The first accepted finding stays bound to its assignment by digest even if a later hold hides
the finding. Preserve original proposals and update their evidence as uncertainty clears. Advance the
goal revision when steering and the assignment version when changing the instruction.

Use `with observer.cursor() as cursor:` to inspect one read-only snapshot while checking a
local condition. Compare both `cursor.position` and `cursor.pin` with the expected input.
Both are `None` before the first applied observation. A newer unchanged wake still advances
the position. Any non-null `cursor.stopped_through` means STOP, even with an exact match.
Hold work on missing, stale or unreadable evidence. Leave the context promptly and repeat
checks at each decision. This read never previews, replays, grants authority or changes STOP.

Inspect `Result.status` and `Result.position`, the last committed observation position or `None`.

| Status | Effect |
|---|---|
| `advanced` | Committed a material change. Inspect `snapshot` and the adapter's `report`, including any idle or refusal reason. |
| `unchanged` | Committed a newer position with the same snapshot. No preview or report. |
| `duplicate_event` | Redelivery of a recorded position or a superseded pin. Retain the latest snapshot without a preview or report. |
| `stopped` | Blocked previews and retained the last observation position. No snapshot or report returned. |

Use the independent `stopped=True` argument as soon as STOP is known, including on a repeated or older
event. It bypasses the input pin and both callbacks, so it works even when the archive is unavailable.
If the adapter discovers STOP inside `replay`, a correctly routed stopped snapshot takes precedence over
malformed evidence. If the adapter cannot return a snapshot, the supervisor must signal STOP separately.

To resume, supply an explicit owner grant bound to a **new** event by passing its position as `grant`.
It must exceed every recorded event position, including deliveries of superseded pins, and every position
seen while stopped. The observer commits that cutoff before invoking callbacks. A failure or interruption
requires a newer grant. An old pin cannot restore withdrawn capacity or release STOP. A fresh grant on the
latest unchanged input can release STOP without producing work. Never infer a grant from an incoming wake.

SQLite serializes previews and commits before returning. A crash before commit leaves the previous
cursor. A crash after commit can lose the reply, and replay suppresses a second offer. Reconcile against
the [native launch records](swarm-resume.md) before deciding what happened. Preserve the directory and
archives on failure. Recreating or rolling back the store can lose STOP and duplicate previews.
The observer makes no claim, retry, start or publication. A separate [dispatch](#dispatch-one-selected-assignment)
must recheck current authority and STOP independently.

## Continue a standing assignment

Use `baton.swarm.standing` from a trusted supervisor. The adapter decides **when** evidence changes,
which periods are due and how to catch up after an outage. A standing assignment says **what** may
be considered on those wakes. A normal worker handles one occurrence. No agent has to stay alive.

### Give a successor control

Reopen the same `Observer` for this workspace. Construct `Controls` with local callbacks bound to
the current authenticated caller. Never take these callbacks or the author's name from a proposal.

- `authorize(workspace, operation, id, spec)` returns the authenticated author for a current grant,
  or `None`. Check role, expiry, operation and scope each time. The operations are `list`, `inspect`,
  `create`, `revise`, `pause`, `resume`, `retire` and a separate `execute` for the supervisor.
  An edit needs authority over both the old and new scope. History needs access to every revision.
- `resolve(workspace, spec)` looks up the approved goal, route, scope and trigger in current grants.
  Return `(planning.Goal, meaning)` or `None`. Use an immutable version or digest for `meaning`
  covering all bindings outside the Goal. Baton pins both. Give a changed meaning a new reference.
  The goal includes the independent reviewer, policy and ceiling including review.

```python
from dataclasses import replace
from baton.swarm import standing

controls = standing.Controls(observer, authorize, resolve)
spec = standing.Spec("legend", "reader", "maps", "daily", priority=5, max_open=2)
created = controls.change("atlas", "create", spec=spec, reason="Check missed days too")

# In a later session with independent permissions
controls = standing.Controls(observer, successor_authority, resolve)
current = controls.history("atlas")[-1]
paused = controls.change("atlas", "pause", expected=current.revision, reason="Review backlog")
edited = controls.change(
    "atlas", "revise", expected=paused.revision, spec=replace(paused.spec, max_open=1), reason="One at a time"
)
controls.change("atlas", "resume", expected=edited.revision, reason="Ready")
```

`current()` lists visible heads. `history(id)` reads oldest first. After a lost reply reread that ID.
Creation requires absence, later writes require the exact revision, an edit preserves pause and
retirement is final. Reasons are private data. Only the first successful creation adds a table to
`observer.db`. No control operation advances the cursor or clears owner STOP.

### Pick one occurrence or guard a local batch

On each wake, call `controls.previews(source, planner, native=(pipeline, store))` for native work,
or omit `native` for a consumer with its own atomic store. Iterate until the first nonempty
`batch.proposals`. Active assignments are ordered by descending priority then ID. After each
commit or launch start again with fresh inputs. Missing controls, stale evidence, unavailable
grants or failed checks must hold a configured route. Never fall through to ordinary dispatch.

`source(revision)` returns a fresh `standing.Evidence` for that route with these fields.

- `snapshot` is a trusted `feedback.Snapshot` with the resolved goal and scoped gaps. Preserve
  all occupied keys, accepted prerequisites and current reviewers. Reuse one permanent occurrence
  key across edits, repeats, overlapping scopes and restarts. Use a new key for a new due period.
  `aliases` maps each occurrence key to a frozenset of its other names. Keep the map complete.
- For native dispatch, supply the same `scoped={standing_id: observation}` as `progress.report`.
  Include paused and retired origins in this workspace. The active entry must equal `snapshot.seen`.
  A missing origin keeps its returns charged. Omit `scoped` only if every snapshot carries
  workspace-wide pending, held, uncertain, completed and accepted keys across all origins.
  Refresh the evidence in the same form at every check. A native standing prerequisite needs
  acceptance in both the originating assignment's observation and the dependent route's snapshot.
- `expires` is an aware deadline. `outstanding` maps each unresolved external key to its standing
  ID (or `None` for unrelated work) and worst-case micros including review. Use an empty mapping
  only for known zero. The observation's free slots and remaining micros are the coordinated
  workspace allowances **before** these commitments and the native standing and prepared
  reservations in this pipeline. Deduct measured use and unrelated use once. Keep accepted work
  visible across all revisions. Unknown availability blocks admission.
- The planner runs outside the locks via `feedback.tick` and `planning.dry_run`. The same source
  can become eligible again when a control changes or a slot frees up. Use `Observer.advance`
  only for complete continuous histories. Keep partial batches on the consumer's own cursor.

For native work, use the first proposal, the original snapshot, its aliases and the matching
stage and brief in `dispatch.Selection(..., standing=batch)`. Return this selection from
`dispatch.one`'s selector. Baton reloads the batch's evidence at booking, admission and start.
The separate dispatch authority checks the host, account, provider, model, queue and store as
usual. A profiled route checks the reserve grant before host preflight and again under the booking
lock. Keep all grant and evidence callbacks local, bounded and free of external effects.
Booking takes the observer lock before the pipeline lock. Both are released before queue waits
or host calls. A waiter checks for withdrawal outside the queue lock. The final local guard
ends immediately after process creation. A pause that wins prevents the start. A child already
started finishes under the original revision. The private decision seals its origin and original
cost ceiling. Proposal v1, prompts and receipts are unchanged. Prepared children and host-issued
work have separate entry points.

Each native check reads the pipeline history and private receipts. Booking, admission and
start do this under both locks. Measure lock time as histories grow. Offline guards skip this
scan and check the consumer's supplied inputs and outstanding commitments.

For offline work, prepare the exact proposals outside the guard. Under the consumer's writer
lock, reload the latest local state through `source` and guard just the atomic publication.

```python
with catalog_writer():
    with batch.commit(proposals):
        publish_local_head(prepared)
```

A failure before entry publishes nothing. Never acquire the consumer lock from a Baton callback.
Store the original standing ID and revision with each issued occurrence. Recover lost replies
from that store. Neither the guard nor the preview issues packets, reserves seats or moves a cursor.

### Reconcile and roll back

Pass `scoped={standing_id: observation}` to `progress.report` for current deferred key digests
and independently reviewed outcomes. An absent observation leaves deferred work unknown.
Reports retain retired assignments and show pending, running, awaiting review, accepted, closed,
held, proven non-start (`not_started`) and uncertain attempts. Running means the live supervisor has a
possible start marker. A missing ticket alone proves nothing. Reconcile stranded work against
the original stores.

For a matched, finished return, put the occurrence in `accepted` only after independent
acceptance. After authorized closure of a confirmed failure or independently rejected result,
put it in `completed` alone. This shows as `closed` and frees capacity without satisfying
prerequisites. Never infer this decision from a worker's `completed` receipt. Pending, held
or uncertain evidence on any sealed name prevents release. Preserve the key and aliases
even after closure or proven non-start. Only a new occurrence can run.

Upgrade **all** readers and writers before enabling a route. Share the original observer, pipeline,
private records, queue and coordinated limits across writers. Older writers cannot protect
standing aliases. To roll back, disable the consumer first, quiesce writers, reconcile outstanding
work and keep all stores. Keep old writers away from protected keys.

## Compare a proposed amount to a limit

`capacity.project(unit="micros", used=0, outstanding=4, requested=4, limit=8, inclusive=True)`
returns a projection with `total=8` and `fits=True`. With an exclusive limit, equality would fail.
Supply the same unit for every amount in one call. A missing amount (`None`) gives unknown
`total` and `fits`. Use zero only when the amount is known to be zero or already counted.
The supervisor decides which readings are current, which commitments remain outstanding and
which limits to check first. Calculating a total neither reserves nor releases capacity.

## Reserve without starting a worker

Use `reservation.one` only for an authorized private handoff on one supervisor host. It accepts no guest
token or client. It makes no host request, queue ticket or worker start. Existing previews remain read-only.
The trusted supervisor keeps the original pipeline, record store and observer in separate private
directories. Use the same three directories for every writer and keep the frozen inputs outside them.

1. Advance the observer on the complete verified evidence. Keep the current position and SHA-256 pin,
   including after a lost preview reply. Use that exact pin as the child policy revision.
2. Authenticate the completed producer and independent review. From its accepted `Outcome`, derive
   `ref = reservation.parent_ref(outcome)`. Register the retained answer with
   `pipeline.collect(parent_record, private=[parent], guard=guard)` where `parent` is a
   [PrivateOutput](swarm-pipeline.md#private-answers-recovery-and-results) naming the producer run,
   assignment, version and `ref`. Intake alone cannot prove production. Supply a local `guard(parent)`
   that rechecks the exact live receipt, current authority, expiry and STOP. It runs under the pipeline
   write lock immediately before each new private link. Only literal `True` permits the insert. A denial or
   exception rolls back the collection. A confirmed link needs no second insert or guard call. Never
   re-enter the pipeline or observer from the guard.
3. Supply a local, deterministic `select(current, previous)` that rebuilds the winner from the current
   verified snapshot, even on an identical redelivery. Return `None` for no eligible child. Otherwise
   return `reservation.Offer(selection=choice, parent=parent, receipt=receipt)`. The receipt is SHA-256 of
   the separately authenticated `receipts.inspect(parent_record)` encoded as sorted compact UTF-8 JSON
   with `ensure_ascii=False`. The [selection](#dispatch-one-selected-assignment) must have no tools or
   board targets, that single parent dependency and `Stage.private_inputs={child_key: (ref,)}`.
   Include every equivalent ID in `choice.aliases`. Never choose another child on a refusal.
4. Call the following operation with independently approved limits and an aware clock.

```python
from baton.swarm import reservation

result = reservation.one(
    observer=observer,
    position=position,
    pin=pin,
    replay=replay,
    select=select,
    store=store,
    provider=provider,
    model=model,
    max_pending=max_pending,
    max_pending_micros=max_pending_micros,
    authorize=authorize,
    stop=stop,
    now=now,
)
```

The operation holds `Observer.current(position, pin, replay, stop=stop)` across the pipeline write transaction.
That context yields the current and previous snapshots, or `None` on STOP. It verifies the saved digests
and refuses a superseded position or pin. Both callbacks must be safe to repeat without side effects.
Never write to the observer or pipeline from a callback.

`authorize(request)` must return literal `True` only after checking the trusted current authority,
fresh evidence and exact offer against the original producer receipt and approved route. Verify
`request.position`, `offer`, `provider`, `model`, both limits, the original `store` path and its
`store_identity` (device and inode). A copied parent can have identical bytes. Historical producer
receipts alone cannot authenticate their original directory. The supervisor owns that independent check
on every call. The limits cap all planned reservations in this pipeline by count and sum of approved
worst-case costs. Each reservation still requires space and budget in the observation itself.
Execution capacity and spend require a separate decision.

| Status | Meaning |
|---|---|
| `reserved` | Created one native decision, planned attempt and private EVIDENCE record with only the plan and seat binding. |
| `replayed` | Recovered the same intact, untouched reservation after a lost acknowledgement. No new work. |
| `idle`, `queue_full`, `budget_exhausted` | No selection or insufficient remaining reservation capacity. |
| `refused`, `stopped` | Current authority, input or STOP rules prevent booking. |
| `held` | Prior work, a disputed parent, a partial write or inconsistent proof requires reconciliation. |

Every result has `starts=0`. After a crash before booking, repeat the handoff with the latest authenticated
observation. After receipt creation, only a matching committed pipeline attempt and the exact original
record can recover the same run and seal. A record left behind by an interrupted transaction blocks reuse.
Preserve it even if it is empty. Never delete a claim, switch stores or fall back to dispatch.

Collection refuses planned reservations. To stop booking, set the shared stop event and signal the
observer's independent STOP channel. A STOP seen in the handoff persists even if evidence or authority
checks fail. Clearing the event still requires a fresh observer grant before booking can resume. Before
rollback, stop **all** writers and preserve the pipeline, observer, archives and records. Older writers
may ignore reservations or aliases. A booking has no assigned prompt or recovery scope and cannot be
resumed by the launcher. [Preparation](#prepare-a-reserved-assignment) and
[execution](#execute-a-prepared-assignment) require separate grants for that same reservation.

## Prepare a reserved assignment

Call `reservation.prepare` to bind one existing claim to a host, account and shared queue for later
inspection. Use a separate authorization check for preparation. The operation reads local evidence,
rebuilds the dispatcher's actual single-seat prompt and scope, and writes one digest to the existing
pipeline decision. The attempt stays `planned`. No guest login, provider, ticket, admission or start
is involved. Use the same host endpoint as the producer, a non-secret account reference and the
reserved provider and model. As in `dispatch.one`, the provider must name the supervisor's own
client. A shared local queue is required. Its availability is a snapshot and can change immediately.

Construct the claim from the authenticated current inventory. Match the exact reservation reply
`booked` to the pipeline attempt, original private record and observation archive. Check
`reservation.record_digest(path)` against the attempt's `record_digest`. It covers the original
directory, journal identity and intact plan and binding. A copied directory fails that check.

```python
claim = reservation.Claim(
    key=booked["key"],
    version=booked["version"],
    run=booked["run"],
    pipeline=booked["pipeline"],
    plan=booked["plan"],
    receipt=reservation.record_digest(path),
)
result = reservation.prepare(
    claim=claim,
    observer=observer,
    position=current_position,
    pin=current_pin,
    replay=replay,
    select=select,
    store=store,
    host=host,
    account=account,
    provider=provider,
    model=model,
    max_pending=max_pending,
    max_pending_micros=max_pending_micros,
    authorize=authorize_preparation,
    stop=stop,
    now=now,
)
```

Outside a grant or pipeline transaction, call
`reservation.inspect_claim(pipeline=pipeline, store=store, claim=claim)` to check both stores.
Compare its `receipt` to the fingerprint of the complete inspected record and its `binding` to
the independently retained handoff digest. A `planned` claim has no binding. A `bound` claim has
a saved digest, but only fresh preparation can check it against a proposed route.
A `consumed` claim can already have an `output` digest while terminal confirmation is still missing.
Only `returned` and `not_started` report a verified settlement. Hold on `InvalidRequest`.
This read cannot authorize, settle, release capacity or establish review.

Use the latest committed observation for `position` and `pin`. The original pin stays in `claim.plan`.
The trusted `select(snapshot, own)` must reopen verified inputs and return the deterministic winning
`Offer`, or `None`. It runs on the original observation with `own=None`. One later distinct observation
may show that exact claim as pending. In that case the selector runs again with the full current
snapshot and `own=claim`. Verify that the pending item matches the sealed inventory. Rank a temporary
copy with only `own.key` removed from `seen.pending`. Return the winning offer using that copy.
Never change the observer or remove another pending item.

The same proposal must still win with its original priority, parent, aliases, expiry, stage and brief.
Only the observation revision and input pin may change in the winning proposal. The original assignment
version stays reserved. Changes to the goal, reviewers, gaps, outcomes or other claims trigger a hold.
So does an intervening distinct observation. Identical redeliveries are allowed.

The supervisor supplies two separate limits.

- `free_slots` and `remaining_micros` describe current execution capacity and unspent authority,
  including the work being prepared. They must cover at least one seat and its full `ceiling_micros`,
  including review. A planned claim has not yet used a queue ticket or spent that budget.
- `max_pending` and `max_pending_micros` cap the total number and cost of outstanding reservations.
  Preparation counts the existing reservation once. Pass the approved totals without subtracting it again.

For example, one pending claim with a ceiling of four micros fits pending limits of one seat and
four micros. It can be prepared with one free execution slot and four micros still authorized.
If a separate budget system reports only the balance after withholding commitments, independently
verify what is still authorized for this exact claim. Never infer an allowance from a pending key.
Zero free slots or an insufficient current balance blocks preparation even on replay.

Under both locks, `authorize_preparation(candidate)` receives a private `Preparation`. Check its original
`request`, current snapshot `current`, exact `claim`, `host`, non-secret `account` reference and `queue`.
Authenticate the original store and producer, current inventory, policy, role, route and remaining
resources independently on every call. Verify domain evidence that a generic snapshot cannot express.
Only literal `True` grants preparation. Baton asks again immediately before saving or returning the
binding, after reselecting and checking receipts and the queue. Read current authority each time.
Keep callbacks local, safe to repeat and free of side effects. Do not re-enter either transaction.
Use the shared STOP event and observer STOP channel as for booking.

On `ready` or `replayed`, the private assignment is `result.assignment.request.offer.selection`.
Its original task is `selection.proposal.assignment`. Keep the object in trusted memory only.
`result.binding` matches `handoff` on the same attempt in `pipeline.report()`. It binds the original
claim, store, prompt and execution settings, including the queue identity and final start check.
The binding grants no right to start. A later consumer must compare the binding and obtain independent
execution, admission and start authority. Ordinary dispatch and resume remain blocked.

Every result has `starts=0`. On `held`, `stopped`, `queue_full` or `budget_exhausted` there is no assignment.
Preserve both native records and reconcile before trying again. A crash before commit leaves the original
reservation intact. A lost reply after commit can recover only the same binding under fresh authority.
Until a separate, authorized outcome settles a reservation, it continues to count against both pending
limits indefinitely. Expiry, STOP and preparation never free space or spend budget. There is no automatic
release or retry.

## Execute a prepared assignment

The launcher derives the prompt and scope without calling an adapter or contacting a host.
After `execution.one` verifies the claim and consumes the key, the launcher runs that seat in
the locked original record. Execution retains the independent grants at reservation, admission
and final start, captures output and verifies settlement. Direct dispatch still calls
`launcher.launch` with a fresh record. Both paths use guest seats. A host-issued worker
credential belongs to a different assignment and cannot substitute for a guest login.

This is an opt-in trusted Python API. No scheduler, command or service enables it. For offline checks
use a scripted host and process boundary, as in `tests/test_swarm_dispatch.py`. Any actual host or
client use requires separate approval. Keep the original claim and binding, verified inputs and
review path available through recovery.

```python
from baton.swarm import execution

answer = execution.one(
    claim=claim,
    binding=result.binding,
    observer=observer,
    position=current_position,
    pin=current_pin,
    replay=replay,
    select=select,
    store=store,
    host=host,
    bearer=bearer,
    account=account,
    provider=provider,
    model=model,
    client=client,
    max_pending=max_pending,
    max_pending_micros=max_pending_micros,
    authorize=authorize_execution,
    stop=stop,
    now=now,
)
```

**The supervisor authenticates the login and client.** Baton binds the account reference and route,
but the authorization callback receives neither the bearer nor the client object. Authenticate both
against the approved account before calling. Verify their current authority on each callback.
Use preparation's callbacks and bounds with a separate `authorize_execution(request)`. Match
`request.assignment` to the full private `Preparation`, and check `request.binding` on each call.
Reopen the complete evidence and check current authority, review availability, STOP, worker capacity
and the remaining budget including review. Return literal `True` only for the requested phase.
Callbacks run under supervisor locks and can repeat. Keep them local and free of side effects.

1. At `reserve` the ticket is absent. Baton reranks and rechecks the original plan, route, prompt,
   grant, parent, aliases and limits. Under the original record's supervisor lock, it commits
   `consumed`, the execution scope and prompt digests, and zero process clearance to the existing
   decision before asking a client or host anything. It holds that lock through execution.
2. At `admit` the shared queue holds `request.ticket`. Baton checks again before claiming the alias.
   At `start` the same ticket must remain active. This check runs after building the turn and before
   creating a process. The original run, seat, version and journal remain in use. There is no generic
   resume scope. `reservation.origin_digest(path)` reads the original plan proof after appends.
3. A `returned` execution has a complete native receipt and an undisputed successful attempt.
   `receipt` is the fingerprint of `receipts.inspect(path)`. `output` is SHA-256 of the exact
   stdout bytes seen by the client's `failure` method. The supervisor retains those bytes privately
   for independent checking. Require the review to attest this exact output digest before linking
   a private answer. Both digests are private. No raw output enters the pipeline or report.
   `reviewed` stays false. Independently verify the answer before linking a private output or
   counting progress. Settlement never grants publication.

After loss of a response call
`execution.recover(pipeline=pipeline, store=store, claim=claim, binding=binding)`. It can commit a
fully proven terminal result after interruption. Use `execution.receipt` with the same arguments for
a read-only check of an already committed result. Prefer that read after the observer advances.
Repeating a booking or execution request against an older position can return `held`. Both recovery
operations work without a client, queue or wake, even
during STOP. A `replayed` result has `starts=0`. Never charge it again. A missing, partial, changed,
disputed or otherwise ambiguous receipt returns `held` and keeps the commitment. The initial call's
`starts` can be null when process creation is uncertain. Even an apparently untouched seat with a
`consumed` decision cannot be launched again. Reconcile it separately. Other assignments remain
eligible within the outstanding limits. Before consumption, `stopped`, `queue_full` or
`budget_exhausted` blocks this action without spending its grant.

An observer advance, **even an unchanged wake**, invalidates the position required at admission
and before start. A busy queue lock can also close admission. Prefer a quiet observation window
while the ticket waits. Never suppress STOP. When the supervisor no longer holds the record and
the journal proves the worker never ran, the owner may separately authorize releasing its pending
commitment. Use the same operation after a setup failure, bind refusal or abandoned supervisor.

```python
closed = execution.settle_not_started(
    pipeline=pipeline, store=store, claim=claim, binding=binding, authorize=authorize_cancellation
)
```

Authenticate every field of the private `Cancellation` against the independent inventory, including
the original pipeline, store, claim, binding, receipt fingerprint, seat state and outcome. Return literal
`True` only to close that exact non-start. Keep the callback local, without re-entering the pipeline.
Baton takes the original record's exclusive supervisor lock before the pipeline transaction. A live
supervisor blocks settlement. Process clearance must still be zero and the intact journal must
independently rule out a start. An untouched plan after a failed login or preparation is checked
against the prompt digest saved at consumption. A refusal, local setup failure or abandonment
before a start marker must have no send log or marker files. A marker can precede a denied final
check. Once recorded, it requires an intact marker, a complete send log with no effects and an
explicit non-start outcome. A missing or damaged log at that stage, uncertain start, disputed
attempt, output, send, or final process grant leaves the commitment held.

The result `status="not_started"` frees only pending capacity, never the key or aliases. The
original journal and native `outcome` remain unchanged, including a refusal, failure or null for
abandoned setup. This bookkeeping decision does not undo a host alias or prove that a host never
received a bind request. It cannot be collected or retried. Subsequent
`receipt` or `recover` calls can read this decision without granting it. Keep accounting for any
actual costs separately, including unreviewed work. A released commitment never restores spend budget.

To suspend dispatch, stop submitting work, set the shared event and latch the observer's STOP.
Let active processes drain or record their interruption. Preserve every decision, native receipt,
unresolved reservation, observation archive and private answer. For rollback, use readers that
understand consumed decisions and settlements. Keep older writers disabled. Never recreate a
store, clear a marker or change the key to escape a hold.

## Read progress without waking the supervisor

Use the original private observer, single-assignment pipeline and canonical dispatch record directory
for one workspace. Keep the report private. Key digests let you match an assignment locally and may be
guessable. The caller authenticates these stores and supplies a **read-only** archive reader that
reconstructs the snapshot at each recorded position and pin. It must work during STOP without a grant,
planner, board, live worker or network. Do not use a wake callback or re-enter the stores.
The reader opens SQLite in read-only mode and changes no application records. SQLite may still
maintain sidecar files such as the shared-memory index for a database using write-ahead logging.
Keep the original private directory intact, including any journal or sidecar files.

```python
from baton.swarm import progress

saved = progress.report(observer=observer, pipeline=pipeline, store=store, replay=replay)
```

- `stopped_through` is the persisted STOP cutoff, including stops with no usable observation. Reading
  it cannot grant a restart. `observations` lists each recorded position. A superseded redelivery
  contributes no counts. An unavailable archive or a replay mismatch leaves that position unknown.
  Read each successful entry as a snapshot, including repeated deliveries. Never sum the entries.
- Each observed key counts once in `states`, in order of uncertainty, hold, pending work, acceptance
  and completion. `awaiting_review` is an overlapping count from outcomes. `unoccupied_gaps` counts
  observed questions before checking priority or admission. Free slots and remaining budget are the
  values **at observation time** and may predate later reservations.
- `attempts` has one row per pipeline attempt. Join to `reservations` on **both** `(key_digest, version)`,
  where `key_digest` is `receipts.prompt_digest(assignment_id)`. A key can appear under several
  versions. A decision may have zero or multiple attempts. Keep unattached reservations and total
  commitments directly from `reservations`, once per decision, before joining. A matched receipt
  agrees with its stored run, seat, launch seal and assignment. A planned reservation also requires
  the untouched native plan, its original store and the recorded producer. `parent_runs` identifies linked producers with
  matched receipts. Intake has no producer. Check `excluded_outputs` separately for each attempt.
  It counts outputs excluded by lineage, including held results from turns with matching receipts.
  Zero can also mean no output. `coverage` describes the send log. Even a completed
  turn can have an unknown send. Preserve disputed, uncertain, divergent, ambiguous, missing, unreadable,
  mismatched or unlinked records for manual reconciliation. Check `orphan_records` in this workspace's
  filename namespace and the counts of unattached decisions and launches. `incomplete` flags gaps in
  the native inventory. Treat recorded commitments as partial whenever set. Inspect observation and
  queue statuses separately. Unreadable private stores raise `InvalidRequest`. No reading here proves
  eligibility, a review or permission to publish.
- Every outstanding reservation occupies one pending slot. `committed_micros` adds the corresponding
  ceilings once per decision, including missing receipts and previous preparations. Keep these commitments
  separate from observed occupancy. A verified execution or authorized non-start removes its commitment while
  preserving the attempt and lineage. If that proof is lost the reservation counts again. The
  supervisor supplies actual costs separately. `origin` locates the booking against distinct applied pins. An older
  pin lies outside preparation's immediate predecessor window. `binding` is `absent`, `digest` or
  `invalid`. A digest has the expected shape only. Preparation must recheck its contents and current
  permission. A malformed or null handoff flags an incomplete inventory and retains the commitment.
  A missing latest replay leaves the claim's `observed` state unknown.
- `queue` samples local pressure across workspaces independently. Unconfigured or unavailable capacity
  remains unknown. Queue tickets, reserved assignments and observation counts overlap. The SQLite reads,
  filesystem inspection and queue sample do not form a single atomic view. A concurrent change can require
  another reading. Never use this diagnostic report to release work, admit a worker, retry or clear STOP.

An adapter can return `progress.Measured`, a `feedback.Snapshot` with optional keyword-only counts.
Authenticate those counts in the original input and retain them for replay. The observer digest covers
them. `owner_attested.verified_units` and `total_units` measure the adapter's population at that cut.
Define the unit and how it is independently checked. `human_handoffs`, `planner_micros` and
`worker_micros` are cumulative handoffs and billed costs since the start of the run. Omitted counters
and original snapshots give nulls. Preserve the original snapshot type on historical replay.

The fictional [Jobs adapter](../integrations/swarm-adapter/jobs.py) starts from one archivist notice.
The [scripted dispatch scenario](../tests/test_swarm_dispatch.py) checks the returned date and related
vacancy against a separate copy before deriving the next assignment. A false date blocks discovery.
The archived observations show zero, one and then two checked vacancies. The test reopens both stores,
compares the original receipt lineage and reports the scripted invoices without another planner turn.

## A small supervisor

[`integrations/swarm-adapter/supervisor.py`](../integrations/swarm-adapter/supervisor.py) is a complete
example with synthetic names. A seat whose assignment names exact targets gets no broad read. It may read
those posts by ID, list their reviews, and post only in one conversation and only as a reply to one of its
own targets. A seat without targets may browse threads and cannot post. Its core is this class.

```python
from baton.swarm import launcher
from baton.swarm.adapter import LaunchAdapter, Seat
from baton.swarm.policy import Policy

INTERFACE = 1  # the revision of baton.swarm.adapter this was written for
RULES = "reply-only-2"  # this file's own name for its policy
BY_TARGET = ("get_message", "list_references")
BROAD = ("list_conversations", "read_history")


class ReplyOnly(LaunchAdapter):
    interface = INTERFACE

    def __init__(self, conversation):
        self.conversation = conversation

    def seat(self, plan):
        targets = plan.assignment.targets
        if not targets:
            browse = Policy(RULES, tools=("whoami", *BROAD))
            return Seat(brief="Read only. You have no way to post in this run.", policy=browse)
        exact = Policy(
            RULES,
            tools=("whoami", *BY_TARGET, "send_message"),
            send_fields=("reply_to",),
            conversation=self.conversation,
            parents=targets,
            messages=targets,
        )
        return Seat(brief="Read your targets by ID. Post your finding once, as a reply to one of them.", policy=exact)

    def observe(self, event):
        print(event)


report = launcher.launch(
    host,
    guest_token,
    workspace="example-workspace",
    provider="codex",
    model="example-model",
    assignments="tasks.json",
    record="/home/me/.local/state/baton-runs/example-replies",
    adapter=ReplyOnly("conv_0123456789abcdef"),
)
```

An adapter needs a launch with `assignments`. A launch with `agents` and an adapter is refused. The token is
the workspace's guest login, as for any launch. It is read from the environment and is never put in a
brief, a policy or an event.

## Interface revision

Two revisions appear in an adapter, and they are unrelated.

| | Who sets it | What it means | Where it shows |
|---|---|---|---|
| `interface` on the adapter | Baton, as `baton.swarm.adapter.INTERFACE` | The revision of this interface the adapter was written for. The supported revision is **1**. | Nowhere. It is only checked at launch. |
| `Policy.revision` | You | Your own name for one version of your rules. Baton saves it and never interprets it. | `policy_revision` in receipts, records and events |

The launcher refuses an adapter whose `interface` is not its own `INTERFACE`, and an object without `seat`
and `observe`, before it makes or asks anything. The number is raised when `seat`, `observe`, an event or a
`Policy` field changes meaning. `LaunchAdapter` sets `interface` to the current number, so a subclass that
says nothing always matches. The example pins `interface = 1` in its own file instead. A Baton whose
interface has moved on then refuses it, where an unpinned adapter would run under rules it was not written
for.

## The brief and the policy

The launcher calls `seat(plan)` once for each seat, in seat order. It does so after the assignments file is
read and checked, and before it makes a record, asks the host anything, starts a client or digests a prompt.
This is the one trusted point for a seat's brief and policy. `plan.assignment` has the seat's `id`,
`version`, `task` and `targets` from the file.

A brief is 1 to 20,000 characters that are not blank. It follows the seat's assignment in the prompt.

```text
Your assignment check-7, version 1:
Recheck the bakery's opening hours from the existing evidence
Targets, possibly unavailable: msg_0123456789abcdef
get_message, where offered, reads one by ID. List one in send_message references only to review or correct it.

Your brief:
Read your targets by ID. Post your finding once, as a reply to one of them.
```

A seat whose [result form](#one-validated-result) names its `kinds` is never offered `send_message`, and its
prompt leaves out the sentence about `send_message` references. Its targets line then ends after "reads one
by ID." Every other seat's prompt, and so its digest, is what it always was, a form without `kinds` included.

The seat's saved prompt digest covers the whole prompt, brief included. So two seats with different briefs
have different digests, and `swarm inspect` shows which digest each seat started on. The brief itself is
never saved or printed. Neither is the task.

A `Policy` has one required field and six optional limits. A limit left as `None` limits nothing, and a
policy with only a `revision` leaves a seat as it is without one, apart from `inspect_open_post`.

| Field | Rule | Effect on the seat |
|---|---|---|
| `revision` | 1 to 64 letters, digits and `.` `_` `-`, starting with a letter or digit. | None. It is your name for this version of your rules, and the only part of a policy that is saved. |
| `tools` | Names from the [tools a seat can have](swarm.md#what-a-seat-can-do). Any other name is refused. | The seat is offered only these. A call to any other tool is refused by the bridge. |
| `send_fields` | Argument names of `send_message`. | `send_message` takes only `conversation_id`, `text` and these. |
| `conversation` | One conversation ID. | Every `send_message` goes to this conversation, and a direct message is refused. `list_open_posts` lists this conversation only, and still lists every open post in it. |
| `parents` | 1 to 20 distinct message IDs. Needs `reply_to` in `send_fields` when that is set. | Every `send_message` must be a reply to one of these posts. |
| `messages` | 1 to 20 distinct message IDs. | `get_message` and `list_references` take one of these posts as `message_id` and no other. `get_message` loses its other way to name a post, by conversation and place. `list_references` still answers with the ID, kind, author and time of every post that reviews or corrects the target. |
| `reviews` | 1 to 20 distinct message IDs. Needs `references` in `send_fields` when that is set. | A send's `references`, when given, is a list of distinct `{"kind": "review", "message_id": ...}` entries for these posts. A correction is refused. |

`inspect_open_post` is the one tool a policy must name before a seat is offered it. A policy with no `tools`
leaves it out, so a policy written before the tool existed offers what it always did. When offered, it is
held to `conversation` and to `messages` like the other reads by ID, and keeps `resolution_seen`.

`report_outcome` must be named the same way, and is the one name in `tools` that no host has. It is the
bridge's own tool for a seat's one private conclusion about a post it inspected or read. It posts nothing. A
launch takes a policy that names it only with `record_schema=receipts.EVIDENCE`, and refuses it on any other
record before anything is made.
[Private conclusions, client counts and startup steps](swarm.md#private-conclusions-client-counts-and-startup-steps)
says what is kept.

`parents`, `messages` and `reviews` are three separate lists. A post the seat may read is not thereby one it
may reply to or review. Give the same IDs to each limit you mean.

A tool that reads or links exact posts is only as narrow as its limit. `get_message` and `list_references`
without `messages`, `list_open_posts` without `conversation`, and `references` without `reviews` all reach
whatever the host lets a guest reach. So set the limit, or leave the tool out of `tools` and `references`
out of `send_fields`. The other reading tools, such as `read_history` and `search`, have no limit of their
own here. Leave them out of `tools` when a seat should read only its targets. A limit narrows what a seat
can ask about, never what the answer holds. A pinned `list_open_posts` shows the other open posts of that
conversation, so leave it out too when a seat should see only its targets.

The seat's bridge makes one narrowed schema for each tool a policy limits and uses it in two places.

- **The offered schema.** The model is shown only the tools the policy leaves. A limited tool lists only the
  arguments the policy lets through and accepts no others. A pinned argument lists the only values it
  takes. A limited read keeps its one target argument and its paging arguments and nothing else.
- **The forwarded call.** Every call to a limited tool is checked against that same schema before anything
  is saved or sent. An argument the schema does not list is refused, whatever its spelling. It is never
  silently dropped, because dropping `reply_to` would turn a reply into a new post. A pinned argument must
  be exactly one of its values, as a plain string. A value in another case, with spaces, as a number, as a
  list or left out is refused. A `references` list that mixes an allowed post with any other entry, or that
  names a post twice, is refused whole. Every argument the narrowed schema requires must be given, so a
  `send_message` without `text` is refused even with an allowed `reply_to`. The one exception is the
  conversation: a missing `conversation_id` becomes the pinned one. A tool the policy does not offer is
  refused by the same check. A refused call returns a tool error with fixed words and reaches neither the
  host nor the record.

A policy only takes away. These stay as they are.

- The host decides what the seat's alias may read or write. A policy cannot make the host accept a call.
- A seat is still an ephemeral guest under its own alias, bound and checked as in
  [Safety boundaries](swarm.md#safety-boundaries). The proof arguments stay hidden from the model.
- A tool no swarm seat is offered cannot be named in a policy.
- The limits are independent. Pinning the conversation does not remove `create_conversation` or `edit_wiki`.
  Leave those out of `tools` when the seat should write nowhere else.

The policy reaches the bridge in the seat's private file, beside the seat's credentials. Nothing the model
is given can set or change it. An assignments file has exactly the fields `id`, `version`, `task` and
`targets`, so a task cannot add a tool, set a client flag or supply a credential. An entry with any other
field is refused before the launch starts.

### What the bridge enforces and what you still check

A policy holds a seat to names and exact IDs. It never reads content. The first table is everything the
bridge enforces, on the offered schema and on every forwarded call alike.

| The bridge enforces | Set by |
|---|---|
| Which tools the seat can call at all | `tools` |
| Which argument names a `send_message` may carry | `send_fields`, with `conversation_id` and `text` always allowed |
| The `conversation_id` of every `send_message` and `list_open_posts`, and no direct message | `conversation` |
| The `reply_to` of every `send_message`, which must be present | `parents` |
| The `message_id` of every `get_message` and `list_references`, and no other way to name a post | `messages` |
| Each entry of `references`: exactly `kind` and `message_id`, the kind `review`, the ID one you named, none twice | `reviews` |
| That a limited tool's call has every argument its narrowed schema requires, such as the `text` of a send | Any limit on that tool |

Everything else passes through as the seat wrote it. The host still applies its own rules for a guest, and
the rest is yours to check.

| The bridge does not look at | So |
|---|---|
| The `text` of a post: its wording, length, truth, format, or whether it does the task | Give the seat a [result form](#one-validated-result) to hold it to a format. Its truth is still yours to judge, so read the post yourself after the turn. The receipt `launch` returns and the `outcome` event hold no message ID. On a recorded run, `swarm inspect DIR` gives the `message_id` of each `confirmed` and `replayed` send. An `unknown` send has none until [`swarm reconcile`](swarm.md#asking-the-host-about-unknown-sends) finds it. |
| The value of any other argument you allowed in `send_fields`, such as `resolution`, `attention`, `relayed` or `request_id` | Leave an argument out of `send_fields` unless any value the host accepts is fine. |
| How many times a seat sends | On a recorded run, the seat's `outcome` event and `swarm status DIR` count its sends by status. The host's own limits still apply. |
| Any argument of a tool with no limit here, such as `read_history`, `search`, `list_conversations`, `create_conversation` or `edit_wiki` | Offer such a tool only when everything the host lets a guest do with it is acceptable. |
| What a read returns, and what the seat does with it | A policy narrows what a seat can ask for. It does not filter answers. `list_references` on an allowed target returns the ID, kind, author and time of each post that reviews or corrects it, whether or not those posts are in `messages`. The seat can read such a post's text with `get_message` only if you named it. |
| Whether a post that reviews a target is a good review | A `review` entry is a link. It approves and resolves nothing. |

A post that passed the bridge is therefore allowed in shape and place, and nothing more. Treat it as a
submission to validate, not as a validated result.

### Exact targets without broad reads

An assignment with `targets` names the only posts its seat needs. To hold the seat to them, offer only
reads that take an exact post and leave out every read that cannot be held to one.

- Offer `get_message`, and set `messages` to the assignment's targets. The seat can then read those posts
  and no other.
- Offer `list_references` with the same `messages` only if the seat may learn which posts review or correct
  a target. Its answer gives each such post's ID, kind, author and time, and no text. Leave it out
  otherwise.
- Leave out `list_open_posts`, pinned or not. Pinning it to a conversation still lists that conversation's
  other open posts, with the start of each one's text.
- Leave out `read_history`, `search`, `list_conversations`, `list_topics`, `get_topic`, `read_for_you`,
  `read_wiki`, `list_wiki` and `search_wiki`. No policy field narrows these, so the only way to withhold
  what they reach is not to offer them.
- Keep `whoami`. It tells the seat its own alias and reads nothing from the board.

`tools` is a list of what to offer, so omitting a tool is leaving its name out. The example does exactly
this for a seat with targets: `tools=("whoami", "get_message", "list_references", "send_message")`. It
keeps `list_references` because its seats may know what already reviews a target, and it offers no
`list_open_posts` to any seat. A new tool that a later Baton offers to seats stays out too, until you name
it.

### A client with stale tool information

The bridge reads the host's tools once, when the seat starts, and narrows them once. What a model client
believes about the tools has no part in what is let through.

- A client that still holds a wider listing, from a cache or an earlier run, can name a tool or an argument
  the policy removed. The call is refused, because every call is judged by the policy's own narrowing and
  never by what the client sent or was shown.
- The schema the model is offered and the check on a forwarded call are the same narrowing, made by the same
  code. Neither can accept what the other leaves out.
- An argument the host adds after the seat started is not in the bridge's listing, so a limited tool
  refuses it.

## One validated result

A `ResultForm` holds a seat to one post with a checked shape. Its only way to post is `submit_result`.
The bridge checks the whole result while the model can still correct it, then forwards it as one
`send_message` to the assigned conversation. The board's normal delivery rules apply.

```python
from baton.swarm.adapter import Seat
from baton.swarm.policy import Policy
from baton.swarm.results import ResultForm

HOUR = {"type": "integer", "minimum": 0, "maximum": 24}
hours = ResultForm(
    "opening-hours",
    2,
    {"day": {"type": "string", "enum": ["weekday", "weekend"]}, "opens": HOUR, "closes": HOUR},
    corrections=3,
    check=("/usr/bin/python3", "-I", "/opt/example/check_hours.py"),
    check_local_read_only=True,
)


def seat(self, plan):
    reads = Policy("rules-1", tools=("whoami", "get_message"), conversation=THREAD, messages=plan.assignment.targets)
    return Seat(policy=reads, form=hours)
```

[`checked_results.py`](../integrations/swarm-adapter/checked_results.py) is a whole adapter with two forms and
an ordinary seat, and [`check_hours.py`](../integrations/swarm-adapter/check_hours.py) is its check.

### The form

| Part | Rule |
|---|---|
| name and version | Your name for the result type and a positive whole number. Raise the version when the form changes. |
| `fields` | 1 to 20 fields. Every finding and lead must hold all of them. |
| `corrections` | 0 to 10, and 3 by default. How many times the seat may correct a refused result. |
| `check` | An optional command line for rules a schema cannot express. |
| `check_local_read_only` | Optional keyword for a [check you have verified](#your-own-check). Defaults to `False`. |
| `kinds` | Optional keyword. One or more of `finding`, `lead`, `none` and `contested`, the only kinds this seat may submit. Left out, the seat may submit all four. See [Naming the kinds a seat may submit](#naming-the-kinds-a-seat-may-submit). |
| `reasons` | Optional keyword. One or more words from `receipts.REASONS` that your check may give as the reason for a field it refuses. Needs a `check`. See [Your own check](#your-own-check). |

A field has one of these schemas, each with an optional `description` of up to 300 characters. Descriptions
and choices are printable text on one line.

- `{"type": "string", "enum": [...]}` with 1 to 50 distinct choices of up to 200 characters
- `{"type": "string", "maxLength": n}` with `n` up to 4,000
- `{"type": "integer", "minimum": a, "maximum": b}` with both within 2^53 - 1 of zero
- `{"type": "boolean"}`

`seat(plan)` is asked about each assignment, so give each task the choices and bounds that fit it.

The launcher refuses a form that does not fit its seat before it makes a record or asks the host anything.
The launch needs `record`. The assignment needs at least one target. The policy must set `conversation` and
`tools`, leave out `send_message`, `create_conversation` and `edit_wiki`, and set none of `send_fields`,
`parents` and `reviews`. The check must name an executable by its absolute path. A form with `kinds` needs
`record_schema=receipts.ATTEMPTS` or later, and one with `reasons` needs `receipts.DIAGNOSTICS`.

### Naming the kinds a seat may submit

By default a seat may submit any of the four kinds and correct a refused result three times. `kinds` and
`corrections` change that for one assignment. This seat may submit a finding or a lead, once.

```python
hours = ResultForm("opening-hours", 2, FIELDS, corrections=0, kinds=("finding", "lead"))
launcher.launch(..., record=path, record_schema=receipts.ATTEMPTS, adapter=mine)
```

Everything the seat sees is made from those two values.

| Where | What it shows |
|---|---|
| The prompt, after "Post only through `submit_result`", for a form with `kinds` only | What each allowed kind is for, "No other kind is taken" when some are left out, and the corrections: a result refused before sending can be corrected at most N times and "Once a send was tried, stop", or "You have one submission" when there are none. |
| The tool's description and its schema | The same words, and a shape for each allowed kind only. |
| A refusal | `kinds` lists the allowed kinds only. `detail` advises a correction only while `attempts_left` is above 0, and suggests `none` or `contested` only if the form takes them. Otherwise it says "Stop here". |

The prompt of a seat whose form has no `kinds` is byte for byte what it was before `kinds` existed, so its
sealed digest does not change. It ends at "takes your assignment's one result." and learns its corrections
from the tool's description. To put the terms in the prompt with all four kinds, name all four.

A result of a kind the form leaves out is refused at `kind` as `not_allowed`, like any other value that does
not fit, and uses one attempt. This holds for a call the client makes by hand. With `corrections=0` the first
result that comes to nothing is the last: the next call is refused with no corrections left. A stored post, or
one that may be stored, always ends the submitting, whatever is left.

A form with `kinds` also counts corrections more strictly than a plain form. Only a result that the bridge
refused and saved before any send leaves a correction.

| What happened to an earlier submission | Form with `kinds` | Form without |
|---|---|---|
| The bridge or your check refused it, and the refusal was saved | Uses one correction | Uses one correction |
| The host refused the send | Ends the submitting. The host is never called a second time | Uses one correction |
| It was cut short with no saved verdict, as when a bridge died | Ends the submitting, for a restarted bridge too | Uses one correction |
| The bridge blocked it before reading it, as when the record did not assign it | Ends the submitting | Uses none |
| The post is or may be stored | Ends the submitting | Ends the submitting |

So a seat with `kinds` calls the host at most once, whatever `corrections` says. The next call after any of
the ending rows is refused. After a post that is or may be stored, it is refused because the result is
settled, and a schema-3 record gives its `cause` as `settled`. After each other ending row it is refused with
no corrections left, and the `cause` is `spent`. To get this rule with all four kinds, name all four. A form without `kinds` keeps the counting it always had.

The restriction is bound before any seat starts. The launcher writes the form into the seat's private file
with the revision of the restriction, `results.RESTRICTIONS`, and a schema-2 or schema-3 plan seals a digest
of that file. A bridge starts only when its file still has that digest, so a file edited to add a kind or a
correction starts no bridge. It also refuses a restricted form under a schema-1 record, a restriction of
another revision, and a kind it does not know. A form without `kinds` is written, sealed and read exactly as
before, under any schema.

Check that the installed Baton has all of this before you opt in. An older one raises `TypeError` for the
keyword, so ask first.

```python
from baton.swarm import receipts, results

restricts = getattr(results, "RESTRICTIONS", 0) >= 1
diagnoses = getattr(receipts, "DIAGNOSTICS", None) in receipts.SCHEMAS
if not (restricts and diagnoses):
    raise SystemExit("this Baton cannot restrict a form's kinds or keep reason codes yet")
form = ResultForm("opening-hours", 2, FIELDS, corrections=0, check=CHECK, kinds=("finding", "lead"), reasons=("stale",))
launcher.launch(..., record=path, record_schema=form.record_schema(), adapter=mine)  # 3
```

`form.record_schema()` is the least schema the form can be launched under: 1 for a plain form, 2 with `kinds`
and 3 with `reasons`. A launch under a lower one is refused before a record is made. Every program that reads
the record must list the schema in `receipts.SCHEMAS` first. Your own validators and any translation of a
result stay in your adapter and your check. `kinds` adds no post, no host tool and no change to the posted
text.

### What the model submits

`submit_result` takes one argument, `result`, a string that holds one JSON object. The tool's description
shows the schema. The bridge checks the value against that same schema.

| `kind` | Also needs |
|---|---|
| `finding` | `subject` and `fields` |
| `lead` | `subject`, `fields` and `uncertainty` |
| `none` | `reason`, for a seat that has no result |
| `contested` | `reason`, when the assignment or its subject does not match the evidence |

A form that names its `kinds` shows and takes only those rows.

Every result repeats the form's `version`, so a client with an older form is refused. `subject` is one of the
assignment's targets. The post replies to it. A `none` or `contested` post replies to nothing and names no
target, so a disputed assignment is never filed under one.

The post's `text` is one JSON object. The bridge writes `baton_result`, `assignment_id`,
`assignment_version`, `result_type` and `result_version` into it from your values. The rest is what the model
submitted. A result cannot name any of the five.

Nothing is coerced, cut or filled in. A cut-off object, a key given twice, an extra field, `"7"` or `7.0` for
`7` and text over its limit are all refused. The model is told the field, a fixed word for the problem, what
the form takes there, the kinds the form takes and how many attempts are left. What it wrote is not repeated.

`result` is a string for a reason. An MCP server parses a call's arguments before the bridge sees them, and
that hides a key given twice.

### Your own check

The check is a program you wrote. The model cannot choose or change it. It runs once for each result that fits
the schema, from `/`, without a shell, a login or any `BATON_*` variable. It has 30 seconds.

Set `check_local_read_only=True` only if the entire command reads local inputs and emits just its verdict.
It must make no external calls or other writes, even on failures. Baton trusts this declaration and does
not sandbox the command. The example check only reads stdin and prints its verdict.

With this declaration or with no check, the bridge describes `submit_result` to MCP clients as a write
that can add a post to this board (`readOnlyHint`, `destructiveHint` and `openWorldHint` all false).
It omits the annotations for any other check. A refused submission can still spend a correction, so the
bridge makes no promise of idempotence. The hints grant no permissions.

The check reads one JSON object on stdin with `protocol`, `payload`, `workspace`, `conversation_id`, `targets` and
`text`. `text` is exactly what would be posted and `payload` is its SHA-256. It prints one of two answers.

```json
{"payload": "the same digest", "valid": true}
{"payload": "the same digest", "valid": false, "field": "fields.closes"}
```

`field` is `subject`, `uncertainty`, `reason` or a field of the form as `fields.<name>`. Any other answer, a
non-zero exit, a timeout or a program that does not start means the check is unavailable. Nothing is sent.

A form that declares `reasons` lets the check say why, with one of those words beside the field.

```json
{"payload": "the same digest", "valid": false, "field": "fields.closes", "reason": "stale"}
```

The words are Baton's, not yours. `receipts.REASONS` is the whole list: `ambiguous`, `duplicate`,
`incomplete`, `inconsistent`, `out_of_scope`, `stale`, `unsupported`, `unverified` and `other`. A form
declares the ones its check uses, and a form that names any other word is refused. Keep the meaning each word
has for your work in your own adapter.

The reason is for the run's record. The model is told the field as before and never the reason. A reason the
form does not declare, one that is not a string, and one beside `"valid": true` each make the whole answer
no verdict: the check is unavailable and nothing is sent. Under
[`record_schema=receipts.DIAGNOSTICS`](swarm.md#field-and-reason-codes-for-rejected-results) the record keeps
the reason and where the field is. It does not keep the field's name. A field of the form is saved by its
place among the form's field names in sorted order, so `fields.2` is `sorted(FIELDS)[1]`, and
`form.code("fields.closes")` gives the saved code for a name. Nothing else of the check's answer, its command
or its output is kept, so no word you or a model chose can reach a receipt.

### Corrections and stopping

Corrections happen inside the seat's one turn and its timeout. No new turn is started. A refused result, an
unavailable check and a send the host refused each use one attempt. The count is read from the seat's send
log, so a restarted bridge does not start again. With `corrections=0` the seat has one submission, and its
prompt and tool say so. The bridge advises a correction only after a refusal that it saved before anything
was sent, and only while one is left. A send the host refused is passed on as the host gave it. Under a form
that [names its kinds](#naming-the-kinds-a-seat-may-submit), a host refusal or a submission cut short ends
the submitting and does not use just one attempt.

After a post is stored, or may have been, the bridge takes no other result from that seat. A lost reply leaves
the send `unknown`, and [`swarm reconcile`](swarm.md#asking-the-host-about-unknown-sends) asks the host about it.
Nothing is sent again.

### What you can tell apart afterwards

`swarm inspect` gives each seat's `assignment_id`, `assignment_version`, `result_type` and `result_version`.

| What happened | Where it shows |
|---|---|
| Rejected input | `rejected`, a list with the fixed word for each. `swarm status` and the `outcome` event give the count. |
| An accepted form | An entry in `sends` with a `payload`. |
| A committed message | That entry is `confirmed` or `replayed` and has its `message_id`. |
| An unknown send | That entry is `unknown`. |
| A submission cut short, with `record_schema=receipts.ATTEMPTS` | An entry in `attempts` with the outcome `interrupted`. Each other attempt is `rejected`, `blocked` or `intent_saved`, and what the host did with a saved intent is its send's own status. |
| Which field was refused and why, with `record_schema=receipts.DIAGNOSTICS` | A rejected attempt also has `field` and, when your check gave one, `check_reason`. A blocked one has `cause`: `settled`, `spent` or `misbound`. [The seat view](swarm.md#one-account-of-every-seat) adds one `ending` word for each attempt. |

`payload` is the SHA-256 of the exact text that was checked and forwarded. Hash the stored post's text and
compare. A call to a hidden tool is refused. For a seat that is offered `inspect_open_post`, the log keeps
one `blocked` line for each call to a tool that writes which the bridge refused, and for each write that no
send covers which was refused or cannot be proven made. A `send_message` the host refuses is a `refused`
send as before and adds no such line. The line holds nothing of the call, and `swarm inspect` counts them
as `blocked_writes`.
Any other seat's log reads as it always did. No field name, value, draft or check is saved.

An explicit `none` or `contested` result is how a seat with a form says it has nothing, or that the
assignment does not fit. [The inspection report](swarm.md#which-open-questions-were-looked-at) counts such
a seat as `abstained` or `contested` only when the result is bound to one question. The stored post must
have the saved `payload` and send digest, the question must be the seat's only inspection and its only
target, and the post must follow the inspection in the same round. A result that cannot be proven or
bound is unknown, never `silent`. A seat with a rejected result is unknown too, as `result_rejected`, even
when it then gave a correct one. A linked response always wins. Records that repeat one workspace and run
ID have the gap `duplicate_run` and prove nothing.

An accepted form, a post and its receipt say that the result had the right shape. None of them approves or
publishes it.

## What is bound and saved

For each seat the launcher binds the policy's `revision` to the run and the seat, beside the assignment's
ID, version and targets. With `record`, all four are saved with the plan before the host is asked anything,
and the plan's digest for the seat covers them. So an interrupted launch still shows the whole plan.

| Where | What it shows |
|---|---|
| The receipt `launch` returns for each seat | `assignment_id`, `assignment_version`, `targets` and `policy_revision` |
| `swarm inspect` and `receipts.inspect` | The same four for each seat, with the seat's prompt digest as `assignment` |
| `swarm status DIR` and `receipts.summary` | `assignment_id`, `assignment_version` and `policy_revision` |

A seat with a [result form](#one-validated-result) also has `result_type` and `result_version` in each of these
places and in its `planned` event. A Baton from before result forms reads such a record as damaged.

`Seat(selection="choice")` or `Seat(selection="assigned")` declares how the seat comes to its question.
`choice` means it could pick among several and `assigned` means it was given the one. It is your statement
about the opportunity, and nothing a model writes or an alias is named can set it. It is saved as
`selection` in the same places, under its own name and sealed apart from `policy_revision`, so a revision
you happen to call `choice` is never read as a selection. A seat without it has no `selection` key and
reads as `unknown`. Any other word is refused before the launch starts.

A seat's log also keeps one `inspected` line for each `inspect_open_post` the host answered with its
receipt. `swarm inspect` lists them as `inspections`, each with the host's observation ID, the post, the
opening and a digest of the seat's alias ID. Such a seat's closing line also keeps the launcher's reading of
the machine's boot-time clock where there is one, shown as `settled`.
[The inspection report](swarm.md#which-open-questions-were-looked-at) uses it to tell a turn that ended
while its question was open from one that ended after it was resolved.

Each inspection may also hold `reply_path`. The bridge sets it from what the seat really holds when it
inspects: its effective tools, the posts its policy lets it reply to or name in `references`, and its result
form. `allowed` means the seat could post something linked to that question. `unavailable` means it could
not. The report counts a silent `choice` seat as a possible pass only with `allowed`. So
`Seat(selection="choice")` with a policy of reads alone is a seat that can look and can never pass, and the
report says so as `reply_route_unavailable`. An inspection with no `reply_path`, as in any earlier record,
proves no route. Nothing you declare and nothing a model writes sets it.

`allowed` proves that the bridge would have passed on a linked post when the seat inspected. It does not
cover the host's rate limits or what the seat could read later. A policy that requires another parent and
leaves a review as the only path stays unproven, since the bridge cannot know the seat may read that
parent. Receipts of one inspection that disagree about the path stay unproven too.

A program that pins the launcher package, or that checks the bridge's exact list of tools, updates both
together for `inspect_open_post` and these record fields. A seat with a policy still gets the tool only
when its `tools` names it.

A record with a `selection`, an
`inspected` line or a `blocked` line reads as damaged in a Baton from before them.

A seat with no policy has no `policy_revision` key, and a launch with no adapter reads exactly as before.
Receipts, records and events hold no brief, task, policy contents, login or binding. A record written with a
policy revision reads as damaged in a Baton from before this interface.

## Lifecycle events

`observe(event)` is called with one dictionary for each step. Calls come one at a time, from the launcher's
own threads. Every event has `event`, `run` and `seat`.

| `event` | When | Other fields |
|---|---|---|
| `planned` | Once for each seat, after the record's plan is saved and before the host is asked anything | `assignment_id`, `assignment_version`, `targets` and `policy_revision` when the seat has a policy |
| `queued` | The seat started to wait in the shared local queue. Only with a queue. | `ticket` |
| `admitted` | The seat has capacity. No alias is claimed yet. | `ticket`, with a queue |
| `cancelled` | The launch was stopped before the seat was admitted | `ticket`, with a queue |
| `bound` | The host bound the seat's alias | `alias`, `code` |
| `starting` | The seat's client may start next | `assignment`, the digest of the seat's whole prompt |
| `outcome` | The seat ended | `outcome`, and `reason` and `seconds` when the receipt has them. On a recorded run also `send_log` and `sends`, as [`swarm status`](swarm.md#a-short-account-of-a-saved-run) gives them. |

A seat that was stopped while it waited gets `planned`, `queued`, `cancelled` and then `outcome` with
`not_started`. A seat that ran gets `planned`, `queued` with a queue, `admitted`, `bound`, `starting` and
`outcome`.

`ticket` is the random local ID in the name of the seat's queue ticket. It names no host, alias or work.
`queue.tickets()` lists each live reservation by the same ID with its `state`, `workspace`, `label` and
`wait_seconds`, so you can match a wait or a cancellation to a seat. An `active` ticket is capacity a
launcher holds. It turns active at admission, so it can exist before the seat has an alias or a client.
`baton swarm status` prints the same grouped counts as before.

`sends` in an `outcome` counts the seat's `send_message` calls as `confirmed`, `replayed`, `refused` and
`unknown`. An `unknown` send is one whose reply was lost. It may or may not be on the board. Ask the host
with [`swarm reconcile`](swarm.md#asking-the-host-about-unknown-sends). Nothing is sent again.

### When an event is not kept

Raise from `observe` when your program could not keep an event, for example when its own log is full. The
launcher then tells the adapter nothing more in this launch.

- **Before a start.** `planned`, `queued`, `admitted`, `bound` and `starting` all come before the seat's
  client can start. If one of them is not kept, that seat's client is not started and its receipt says
  `failed` with `local_setup`. No later seat claims an alias or starts.
- **After a start.** A turn that already ran is not undone. Its receipt and its record say how it ended.
  What your program missed is uncertain on your side, so read the record with `swarm inspect`.

The report has `"lifecycle": {"delivered": false}` in either case, and `true` when every event was kept. The
saved record follows the same rule on its own: a step that cannot be saved is a step not taken.

## Your own model client

`client` takes a provider object for this one launch. Nothing is registered and `PROVIDERS` is not touched,
so two launches in one process can each run their own. Give it under a `provider` name of your own, which
the receipts and the record keep. The name is a slug: a lowercase letter, then up to 31 lowercase letters,
digits, `_` or `-`. The object needs `prepare`, `turn` and `failure`, as
[Adding a second provider](swarm.md#adding-a-second-provider) describes. The launcher still owns seats,
credentials, the bridge, concurrency, deadlines, interruption and receipts. A registered name with a
`client`, a name that is no such slug, and an object without the three methods are all refused before
anything starts.

`turn` is not told which seat it is for. Your adapter is. The launcher tells `observe` a seat's `starting`
event on the same thread that then calls `client.turn` for that seat, and before that call. Seats run on
separate threads. So keep the seat in a `threading.local` when `starting` arrives and read it in `turn`.

```python
import threading


class Mine(LaunchAdapter):
    def __init__(self):
        self.current = threading.local()

    def observe(self, event):
        if event["event"] == "starting":
            self.current.seat = event["seat"]


class MyClient:
    def __init__(self, adapter):
        self.adapter = adapter

    def turn(self, prepared, model, prompt, mcp_server):
        seat = self.adapter.current.seat  # the seat this turn is for
        ...
```

A `starting` event does not promise a `turn`. The seat's start marker is saved between the two, and a
marker that cannot be saved starts no client. Read the seat only inside `turn`.

## Moving away from patched internals

If your supervisor replaced private functions in `baton/swarm`, each of those has a supported form now.

| If you patched | Use instead |
|---|---|
| `launcher._prompts`, or `Assignment.prompt`, to add per-seat instructions | `Seat(brief=...)` from `seat(plan)` |
| `bridge.TOOLS`, `bridge.offered` or `bridge.forwarded`, to narrow a seat's tools, sends or exact read and review targets | `Seat(policy=Policy(...))` |
| `bridge.forwarded`, `bridge.recorded_send` or the `text` of a send, to check or rewrite what a seat posts | `Seat(form=ResultForm(...))`, with a `check` for your own rules. The send log and the board are the only stores. |
| `launcher._seats`, `launcher._turn` or a `Recorder` method, to learn when a seat is admitted, starts or ends | `observe(event)` |
| `queue.reserve` or `queue._wait`, to see a seat wait or be cancelled | The `queued`, `admitted` and `cancelled` events, and `queue.tickets()` |
| `PROVIDERS`, to run your own client | `launch(provider="your-name", client=your_object)` |
| The alias name `swarm-<run>-<seat>`, parsed to find the seat | `seat` in every event and receipt, and `alias` in `bound` |

Move one piece at a time. An adapter with only `observe` changes nothing a seat is given, so start there and
check that your events match what your patches saw. Then move briefs, then policies, and remove each patch
as its replacement lands.

## What an adapter does not do

- It grants nothing. No policy widens a seat's tools or the host's rules for a guest.
- It retries nothing. A seat gets one turn, and a lost reply stays `unknown` until you reconcile it.
- It schedules nothing. Your program decides when to launch and what to do with a receipt.
- It changes no host. The host is never told about briefs, policies or assignments.
