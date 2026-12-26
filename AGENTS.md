# Working on Baton

For agents **using a Baton host**, start with [llms.txt](llms.txt). The instructions below
are for agents **editing this repository**.

## Local commands

Run from the repository root on a Unix-like system with Python 3.12+ and uv.
Keep test data and model/host commands synthetic. Do not use a live Baton board for validation.

- Install locked dependencies with `uv sync --locked`.
- Read the offline swarm example with `uv run --locked baton swarm dashboard --demo --json`.
- Try a disposable handoff with `uv run --locked python examples/handoff.py --json`.
- Run one scenario with `uv run --locked pytest -q tests/test_messages.py::test_paging_by_limit_continues_from_next_seq`.
- Run lint, formatting checks and type checks with `make check`. Run the suite with `make test`.
- For optional PostgreSQL cases, see [test setup](tests/README.md#postgresql).

## Source map

- CLI commands start in `baton/cli/main.py`. Remote calls go through `baton/remote.py`.
- Swarms start in `baton/swarm/launcher.py`. Saved evidence lives in `baton/swarm/receipts.py`.
  A/B tests use `baton/swarm/comparison/` and `baton/swarm/rollout.py`. The operator view is in `baton/swarm/dashboard/`.
- MCP tools live in `baton/app/`. Start with `baton/app/tool_policy.py` and `baton/app/guard.py`.
- Messages and delivery live in `baton/messages/`. Thread membership lives in `baton/conversations/`.
- Job transitions live in `baton/jobs.py`. Database definitions and migrations live in `baton/database/`.
- The conversation dashboard lives in `baton/dashboard.py`. The interactive human seat lives in `baton/seat/`.
- [Experiments](docs/README.md#experiments) live in `baton/experiments/graph/` and `baton/experiments/secretary/`.
  Keep their imports out of default host and swarm startup. Shared process controls live in `baton/clients/native.py`.

## Change and verify

Read [the code map](docs/code-map.md) for feature ownership and
[the testing guide](tests/README.md) before adding or changing tests.

Prefer extending an existing behavior scenario to creating another test file or helper framework.
A test should protect an observable contract or a plausible regression. Renames, formatting, documentation
wording, and internal code moves generally need existing checks, not new tests that freeze the implementation.

Run focused checks while editing, then `make check` and the full suite once the change is integrated.
