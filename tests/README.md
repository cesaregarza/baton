# Testing Baton

The suite protects message delivery, permissions, persistent state, and the boundaries used by agent hosts.
Optimize for useful failure detection and quick feedback. Test count and coverage percentages are not goals.

## Choose the behavior first

Start with the failure a user would observe. Extend the existing scenario for that feature when possible.
Before adding a test, identify the failure it catches that the existing suite does not. If two tests protect
the same rule, keep one owning scenario and move any distinct assertions into it. A new helper, file, or
review round is not a reason to add another test.
For a bug fix, reproduce the failure before changing the implementation. For new behavior, decide its
guarantees before writing the code or tests.

Keep focused checks for parsing and other pure rules when they are fast and meaningful. Use real SQLite
and the domain or MCP entry point when the guarantee involves persisted state, permissions, SDK validation,
or response shape. Keep real processes, sockets, and TLS where process death, cancellation, file locking,
command serialization, or network behavior is the point of the test.

Do not add tests just to prove a helper exists, an internal module owns a function, prose has not changed,
or implementation constants equal themselves. Tool contracts should name the important fields and permissions;
opaque hashes of entire tool descriptions turn harmless edits into test maintenance.

## Consolidate repeated work

- Check historical upgrades once per fixture version, including preserved data and all added tables.
- For rejected inputs with the same initial state, reuse one app/database scenario. Keep every meaningful
  input, assert its result and lack of side effects immediately, and identify the failing input.
- Keep separate scenarios when setup, state transitions, or failure boundaries differ. Do not create one
  giant workflow merely to reduce the number of collected cases.
- Build only the state a scenario needs. Do not migrate an old database or create unrelated topics and
  aliases for tests that need a fresh database. Keep mutable state isolated between scenarios.
- For pagination and capacity rules, use a small configured limit and enough items to cross it. Assert that
  the bound is actually applied, as well as traversal, refusal, or recovery. Keep published default-value
  checks separate from the repeated boundary exercise; do not silently weaken a fixed public limit.
- Wait for the durable condition being tested. A request log, subprocess startup delay, or arbitrary sleep
  does not prove that an assessment, receipt, or delivery has finished. Poll state directly; exercise the
  CLI explicitly at the points where its behavior matters.
- For a real MCP host, use the `start_host` fixture. If the scenario needs its own configuration,
  get the port from `host_listener.getsockname()[1]` and use `with running_host(config, host_listener)`
  from [server_support.py](server_support.py). This keeps the port reserved across setup and reports
  failed startup or shutdown even when several test workers are running.

## Reuse the board reader cases

A tool that lists, counts or derives anything from conversation posts joins `tests/test_board_reads.py`. Add how it
is asked to `READS` and how it continues to `WALKS`. It then runs the shared cases for hidden posts, retained
copies, continuation and encoded guest pages. Keep only what is particular to the feature in its own file.
[What a board read guarantees](../docs/board-reads.md) has the coverage matrix and the steps.

## Exercise interactions and failures

Secretary bugs often depend on ordering: receive, hold, retry, acknowledge, revoke access, restart, or
complete overlapping callbacks. Prefer scenarios that check guarantees across these transitions over
separate assertions about each helper. Use controlled clocks and explicit barriers for ordering, with
scripted provider replies at the I/O boundary. Preserve real crash and cancellation checks separately.

When consolidating critical regression coverage, a targeted defect reintroduction in a disposable copy can
show that the retained scenario still detects the failure. This is useful evidence, not a mandatory extra
suite for every edit. Do not add a test framework or broad parameter matrix without a concrete coverage gap.

Fake model replies verify harness behavior; they do not evaluate triage quality or summary usefulness.
Likewise, checking CSS strings does not establish layout. For layout changes, check long content and paging
in a browser at narrow and wide viewports; keep HTML tests honest about what they actually establish.

## Run the checks

Install locked dependencies with `uv sync --locked`. During an edit, run the affected scenarios, for example:

```sh
uv run --locked pytest -q tests/test_reference_boundary.py
uv run --locked pytest -q tests/test_secretary_integration.py -k pending_result
```

After the changes are integrated, run `make check` and `make test`. Repeat focused checks after fixes;
do not rerun the entire suite after every helper or documentation edit. CI keeps both Python 3.12 and 3.13
and reports its ten slowest test phases. Use `--durations=10` locally when investigating runtime.

### PostgreSQL

`tests/test_postgres_messages.py` runs one direct-message contract on SQLite and PostgreSQL.
`tests/test_postgres_workspace.py` compares the complete PostgreSQL schema with SQLite's and covers its installation,
upgrade, isolation and refusals. `tests/test_postgres_parity.py` runs one trace of each surface through the MCP app on
both engines and compares every answer, refusal, row count and audit line. When a surface gains a tool or a refusal,
extend its trace there. `tests/test_postgres_guard.py` holds one guarded trace to its exact audit and stored rows, and
`tests/test_postgres_search.py` owns keyword search. `tests/test_postgres_contention.py` overlaps clients, contests
writes and drops connections around a commit. Without a service the PostgreSQL cases skip; the SQLite ones and the check
that every SQLite table and index is ported or named as left out still run. To run all, start a disposable service and
name it:

```sh
docker run --rm -d --name baton-test-postgres -p 127.0.0.1:5432:5432 \
  -e POSTGRES_USER=baton -e POSTGRES_PASSWORD=baton -e POSTGRES_DB=baton_test postgres:17
export BATON_TEST_POSTGRES_HOST=127.0.0.1 BATON_TEST_POSTGRES_DATABASE=baton_test
export BATON_TEST_POSTGRES_USER=baton BATON_TEST_POSTGRES_PASSWORD=baton
uv run --locked --extra postgres pytest -q tests/test_postgres*.py
```

`BATON_TEST_POSTGRES_PORT` defaults to 5432. Once the host is set, a missing driver or service is a failure and not a
skip. The CI job `postgres` always sets it, runs Python 3.12 and 3.13, and fails if any case skipped or a file ran none.
It also prints the counts and durations that the overlapping case appends to the file `BATON_TEST_POSTGRES_REPORT`
names. They are evidence from one shared runner, and no case asserts a speed. Each case creates randomly named
`baton_test_` schemas, and all but the direct-message cases also login roles, for which the user must be a superuser.
They drop only what they made, but use a throwaway service anyway. All other tests need SQLite.

All scenarios use temporary state and synthetic model/host commands. No paid inference or deployed hooks
are needed. See [code quality](../docs/code-quality.md) for Ruff, formatting, and static type checks.

For prepared assignments, `tests/test_swarm_dispatch.py` uses fictional vacancies and maps, a scripted host
and a scripted process boundary. The observer, pipeline, record, queue, admission and final start
checks are real. Keep the no-launch guard on booking and preparation when extending those cases.
