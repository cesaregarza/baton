# Optimization audit benchmarks (historical, baseline 5300ff5)

The JSON files record synthetic experiments run at Baton commit `5300ff53791f19d66b47130c2035be7a35a26c37`.

| File | Contents |
| --- | --- |
| `baseline_runner_5300ff5.py.txt` | The audit's experiments, unchanged |
| `benchmark.py` | Verifies that `--base` is a separate checkout at the archived commit and that the measured source and dependency files match it |
| `results.json` | Graph search, attention reads, fanout and idle counts, hourly rate window, idle wake query |
| `extended-results.json` | Search snippets, batch message revalidation, dispatcher and inbox statement counts (`--extended`) |
| `graph-load-results.json` | Rebuilding the graph index for each post, sharing it in autocommit, and sharing it in one transaction (`--graph-load`) |
| `storage-results.json` | SQLite page bytes for delivery copies and canonical posts with delivery references (`--storage`) |
| `job-receipts-results.json` | Stored `move_job` response bytes for full outcomes and a delta-only prototype (`--job-receipts`) |

The audit ran on aarch64 with Python 3.13.7, SQLite 3.50.4 and SQLAlchemy 2.1.8. Each timing is the median of
five runs after one warm-up.

## Historical medians (ms)

| Experiment | Source | Baseline | Candidate |
| --- | --- | --- | --- |
| Graph search, 2,000 standing entries, 20 posts | `results.json` | 8,873.186 | 499.752 (shared, autocommit) |
| Graph search, same fixture, separate run | `graph-load-results.json` | 8,037.177 | 560.663 (shared, autocommit) / 155.345 (shared, one transaction) |
| Hourly rate count, 12,000 posts × 4 copies, 12 recent | `results.json` | 175.88 | 0.219 |
| Pending-wake poll, 50,000 finished wakes | `results.json` | 24.77 | 0.196 |

## Integrated in this branch

- Graph search builds the entries index once per `prepare` and loads it in one transaction (`Context.searching`,
  `Entries.searching`), the `shared_single_transaction` variant.
- Partial index `messages_rate_window` for the hourly conversation rate count (schema 25).
- Partial index `pending_wake_deadline` for the dispatcher's pending-wake poll (schema 25).

The other experiments remain prototypes.

## Reproducing

Start in the worktree containing this README.

```sh
RUNNER="$PWD/benchmarks/optimization_audit/benchmark.py"
git worktree add --detach ../baton-5300ff5 5300ff53791f19d66b47130c2035be7a35a26c37
cd ../baton-5300ff5
uv sync --locked
uv run --locked python "$RUNNER" --base .
uv run --locked python "$RUNNER" --base . --extended  # likewise --graph-load, --storage, --job-receipts
```

The timed comparisons check their expected results before collecting samples. The experiments use in-memory
or temporary SQLite databases.
