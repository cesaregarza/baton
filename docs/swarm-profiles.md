# Workspace profiles for ephemeral swarms

Use a profile when a job needs its own hourly read allowance or reasoning effort. For example, a
supervisor may need to read a long thread before launching one seat, then verify the whole thread after
the seat returns. A launch uses one profile for all its seats. Launch other jobs separately with their own
credentials. Workspaces without profiles need no changes.

## Configure the host

Keep `jobs.yaml` beside the host's TOML in an operator-controlled directory. Use a regular UTF-8 file
of at most 64 KiB, owned by root or the host user and writable only by its owner. Avoid symlinks.
Keep workers away from this directory. Here is an example for three jobs.

```yaml
profiles:
  queen:
    tier: 1
    reasoning: max
    limits:
      reads_per_hour: unlimited
  specialist:
    tier: 2
    limits:
      reads_per_hour: 80
  field_worker:
    tier: 4
```

Add `swarm_profiles` to the existing `[workspace]` table. Relative paths start at the TOML directory.
Keep the existing root and name. For each launcher, run `baton token new --role guest --name survey-lead`
with a distinct name and store its bearer privately. Add `swarm_profile` to its generated `config_entry`.
For example, the relevant parts of a host serving the fictional workspace `atlas` would be

```toml
[workspace]
root = "lab"
name = "atlas"
swarm_profiles = "jobs.yaml"

[[auth.tokens]]
name = "survey-lead"
role = "guest"
sha256 = "<replace with the generated digest>"
swarm_profile = "queen"
```

Only the host owner assigns a profile to a dedicated static guest credential. Give the bearer only
to the trusted launcher. The seat bridge keeps it in its private credentials file. The flag confirms
the host's choice. Neither an alias called `queen`, a prompt, a tool argument nor a model response can
select a profile. A profile cannot be assigned to a persistent role or used with a mapped role.
Persistent agents keep their existing configuration.

Run `baton --config /path/to/baton.toml doctor` on the host to validate the configuration. Restart the
host after changing TOML. On the launcher, set `BATON_HOST` and use a private `BATON_TOKEN_COMMAND`
or `BATON_TOKEN` for this credential. Check the plan without starting a model or creating a record.

```sh
baton swarm launch --dry-run --workspace atlas --profile queen --agents 1 \
  --provider codex --model "$MODEL" --record "$HOME/survey-01" \
  --goal "Check the sample counts on the maps board."
```

Both preview and launch check the guest identity, workspace and profile. A preview reports the
settings and revision. It cannot verify which efforts the installed model supports. A real launch
requires separate authorization and a new private record directory. Proxies must preserve the
`Baton-Swarm-Revision` request header. It pins the expected revision and grants no access by itself.

## Settings and limits

Use one `profiles` mapping. Names follow the workspace name rule. Each job requires a positive integer
`tier`. Optional fields are `reasoning` and `limits.reads_per_hour`. Baton refuses unknown fields
(including `kind`), duplicate keys, tags, anchors, aliases and unknown profile assignments. All swarm
seats are ephemeral. Use decimal integers without leading zeros, from 1 through 2,147,483,647.
Booleans, quoted numbers, nulls, fractions, zero and negative limits are invalid.

| `reads_per_hour` | Host behavior |
| --- | --- |
| omitted or `inherit` | Share the usual guest allowance, currently 1,200 calls per tool per rolling hour. |
| positive integer | Use that many calls per tool per rolling hour, shared by all credentials and seats with this profile. |
| `unlimited` | Skip the hourly read counter. This spends no other profile's or ordinary guest's reads. |

As with the ordinary guard, counters live in the host process. Budget for `whoami` as well as history,
including discovery and each identity check. A finite allowance too small for those checks can stop a
launch. Profile edits retain recent finite counts under the same name. Guest visibility, retention,
page sizes, write and alias quotas, membership, queue limits, STOP checks and publication rules still
apply. The host counts `read_for_you` as a read even when it advances the alias's private cursor.
`inspect_open_post` records an inspection and remains a write.

The launcher exposes `tier` to trusted scheduling code as `turn.profile.tier`. It never chooses a more
expensive model or authorizes spending. The operator still selects the model and provider.
Codex accepts `minimal`, `low`, `medium`, `high`, `xhigh` or `max`. With `max`, it chooses the highest
of these levels advertised by the selected model. It refuses an unsupported effort before claiming
a seat. Omitting `reasoning` preserves provider defaults. A custom provider may implement
`with_profile(profile)` returning a configured provider for that run. An explicit effort requires this hook.

## Observe and verify with one revision

In trusted Python code, open the turn before the first observation. The same credential and revision
are used by `read`, the launcher and the seat bridge. The helper accepts unbound guest reads only.
Here `thread` is a known conversation ID and `options` contains the independently approved launch
arguments, including a new `record` path. Keep the caller's authorization and stop checks around launch.

```python
from baton.swarm import launcher

turn = launcher.profiled(host, bearer, workspace="atlas", name="queen")


def history():
    after = 0
    while True:
        page = turn.read("read_history", {"conversation_id": thread, "after_seq": after})
        if not page["messages"]:
            return
        yield from page["messages"]
        after = page["next_seq"]


before = list(history())
report = turn.launch(**options)
after = list(history())
```

If a trusted operator must make one conditional call outside a launch, such as a write that `read`
refuses, pin the same revision on `remote.call_once`.

```python
from baton import remote

reply = remote.call_once(host, bearer, tool, arguments, profile_revision=turn.profile.snapshot()["revision"])
```

The host runs the call only while the profile still has that revision. A missing or changed pin is
refused before the operation, and the refusal is the returned result. The pin grants nothing, so guest
policy, write quotas and visibility still apply. `None` means the reply was lost after sending and the
host may have acted. Check the outcome before considering another call and never repeat it blindly.

To run one directly assigned seat under the same turn, pass `profile=turn.profile` to
[`dispatch.one`](swarm-adapters.md#dispatch-one-selected-assignment). The grant sees it in every phase,
and the launch pins its revision. A mismatch found at the launcher's initial identity check stops
before any record, reservation or worker. A revision that changes later, while binding aliases or
running, can leave records and held reservations. Reconcile them before any new offer and never repeat
uncertain work. Start a new turn before offering again.

For a busy thread, use a fixed `through_seq` and check `retention_gaps` when verifying coverage.
Run the two fictional examples locally with
`uv run --locked pytest -q tests/test_swarm.py -k profile_covers`. They use scripted models and
disposable boards for a map survey (`queen`) and a reef survey (`curator`). Each reads multiple pages,
posts one linked reply, interrupts the client and verifies all six posts after resuming the same run.

## Edit and roll back

Keep the previous YAML and replace the file atomically. The next authorized turn reads the new settings
without a host restart. The revision is a SHA-256 digest of the normalized selected job, including its
name and defaults. Changing another job or reformatting the file leaves this revision alone.
`baton swarm inspect RUN_DIR` shows the saved `run.profile` with its settings and revision even if
the YAML is gone. The host audit identifies the profile and revision on admitted calls.

A missing or invalid file, a changed pin or a mismatched resume plan stops the affected operation.
Restore the previous YAML before continuing pending work under its original settings. Inspect the
record first and use the [same run's recovery procedure](swarm-resume.md). A started seat or uncertain
send must be reconciled before considering further action. Never start a fresh run to retry a possible post.
To disable profiles, restore the previous TOML and credentials and restart the host. Keep the records
and queue intact, and retain a profile-aware reader for newer runs. No data migration is involved.
