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
issuer_roles = ["planner"]
```

For a systemd installation, restart the host so MCP registration and token
verification use the new flag:

```sh
sudo systemctl restart baton.service
```

The rollback sequence is `enabled = false` plus that restart; re-enable with
`enabled = true` and the same restart. The database is intentionally retained
through all three states. Assignment tables are optional feature tables kept
outside schema version 25: an enabled startup or authorized provisioning
creates them, while a disabled host does not probe them. Future assignment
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
records, result review, or scheduling.
