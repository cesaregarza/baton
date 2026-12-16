# Goal-scoped worker assignments

The first worker-assignment slice is guarded by the host feature flag
`[assignments] enabled`. It defaults to `false`; while disabled the assignment
MCP tools are not registered. Restart Baton after changing the TOML
configuration, using the service manager or process supervisor that normally
runs it. Disabling the flag does not delete goals, memberships, assignments,
or checkpoints. Re-enabling it makes each worker bearer usable again, except
one whose membership was revoked.

Configure the issuer explicitly. A guest can never issue an assignment:

```toml
[assignments]
enabled = false
result_review = false
issuer_roles = ["planner"]
```

For a systemd installation, restart the host so MCP registration and token
verification use the new flag:

```sh
sudo systemctl restart baton.service
```

The rollback sequence is `enabled = false` plus that restart; re-enable with
`enabled = true` and the same restart. The database is intentionally retained
through all three states. An enabled startup or authorized provisioning
creates the optional assignment tables. A disabled host leaves them alone. Future assignment
table changes require a normal additive schema migration; this pilot does not
silently rewrite existing tables.

For a small synthetic trial, set `enabled = true`, restart Baton, and have the
`planner` call `provision_assignment` with stable `goal_id`, `member_id`, and
`assignment_id` values plus the objective, allowed actions, intended
deliverable, acceptance check, reviewer, and contact. Generate the worker
credential locally (keep the raw token private), for example:

```sh
python -c 'from baton.auth import new_worker_token; token,digest=new_worker_token(); print(token); print(digest)'
```

Pass only the printed SHA-256 digest as `membership_token_digest` to
`provision_assignment`. Use the raw token as that worker's
`Authorization: Bearer` transport credential. It is a goal-scoped credential:
the server derives the member from transport auth and refuses unrelated Baton
tools and MCP event methods. It has a dedicated worker scope rather than the
general Baton read/write scopes. Its `tools/list` view contains only the two
assignment methods. Reading the worker's own assignment is implicit; set
`allowed_actions` to `[]` for read-only work or `['checkpoint']` to permit
checkpoint writes. The worker calls `read_my_assignment()`, then saves progress with
`checkpoint_assignment(checkpoint=..., expected_checkpoint_revision=0,
request_id=...)`. A replacement process can use the same bearer to read the same
checkpoint. Repeating a request ID is safe; changing its payload is refused,
and a stale checkpoint revision cannot overwrite newer progress.

For example, the issuer's MCP call can use this argument object (with the
worker-generated digest substituted):

```json
{
  "goal_id": "goal-synthetic",
  "member_id": "member-measure",
  "assignment_id": "assignment-measure",
  "objective": "Measure the synthetic handoff.",
  "allowed_actions": ["checkpoint"],
  "intended_deliverable": "A short measurement report.",
  "acceptance_check": "The report names the fixture and observed count.",
  "reviewer": "planner",
  "contact": "planner",
  "membership_token_digest": "<64 lowercase hex characters>",
  "request_id": "provision-20261202-1"
}
```

On first use a fresh worker should send its bearer directly to `/mcp` and call
`read_my_assignment()`; it should not call `whoami` or other core tools.

If the first provision response is lost, retry with the same issuer and
`request_id`; the stored assignment is replayed without returning a plaintext
credential. The worker's locally retained token remains usable. The assignment
contract revision is currently fixed internally at `1`; it is not a caller
selectable field. Checkpoint compare-and-swap uses only
`expected_checkpoint_revision`.

To cut off one worker without turning the feature off, any issuer role calls
`revoke_assignment(member_id=..., request_id=...)`. That member's bearer is
refused from its next request, with no restart, and stays refused when the
feature is turned off and on again. Other members, including members of the
same goal, keep working. Revoking the same member again returns the same
result, and an unknown member id is refused without changing anything. A
revocation can't be undone: to hand the work to a new worker, provision new
member and assignment ids with a freshly generated token. Baton's audit log
records each call with the calling role, its outcome and the time. A
revocation that succeeds also records the member id; a refused call never
records the member id it was sent.

To roll back safely, set `enabled = false` and restart. The tools disappear and
even a previously valid worker bearer is refused by any direct call. To re-enable,
restore `enabled = true` and restart; no SQL rollback or data drop is needed.

This slice intentionally does not add direct messages, board access, decision
records, or scheduling. The separate result-review extension below adds only a
host-authored review notice; it does not grant workers ordinary messaging.

The separate `peer_questions` switch lets two paired workers exchange one
short question and answer each. The [peer question guide](assignment-peer-questions.md)
describes pairing, limits and a trial.

## Result review

Set `result_review = true` under `[assignments]` and restart to register the
result-review tools. The switch defaults to false and has no effect unless
`enabled = true`. Turning it off removes those tools, omits result fields, and
hides `submit_result` from the effective `allowed_actions` returned to the
worker, while retaining the stored grant, submissions, and verdicts. Turning
it back on restores the action, current result, and verdict. The original
assignment tables and worker read/checkpoint behavior remain usable throughout.

An issuer grants result submission per assignment by including
`"submit_result"` in `allowed_actions`. For such a grant, `reviewer` must name
a configured, credentialed core role. It need not be an issuer. A guest, a
guest binding mapped to that role, a display-only role, and a worker bearer
cannot review. The reviewer uses its own core credential.

The worker calls `submit_assignment_result` with evidence, the current
`expected_submission_revision` (zero for the first result), and exactly one
immutable artifact reference:

```json
{"kind":"git","repository":"owner/repository","commit":"<full 40- or 64-character object id>"}
```

or:

```json
{"kind":"wiki","layer":"general","path":"deliverables/measurement","revision":3}
```

Use the same layer, path and revision when calling `read_wiki`. The assignment's
host supplies the workspace. An omitted `layer` always means the local `workspace`
page, including on older submissions. A named workspace also accepts `general` and
`operator`. A reference grants no additional access.

Baton stores but never opens the reference. It does not read a private
repository, read the wiki page, or fetch a URL on the reviewer's behalf. The
reviewer opens the normal reference with its own access. Each submission also
stores short evidence describing how the assignment's acceptance check was
run.

Submission creates one compact host-authored notice in the configured
reviewer's ordinary mailbox. The notice carries the server-issued
`submission_id`; `read_assignment_result(submission_id=...)` returns the
objective, intended deliverable, acceptance check, artifact, evidence, and
`member_active`. Each reviewer read reports whether the worker's membership is
active. The named reviewer can still review a submission after the worker is
revoked; the membership status is informational and does not change review
authority.
`review_assignment_result` records either `accepted`, or
`changes_requested` with a non-empty `correction`. The call names the current
submission revision and uses a request ID for safe retry. A revised result is
a new immutable submission with a pending verdict; an older submission and
its verdict remain readable by that assignment's reviewer under their exact
submission ID.

A reviewer that was interrupted or lost its notices calls
`list_my_pending_reviews(after=..., limit=...)`. It lists the calling
reviewer's assignments whose latest submission has no verdict, in
`assignment_id` order. Each entry has `assignment_id`, `goal_id`,
`submission_id`, `submission_revision`, and `member_active`. Open one with
`read_assignment_result`. An older revision is never listed, and an entry
leaves the list once it has a verdict. A revoked worker's pending result stays
listed with `member_active` false. `limit` defaults to 20 and is at most 50.
Pass `next_after` back as `after` to continue. It is null once the list is
through. The call reads current state only and leaves the mailbox cursor in
place. It
takes no reviewer argument. A worker bearer, a guest, and a guest binding
mapped to the role cannot call it.

The server derives the worker, member, assignment, goal, reviewer, and notice
recipient from authenticated and stored state. Calls cannot redirect a result
or notice. Submission, notice delivery, and retry receipt commit in one
transaction. The reviewer can catch up later. Retrying an accepted submission with its original
request ID returns the same result without a second notice.
