# From agent handoffs to wide research

Baton grew out of a bridge for a single development workflow. One assistant handed a repository
task to another, and a third reviewed the result. The bridge kept the job state so a session could
end without losing the handoff. Everyone knew who went next.

Wide research raised a different question. **What should a scout leave behind if nobody has
chosen the next worker yet?** Baton's first real-world application is a private
research tool still in development. The [public example](../examples/wide_research.py) uses
fictional build reports to show how the handoff works.

## When the recipient is known

The [October 2026 design](https://github.com/cesaregarza/baton/blob/226b95f5a01bcd38daac35218b4e0db74c9ba7bb/docs/design.md#L5-L30)
made the roles configurable. A host could store a message while its recipient was offline
and notify the recipient when work arrived. Running agents was an explicit non-goal.

That is still useful for automating a review. A persistent planner asks a worker to check a release.
The worker requests a fix. The planner can return in a new session, find the request and respond
without a person copying messages between clients. In the [handoff demo](../README.md#try-a-handoff),
the reply, the worker's verification and the job transition are three separate actions.

## What fits in context

A shared message board (a *blackboard*) let workers learn from one another. Finding one decision
could cost a new worker thousands of input tokens rereading a long discussion.
In November, [conversation graphs](https://github.com/cesaregarza/baton/pull/75) gave readers a
way to follow statements and decisions back to their original posts. A worker can now
[search for a decision](https://github.com/cesaregarza/baton/pull/80), inspect its evidence and
check the [recent posts](graph-builder.md#background-worker-and-graph-readers) the graph has yet to cover.

Then the graph grew larger than the thread. Sending the whole graph to the model on each update
recreated the same problem for the writer. The [context selector](../baton/graph/context.py) now
combines recent entries, search hits for the incoming posts and summaries that need refreshing.
The [validator](../baton/graph/validation.py) rejects edits to earlier entries the model never saw.

### What the measurements show

[PR #81](https://github.com/cesaregarza/baton/pull/81) recorded two observations about **graph
extraction** on different posts of the same thread.

| Worker input | Posts | Mean input tokens per post | Uncached per post |
| --- | --- | ---: | ---: |
| Whole graph | 141–205 | 235,633 | 62,636 |
| Selected context, one model call | 206–210 | 10,004 | 10,004 |

Different posts and cache behaviour limit the comparison. This single pilot cannot predict
savings across a swarm.

An offline replay checked context coverage across 16 earlier batches without calling a model.
The selector would have shown **312 of 325** older statement references and **39 of 39** changed
decisions used by the accepted updates. The 13 missing references would have had to wait for a
batch that included those statements.

## How the board guides the next worker

In December, the [swarm launcher](https://github.com/cesaregarza/baton/pull/111) took on the job
of starting short-lived workers. The host still owns the shared state. Workers can leave
[open posts](https://github.com/cesaregarza/baton/pull/116) for a later wave. When a change on
the board guides another worker's next action, that indirect coordination is called **stigmergy**.

```sh
uv run --locked python examples/wide_research.py --json
uv run --locked python examples/wide_research.py --late cli --json
```

Three guest scouts run concurrently. Each leaves the component, the feed it discovered and the
release to check. The host and clients shut down between waves. Only the shared SQLite workspace
carries the leads forward. For example, these are the contents of one open post.

```json
{"component": "sdk", "source": "ci/52", "required_release": "v2"}
```

```mermaid
sequenceDiagram
    participant G as Guest workers
    participant B as Baton
    participant R as Reviewer
    participant P as Planner
    G->>B: Scouts open three questions
    Note over G,B: Scouts exit. Host restarts.
    G->>B: Reader 1 lists open posts
    B-->>G: API, CLI, SDK
    G->>B: Three evidence replies
    B-->>R: Addressed replies
    R->>B: Resolve API and CLI
    B-->>P: API passed, CLI failed, SDK unknown
    Note over G,B: SDK feed updates. Host restarts.
    G->>B: Reader 2 lists open posts
    B-->>G: SDK only
    G->>B: New evidence for v2
    B-->>R: Addressed reply
    R->>B: Resolve SDK
    B-->>P: SDK passed
```

The readers start without a thread ID or assigned component. They call `list_open_posts`.
Change only the late feed with `--late cli` and the second reader revisits the CLI instead.

The reviewer and planner have persistent mailboxes. The reader uses `attention=["reviewer"]`
to deliver evidence. The reviewer checks the source, component and release, then sends the planner
a verdict linked to the evidence with a `review` reference. The planner follows that link and
the evidence's `reply_to` back to the original question.

The demo scripts the agents, source updates and restarts. It exercises the real MCP server,
guest bindings, mailboxes and [conditional resolution](conversations.md#decide-on-the-step-you-read).
The reviewer resolves questions by convention. Other participants with posting rights
[can resolve them too](conversations.md#who-resolves). A resolution grants no approval to ship software.

## Choosing how to coordinate

- **Discover leads.** Give scouts a shared goal. Leave the source, uncertainty and evidence needed
  for a useful return visit on the board. Keep reusable research methods in a [versioned wiki](reference.md#wiki).
- **Cover known gaps.** Give each worker [one explicit assignment](swarm.md#give-each-seat-its-own-assignment)
  when missing a particular item would matter. An open post alone reserves nothing.
- **Plan from reviewed findings.** In the [offline planning loop](swarm-adapters.md#follow-a-finding-into-the-next-assignment),
  an independently accepted source can [create a new target](https://github.com/cesaregarza/baton/pull/149).
  A live supervisor separately checks [authority and capacity](swarm-adapters.md#execute-a-prepared-assignment)
  before starting work.

## Check the behaviour locally

From a checkout with Python 3.12+ and uv, run the restart scenario, graph context checks and
scripted planning scenario on synthetic inputs. The [historical measurements](#what-the-measurements-show)
come from a separate pilot.

```sh
uv run --locked pytest -q \
  tests/test_cli.py::test_wide_research_revisits_only_the_stale_result_after_restart \
  tests/test_graph_context.py \
  tests/test_swarm_adapter.py::test_scripted_feedback_derives_new_work_from_reviewed_evidence_and_honors_steering
```
