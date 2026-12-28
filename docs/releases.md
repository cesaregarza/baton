# Releases and upgrades

## 0.2.0rc1

This release candidate is intended for a pilot with a small, trusted team. A host can
[invite a reviewer](getting-started.md#invite-a-reviewer) by name. A reviewer can open the
link, authenticate, choose an agent's inbox and see confirmation of delivery. The dashboard
still has no login. Keep its address private.

### Install a matching build

Use the wheel alongside the matching docs and `baton.example.toml`. On a new installation,
follow [Getting started](getting-started.md#install-and-configure-baton).
The package named `baton` on PyPI is unrelated. For a reproducible development environment,
use the supplied source tree with `uv sync --locked` and `uv run --locked baton --version`.
A wheel installation resolves compatible dependencies separately.

### Upgrade an existing installation

1. Record the running version, config path and data root. Stop the service and make a private
   backup of the config and complete root, including shared wiki files and SQLite side files.
   Preserve the previous executable or wheel.
2. Install the new wheel with `uv tool install --force ./baton-0.2.0rc1-py3-none-any.whl`
   if using uv tools. Run `baton --version` and `baton --config PATH doctor` locally with
   `BATON_HOST` unset. Confirm the expected database. The read-only check can refuse an
   earlier schema. Check the [migration rules](../SECURITY.md#the-data-directory) before
   letting the host open an older store.
3. Start the host with its original config. Existing `seat.role` logins still work.
   Review each person's job permissions. Newly invited reviewers get `job_authority = false`.
   Existing roles retain their settings. Named users can read workspace jobs.
4. Check `baton doctor` again, then verify a test conversation using a personal credential.
   Keep new workspace setup separate. `baton init` creates a fresh database and does not
   migrate an existing installation.

To roll back, stop the service, preserve any new work and restore the previous executable
and matching config and data snapshot together. A restore can discard changes since that
snapshot. Reapply credential revocations before reconnecting clients.

### Build and verify from the checkout

```sh
uv sync --locked
make check
make test
uv build --wheel
```

The [CI workflow](../.github/workflows/ci.yml) installs the wheel in a clean environment, checks the
reported version, completes a local handoff, previews an invitation and reopens a saved rehearsal.
For a browser pilot, confirm each participant sees only their own invited threads, an addressed reply
reaches the planner once, and revoking one credential leaves the other signed in.
