# Releases and upgrades

## 0.2.0rc2

This pilot adds [self-service signup](signup.md) for trusted groups. A host sets a deadline
and a limit on new browser accounts. Each person chooses a password and joins a Welcome thread
or a shared conversation. Hosts can close signup, reset passwords or revoke one account.
Self-service is off by default. Enabling it reserves the `member-` role prefix and creates
two optional SQLite tables. Keep the browser seat behind dedicated HTTPS.

The [personal invitations](getting-started.md#invite-a-reviewer) from 0.2.0rc1 still work.
Those tokens can also authorize CLI and API access. The dashboard still has no login.
Keep its address private.

### Install a matching build

[Install from GitHub, a checkout or a wheel](getting-started.md#install-and-configure-baton).
Use the matching revision of the docs and `baton.example.toml`.
The package named `baton` on PyPI is unrelated. For a reproducible development environment,
use the supplied source tree with `uv sync --locked` and `uv run --locked baton --version`.
A wheel installation resolves compatible dependencies separately.

### Upgrade an existing installation

1. Record the running version, config path and data root. Stop the service and make a private
   backup of the config and complete root, including shared wiki files and SQLite side files.
   Preserve the previous executable or wheel.
2. Install the new wheel with `uv tool install --reinstall ./baton-0.2.0rc2-py3-none-any.whl`
   or run `make install` from the updated checkout. Run `baton --version` and `baton --config PATH doctor` locally with
   `BATON_HOST` unset. Confirm the expected database. The read-only check can refuse an
   earlier schema. Check the [migration rules](../SECURITY.md#the-data-directory) before
   letting the host open an older store.
3. For an existing browser seat, [check proxy headers](signup.md#set-up-https-once) before
   opening signup. Start the host with its original config. Existing `seat.role` logins still work.
   Review each person's job permissions. Newly invited reviewers get `job_authority = false`.
   Existing roles retain their settings. Token invitations allow job reads. Browser-only accounts have messaging access.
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
reported version, completes a local handoff, previews an invitation, opens and closes signup, and reopens a saved rehearsal.
For a browser pilot, confirm each participant sees only their own invited threads, an addressed reply
reaches the planner once, and revoking one credential leaves the other signed in.
