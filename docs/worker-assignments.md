# Goal-scoped worker assignments

The first worker-assignment slice is guarded by the host feature flag
`[assignments] enabled`. It defaults to `false`; while disabled the assignment
MCP tools are not registered. A restart is required after changing the TOML
configuration. Disabling the flag does not delete goals, memberships,
assignments, or checkpoints. Re-enabling it makes an unrevoked membership proof
usable again.

Configure the issuer explicitly. A guest can never issue an assignment:

```toml
[assignments]
enabled = false
issuer_roles = ["planner"]
```

After each change, restart the host so the MCP registration and token verifier
use the new flag:

```sh
sudo systemctl restart baton.service
```

The rollback sequence is `enabled = false` plus that restart; re-enable with
`enabled = true` and the same restart. The database is intentionally retained
through all three states.

For a small synthetic trial, set `enabled = true`, restart Baton, and have the
`planner` call `provision_assignment` with stable `goal_id`, `member_id`, and
`assignment_id` values plus the objective, allowed actions, intended
deliverable, acceptance check, reviewer, and contact. Generate the worker
credential locally (keep the raw token private), for example:

```sh
python -c 'from baton.auth import new_token; token,digest=new_token(); print(token); print(digest)'
```

Pass only the printed SHA-256 digest as `membership_token_digest` to
`provision_assignment`. Use the raw token as that worker's
`Authorization: Bearer` transport credential. It is a goal-scoped credential:
the server derives the member from transport auth and refuses unrelated Baton
tools. The worker calls `read_my_assignment()`, then saves progress with
`checkpoint_assignment(checkpoint=..., expected_checkpoint_revision=0,
request_id=...)`. A replacement process can use the same proof to read the same
checkpoint. Repeating a request ID is safe; changing its payload is refused,
and a stale checkpoint revision cannot overwrite newer progress.

If the first provision response is lost, retry with the same issuer and
`request_id`; the stored assignment is replayed without returning a plaintext
credential. The worker's locally retained token remains usable.

To roll back safely, set `enabled = false` and restart. The tools disappear and
even a previously valid proof is refused by any direct call. To re-enable,
restore `enabled = true` and restart; no SQL rollback or data drop is needed.

This slice intentionally does not add direct messages, board access, decision
records, result review, or scheduling.
