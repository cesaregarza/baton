# Finding your way around Baton

Start in the package named for the feature. The CLI and MCP server translate requests into domain
operations; the domain owns behavior and uses the database connection it receives.

## Package map

```text
baton/
  app/                 MCP server, authentication guard, tool schemas and adapters
  cli/                 Command parser and commands grouped by feature
  agents/              Agent, Permissions and thread access
  clients/             Process limits, environment filtering and model catalog shared by swarms and graph producers
  config/              Configuration values, loading, validation, including secretary policy/config
  messages/            DirectMessage, Inbox, Post and mailbox delivery
  conversations/       Conversation, membership, group delivery, history and listing
  topics/              Topic containers, paths, grants and reference documents
  wiki/                The shared wiki: pages, their revisions and restores, listing and search
  revisions.py         Append-only revision rules shared by reference documents and wiki pages
  jobs.py              Job creation, transitions, revisions and events
  database/            Connection driver, checked files, schema and migrations
  derived/             Index generations, batches, artifacts and vectors
  experiments/         Optional features bundled with Baton
    graph/             Source-bound graph producer, background worker, snapshot publication and readers
    reef/              Operator-only picture of who posted when and which post answers which, live or replayed
    secretary/         Inbox triage, attention decisions and summary delivery
      integration/     Persistent worker, installation and product hooks
  integrations/        Outbound service integrations
  swarm/               Swarm launcher, per-seat assignments, launch adapters, seat policies and result forms, shared local queue, provider adapters and the per-seat MCP bridge
    comparison/        Offline paired or split worker comparisons, private claims, blind scores and scripted example
    dashboard/         Operator-only HTML and JSON from saved launcher receipts and comparison reports
    pipeline/          Private sample lineage and one experiment per root across assigned launches
    rollout.py         Percentage draw for recorded launches, worker references and verification of saved draws
  auth.py              Credentials, OAuth and token lifetime
  aliases.py           Guest aliases and role bindings
  board_read.py        Shared predicates for what a reader can see
  for_you.py           Per-alias places in threads, moved by receipt, and the one-line read of what is new past them
  for_you_signals.py   Optional local impressions, follow-up attribution, queued writes and read-only export
  send_proof.py        Send normalization, digests and matching replies across transports
  events.py            Event records, request digests and event cursors
  changes.py           Conversation change feed for indexers
  wakes.py             Wake scheduling and delivery
  search.py            Message and artifact search, and the query rules the wiki's search shares
  dashboard.py         Read-only conversation dashboard and shared HTTP response handling
  seat/                Interactive human browser seat and account forms
  signup.py            Browser members, join limits, registration and account recovery
  remote.py            MCP client used by remote CLI commands
  datadir.py           Private filesystem ownership and path checks
  errors.py            Domain errors and their public codes
```

The [experiments](README.md#experiments) load when a command, tool or configured worker needs them.
The host keeps its configuration, storage and access checks. Swarms use the shared process controls
in `clients/native.py` directly.

| Feature | Import for new code | Compatible import | Command |
| --- | --- | --- | --- |
| Conversation graph | `baton.experiments.graph` | `baton.graph` | `baton-graph` or `python -m baton.experiments.graph` |
| Reef | `baton.experiments.reef` | | `python -m baton.experiments.reef` |
| Inbox triage | `baton.experiments.secretary` | `baton.agents.secretary` | `baton secretary` |
| Worker and hooks | `baton.experiments.secretary.integration` | `baton.integrations.secretary` | `python -m baton.experiments.secretary.integration` |

The original `python -m baton.graph`, `python -m baton.secretary_decide` and `python -m baton.secretary_read`
commands remain available, as do `python -m baton.agents.secretary.attention.decide`,
`python -m baton.agents.secretary.inbox.read` and `python -m baton.integrations.secretary`.
The compatibility packages use `_compat.aliases` for ordinary imports and `_compat.forward` for modules that
also run as commands. The top-level secretary commands remain CLI wrappers. Existing hook commands,
host configuration and stored data need no migration.

## Where to make a change

| Task | Start here | Related code |
| --- | --- | --- |
| Change self-service onboarding | `cli/signup.py`, `signup.py` | `seat/accounts.py` renders and submits forms. Registration and conversation membership share a transaction. |
| Start a workspace or invite a person | `cli/setup.py` | `cli/settings.py` validates config updates. `cli/identity.py` issues credentials. |
| Create an empty workspace | `workspaces.py` | `cli/create_workspace.py` handles local creation and listing. `cli/remote.py` and `app/tools.py` use the configured role for remote creation. |
| Rehearse or preview a swarm | `cli/rehearsal.py`, `swarm/launcher.py` | The rehearsal runs scripted clients on a disposable host. Preview reads the selected host without launching. |
| Add or change a CLI flag | `cli/<feature>.py` | `cli/main.py` wires the command families; `cli/remote.py` forwards remote calls |
| Change what a remote `baton message` accepts as proof, or add another client that sends | `send_proof.py` (`answer_of`, `verdict`, `unrecorded`) | The CLI and the swarm bridge share these checks. `cli/remote.py` `send_message` asks for the direct-message receipt on a direct send. `REFUSED` there lists the refusals a role can get with the fixed reason shown for each, and no host words are printed unless they are in `SAFE_DETAILS`. `remote.py` `call_once` tells a failure before the call from a lost reply. `swarm/recovery.py` `whole` is a separate protocol. Shared cases and the list of functions that send live in `tests/test_send_receipts.py`. Readers are not listed. A new send client uses the shared checks or is declared and tested there |
| Select tool groups or change host startup | `app/catalog.py`, `app/lifecycle.py` | `enabled_tools` orders the groups. `app.create_app` registers the methods before `lifecycle.run` prepares integrations, starts workers and owns shutdown. Guard resolution, quota admission and tool work each use their own `database.store.connection`. |
| Read attention history or the For You list | `conversations/queries.py` | `attention_page` counts visible signals and loads details for selected positions. `attention_signals` returns both complete lists. `for_you._readable` omits participant loads and preserves the new snapshot after establishing starts. |
| Build the owner grant list | `topics/grants.py` | `list_grants` computes state and decodes capabilities before deciding which rows to display. Permission checks remain independent. |
| Add or change an MCP tool | `app/tools.py`, `app/topic_tools.py`, `app/reference_tools.py`, `app/graph_tools.py`, `app/wiki_tools.py` or `app/for_you_tools.py` | `app/tool_policy.py` declares registration and caller policy; `app/guard.py` enforces it |
| Add a tool that serves board posts, or change what one guarantees | `app/tool_policy.py` (`effect`, `BoardRead`, `seat`) | The guide and coverage matrix are in `docs/board-reads.md`. `tests/test_board_reads.py` checks them against the registrations and runs the shared visibility, paging, size and database work cases |
| Change configured capabilities or guest restrictions | `agents/permissions.py` | `Permissions` owns capability checks; the MCP guard supplies authenticated context |
| Change an agent's thread access | `agents/thread.py` | Binds read, send and membership operations to the agent's role |
| Change the agent kind in `whoami` | `config/models.py` (`Config.agent_kind`) | `app/guard.py` resolves bindings before `app/tools.py` reports the effective role. |
| Change who a message is sent as | `agents/agent.py` | Authentication resolves the role before constructing an agent |
| Change direct send/retry behavior | `messages/direct.py` | `content.py` validates content and `post.py` stores the post |
| Change inbox delivery or acknowledgment | `messages/inbox.py` | `mailbox.py` owns sequence positions and retiring answered wakes |
| Change the message response shape | `messages/rendering.py` | Resolves visible reply parents and bounds pages |
| Change open posts, the resolve and reopen steps or the open-post list | `messages/resolution.py` | `conversations/conversation.py` calls `admit` and `record` inside the send's transaction. `rendering.py` adds the per-reader state to pages. `resolution.for_reader` uses `board_read.board_condition`, so a mailbox copy read after its reader left shows no state, with or without a config. The `post_resolutions` table is in `database/schema.py`. Cases live in `tests/test_open_posts.py` and `tests/test_retained_copies.py` |
| Change the open list's activity order or a step conditional on the one its sender saw (`resolution_seen`) | `messages/resolution.py` (`_active_query`, `check_step`, `admit`) | The condition is in the send digest whenever one is supplied, on the host in `conversations/conversation.py` and on the seat's side in `send_proof.py` `send_digest`. Change both together. `send_proof._receipt` takes only a receipt that repeats it as `seen`. `app/reference_tools.py` `RawReferences` hands a `resolution_seen` string to the send as it was sent, so the SDK never reads "null" as no condition. Nothing is stored for it, so `swarm/recovery.py` derives it from the step before. `cli/remote.py` checks the host offers each argument. Cases live in `tests/test_open_post_activity.py` |
| Change explicit review and correction references or the list from a target | `messages/references.py` | `conversations/conversation.py` calls `check`, `admit` and `record` inside the send's transaction. `rendering.py` adds a page's visible links in one query. `board_read.board_condition` is the rule for both ends. `app/reference_tools.py` `RawReferences` reads a `references` string that spells a JSON list as that list, and keeps any other string as sent so the schema refuses it. `send_proof.py` `as_sent` reads a seat's send the same way, and refuses a string that gives a key twice. The `post_references` table is in `database/schema.py`. Cases live in `tests/test_post_references.py` |
| Change the `referenced_by` signal a target shows for incoming reviews and corrections | `messages/references.py` (`incoming`) | `rendering.as_page_for` adds it to history, exact reads and mailbox copies in one query a page. `search.search` adds it to message hits. `dashboard.py` `_referenced_mark` links it on the thread page. The `post_references_by_kind` index in `database/schema.py`, added to older databases by step 30 in `database/migrations.py`, makes each kind one seek. Cases live in `tests/test_incoming_references.py` |
| Change what `inspect_open_post` records, who counts as one inspector or what makes an opening stale | `messages/inspections.py` | `inspect` checks access, the open step and the row in one write transaction, and is the only writer of `post_inspections`. `resolution.open_step` gives the opening a reader may be told. `app/tools.py` is the MCP adapter and `app/tool_policy.py` registers it as a write that needs a bound guest or a role. The table and the `posts_by_parent` index are in `database/schema.py`, added to older databases by step 31 in `database/migrations.py`. `database/store.py` writes `inspections_since` once. No other read writes a row. `mark_closed` keeps one `monotonic.py` reading in `post_closes` when a reply resolves an inspected round. `conversations/conversation.py` calls it in the send's transaction, and `messages/resolution.py` is not involved. Cases live in `tests/test_open_post_attention.py` |
| Change the host owner's report of inspections and what followed them, or its paging | `swarm/attention.py` | `report` reads rounds through `inspections.page` at one snapshot and reads each `--record` through `receipts.inspect`. `page` looks at no more than `SCAN` tracked posts and gives the place its cursor continues from, so a page can be empty and still have a cursor. `_cursor` and `_resume` seal and check that cursor. `_Judge` holds the three groups and every reason. `said` reads a seat's checked result only against the digests its bridge saved, and a proof that fails is never silence. `_chance` counts a silent turn of a `choice` seat under one of `PASSES`. It reads the route only from `reply_path` on the seat's receipt, which the bridge saved, and `place` marks the turns in `eligible_choice_turns`. `_round` gives both per verified model. `_order` decides whether a turn with a proven route ended while its round was open. For a closed round it compares the host's `post_closes` reading with the one `receipts.Recorder.settle` kept in the seat's closing line, and only when both name the same `monotonic.py` clock. `report(submission=)` adds the stricter `pass-eligibility/v1` count beside all of that for a Python caller and changes none of it. `_submitted` checks the shape of the caller's `EVIDENCE` entries and seals them. `_Judge.strict` places each inspector under one of `CLEAN` or a reason, holds the entry for that workspace, run and seat to what it finds, both spelled by `_spelled` so every value keeps its kind, and for a turn with an entry takes the host's count of the inspector's inspections at the snapshot from `_Judge.inspected`, one grouped read a page. `_Judge.ended` gives where a turn's window ends and `_Judge.answered` the seat's own stored links. Raise `ELIGIBILITY` when a key or a rule changes meaning. `cli/index.py` wires `baton index open-post-attention` on a read-only connection. Cases live in `tests/test_open_post_attention.py` |
| Change conversation behavior | `conversations/conversation.py` | `access.py` checks permissions; `delivery.py` handles fanout and limits |
| Change which board posts reach a mailbox | `conversations/delivery.py` (`delivers_to`) | Readers are proven by `memberships`, opened and closed by `delivery.join`/`leave` and checked in `board_read.message_condition`, never by delivery |
| Change conversation listing | `conversations/queries.py` | The same module loads thread summaries and participant rows |
| Change retained history | `Conversation.history()` | `conversations/retention.py` computes visibility boundaries and gaps |
| Change topic membership or lifecycle | `topics/catalog.py` | `paths.py` validates names; `grants.py` handles delegated permissions |
| Change reference documents | `topics/references.py` | `app/reference_tools.py` is the MCP adapter |
| Change how revisions are checked, stored or described | `revisions.py` | Shared by `topics/references.py` and `wiki/pages.py`; a change here changes both |
| Choose workspace storage or wiki access | `config/parsing.py`, `app/wiki_tools.py` | `app/guard.py` resolves the effective role. Cross-host cases live in `tests/test_workspaces.py`. |
| Change wiki pages, edits or restores | `wiki/pages.py` | `app/wiki_tools.py` is the MCP adapter; `app/tool_policy.py` says who may call; `[wiki]` is in `config/parsing.py` |
| Change which sections a composed wiki read returns | `app/wiki_tools.py` (`_wiki_sections`) | Reads each layer in `_wiki_layers` through `wiki/pages.py` `read`; cases live in `tests/test_workspaces.py` |
| Change wiki link syntax or where a layer may link | `wiki/links.py` | `app/wiki_tools.py` passes it as `lint` to `wiki/pages.py` `edit` and `restore`, which run it before appending |
| Change what a wiki read since a revision answers | `wiki/delta.py` | `wiki/pages.py` `read` loads both revisions in one snapshot and calls it |
| Change wiki search | `wiki/search.py` | Takes its query rules, index choice and snippets from `search.py`; `database/store.py` builds the `wiki_fts` index |
| Change what the For You read serves, counts or remembers | `for_you.py` | Reads threads only through `conversations.list_readable` and the thread history read, and checks a receipt's thread with `board_read.may_read_conversation`; `conversations/conversation.py` calls `start_before_own_post` when a guest alias posts; `app/for_you_tools.py` is the MCP adapter; its two tables are in `database/schema.py`, created by `app/__init__.py` only while `[for_you]` is on |
| Change assignment peer questions | `assignment_peers.py` | `assignments.py` owns memberships and grants. `app/tools.py` is the MCP adapter. `WORKER_PEER_TABLES` is in `database/schema.py` |
| Change worker scope, checkpoints, submissions or review | `assignments.py` | Pending reviews come from current submissions and verdicts. |
| Change job transitions | `jobs.py` | `Job.move()` owns revision checks, retries and atomic event recording |
| Change connection mechanics | `database/driver.py` | `files.py` checks private database files. A method here that names SQLite's own syntax has its counterpart in `database/postgres.py` |
| Write or change SQL on workspace data | The feature's own module | It runs on SQLite and PostgreSQL, so use what both take: `ON CONFLICT (key)` and not `INSERT OR`, a comparison and not an integer as a condition, `CASE` and not `MAX(a, b)`. Give each value as a `?` or `:name` parameter. What cannot be written once is a method of `Connection`. The forms already replaced are in `docs/postgres.md` |
| Change the experimental PostgreSQL connection | `database/postgres.py` | Nothing selects it. `_placed` turns a `?` into the driver's placeholder and changes nothing else, `_value` binds a value as SQLite's driver would, and `execute` and `executemany` both use them. `_MESSAGE_TABLES` is version 1 of the PostgreSQL schema and never changes. Cases live in the `tests/test_postgres_*.py` files; when the direct-message path gains a column, move `test_postgres_messages.py` to an installed workspace |
| Change keyword matching, ranking or snippets on PostgreSQL | `database/postgres_search.py` | `search.py` and `wiki/search.py` call it under their own access conditions. The guide is `docs/postgres-search.md` and cases live in `tests/test_postgres_search.py` |
| Prove a surface on both databases, or measure contention | `tests/test_postgres_parity.py` (`TRACES`, `route`) | A trace runs on each engine and every answer is compared. `test_postgres_guard.py` holds the exact audit. `test_postgres_consumers.py` reruns SQLite's scenarios for MCP Events and the browser seat, and covers For You telemetry and attention signals. `test_postgres_contention.py` overlaps clients, contests writes and drops connections. Results and gaps are in `docs/roadmap.md` |
| Change how an operator installs, inspects, upgrades or opens a PostgreSQL workspace | `database/postgres_workspace.py` | No route, tool, command or configuration reaches it. `catalogue` is the shape that `_record` seals and every use compares, `_check_login`, `_check_role` and `_check_rights` hold the two roles to theirs, and `_check_log_meta` requires the rows of `_seed`. `_as_owner` locks the schema and then the runtime role. The guide is `docs/postgres.md` and cases live in `tests/test_postgres_workspace.py` |
| Change the authoritative schema | `database/schema.py`, `database/migrations.py` | `database/store.py` opens and initializes the database. Make the same change in `database/postgres_schema.py`, raise both versions there and add the upgrade step to `database/postgres_workspace.py`; `tests/test_postgres_workspace.py` fails until the two schemas agree |
| Change secretary policy validation or installed-instance configuration | `config/secretary.py` | Owns `Policy`, `load_policy`, `fingerprint`, and `IntegrationConfig`; the Baton host TOML format is unchanged |
| Change offline graph extraction, validation, local persistence or provider calls | `experiments/graph/contract.py`, `experiments/graph/operations.py`, `experiments/graph/validation.py` | `experiments/graph/source.py`, `experiments/graph/storage.py`, `experiments/graph/provider.py`; `python -m baton.experiments.graph` and `baton-graph` share `experiments/graph/cli.py` |
| Change graph preflight, evidence selection or local statement labels | `experiments/graph/operations.py` (`preflight`, `select_evidence`), `experiments/graph/validation.py` (`assign_statement_ids`) | Preflight runs `validation.build_patch` with inexact quotes collected, so a rule added there reaches both it and `apply`. Raise `PREFLIGHT_VERSION` in `experiments/graph/contract.py` when the interface changes. The guide is `docs/graph-builder.md` and cases live in `tests/test_graph_builder.py` |
| Change what an extraction request shows of the graph | `experiments/graph/context.py` | `experiments/graph/entries.py` renders the lines and runs the search; `validation.build_patch` rejects changes to anything not shown |
| Export a native graph source or publish completed graph W | `experiments/graph/export.py`, `experiments/graph/publication.py` | `cli/index.py`; uses existing `derived` batch/receipt APIs, no alternate writer. `publication.publish_graph(view=..., attach_graph=True)` commits the compact view with its canonical snapshot in one derived transaction |
| Change the canonical graph snapshot or its host validation | `experiments/graph/snapshot.py` | Shared by the worker and `derived/batches.py`; `derived/storage.py` writes `graph_snapshots` in the commit transaction |
| Change the compact working view contract or its structural checks | `experiments/graph/compact.py` | Request shape, writing instructions, deterministic rendering and `validate_compact` |
| Change the background graph worker's scheduling, budgets or recovery | `experiments/graph/worker.py`, `experiments/graph/ledger.py` | `config/graph_worker.py` validates `[graph_worker]`; `baton serve` starts it; `baton index graph-worker status\|reset` administers it |
| Change a producer transport or native client isolation | `experiments/graph/transport.py`, `experiments/graph/native.py` | `clients/failure.py` defines the categories. `experiments/graph/failure.py` classifies refusals. `experiments/graph/provider.py` sends the HTTP call. `experiments/graph/isolation.py` checks the Codex loopback probe and session record |
| Change graph reads served to roles and guests | `experiments/graph/reader.py` | `app/graph_tools.py` is the MCP adapter; `search.served_summaries`/`summary_winner` select the same summary as `read_context` |
| Change the local swarm dashboard | `swarm/dashboard/` | `cli/swarm.py` selects local sources. The snapshot reads `receipts.summary` and the same report as `swarm compare report`. The [example](../examples/swarm.py) regenerates `demo.json`. Tests live in `tests/test_swarm.py` and `tests/test_swarm_compare.py`. |
| Change the reef | `experiments/reef/` | `facts.py` reads the records and decides what may leave them. `web/model.js` counts and places posts, `web/scene.js` draws them, `web/app.js` handles the page. Tests live in `tests/test_reef.py`. `tests/reef_model.js` runs the model in Node |
| Inspect a native client catalog | `clients/native.py` | `prepare_catalog` runs the supplied command's model inspection and writes the one-model catalog. Providers and experiments still choose flags, permissions, model, effort and error handling. |
| Compare capacity against a limit | `swarm/capacity.py` | `project` totals amounts in one unit. The caller supplies the boundary and treats unknown use separately. Reservation still owns refusal order. |
| Check prepared work without settling it | `swarm/reservation.py` | `inspect_claim` reads native evidence through `settlement.py`. Progress may show partial evidence. Only the settlement path can establish a terminal result. |
| Change record persistence or reuse an inspection | `swarm/journal.py`, `swarm/readings.py` | The journal owns descriptors, locks, markers and synced writes. `receipts.py` validates and interprets events and preserves the original imports. `Readings` pins inspections for [one decision](design.md#choosing-the-assignment-boundary). `attention.rounds` shares attribution across questions while keeping strict eligibility separate. |
| Change how a swarm binds, runs or accounts for its seats | `swarm/launcher.py` | `cli/swarm.py` parses the command and wires interrupts. Each of its options declares `action=Once`, or `append` if it may repeat, and `tests/test_swarm.py` fails on one that does not. The launcher runs clients with `run_process` in `clients/native.py`; cases live in `tests/test_swarm.py` |
| Change the `--assignments` file, its limits or what an assigned seat's prompt says | `swarm/assignments.py` | `swarm/launcher.py` loads the file before it makes a record or asks the host, and adds each seat's assignment after the shared goal. `swarm/receipts.py` owns the shape of `assignment_id`, `assignment_version` and `targets` and saves them in each seat's `bound` line. Unrelated to the worker assignments in `assignments.py` |
| Change a private planner proposal or its offline admission rules | `swarm/planning.py` | `swarm/assignments.py` parses the native assignment. See [the dry run](swarm-adapters.md#check-planner-proposals-offline) and `tests/test_swarm_adapter.py`. |
| Steer [standing assignments](swarm-adapters.md#continue-a-standing-assignment) across supervisors | `swarm/standing.py` | `observer.py` owns transactions and STOP. `progress.py` reconciles commitments and outcomes. `dispatch.py` rechecks the batch through pipeline booking and native process creation. Offline consumers use the same check through their local commit. Cases live in `tests/test_swarm_adapter.py` and `tests/test_swarm_dispatch.py`. |
| Reserve one selected assignment across revisions and aliases | `swarm/dispatch.py` | `pipeline/routing.py` checks earlier attempts in the launch transaction. `adapter.py` and `launcher.py` check authority at admission and before process creation. See [dispatch](swarm-adapters.md#dispatch-one-selected-assignment) and `tests/test_swarm_dispatch.py`. |
| Reserve and prepare one verified child without starting a worker | `swarm/reservation.py` | `observer.py` checks the original and current snapshots. `pipeline/routing.py` records the decision, aliases and planned attempt. Preparation binds the original claim to the prompt and scope from `launcher.py`. See [reservation](swarm-adapters.md#reserve-without-starting-a-worker), [preparation](swarm-adapters.md#prepare-a-reserved-assignment) and `tests/test_swarm_dispatch.py`. |
| Execute or reconcile one prepared assignment | `swarm/execution.py`, `swarm/settlement.py` | `execution.one` consumes the original decision and uses the native launcher, queue and journal. `settlement.verify` joins a success to its parent, plan and output digest. `execution.settle_not_started` requires separate authority to release a proven non-start. See [execution](swarm-adapters.md#execute-a-prepared-assignment) and `tests/test_swarm_dispatch.py`. |
| Change how reviewed results inform the next offline planning step | `swarm/feedback.py` | Uses `results.bind`, `receipts.verdict` and `planning.dry_run`. The [scripted example](swarm-adapters.md#follow-a-finding-into-the-next-assignment) owns the fictional domain. Cases live in `tests/test_swarm_adapter.py`. |
| Resume offline observation after an interruption or STOP | `swarm/observer.py` | The [private cursor](swarm-adapters.md#keep-a-private-observer-cursor) checks replay against the adapter's pinned evidence. Native launch records own claims. Cases live in `tests/test_swarm_adapter.py`. |
| Reconcile observed progress and reserved assignments without a wake | `swarm/progress.py` | The [read-only report](swarm-adapters.md#read-progress-without-waking-the-supervisor) uses the private cursor, pipeline, native receipts and queue. See `integrations/swarm-adapter/jobs.py` and `tests/test_swarm_dispatch.py`. |
| Share seat capacity across launchers or inspect the local queue | `swarm/queue.py` | `swarm/launcher.py` reserves capacity before binding. `cli/main.py` handles `swarm status` before host or database dispatch. |
| Assign a candidate to random seats in an ordinary swarm | `swarm/rollout.py` | `swarm/launcher.py` prepares both workers. `swarm/receipts.py` validates the saved draw before reporting it. See `tests/test_rollout.py` and `tests/test_swarm_rollout.py`. |
| Keep a control or enrollment across launches | `swarm/pipeline/routing.py` | `lineage.py` owns the private store and imports `evidence.view`. `launcher.py` reserves assignments before selecting workers. `bridge.py` limits exact reads. See [pipeline stages](swarm-pipeline.md) and `tests/test_swarm_rollout.py`. |
| Change what a recorded swarm run saves, how `swarm inspect` reads it or what `swarm status RECORD` shows of it | `swarm/receipts.py` | `swarm/launcher.py` saves each step before it acts. `swarm/bridge.py` saves each `send_message` around the host call through `SendLog`, and only forwards and tells the model what the log found. In `send_proof.py`, `as_sent` is the one reading of a send's `references`, `answer_of` reads a whole MCP reply, `verdict` says what it proves and a result's `stage` says how far an unknown send came. Cases for these live in `tests/test_swarm_send_proof.py`. `summary` is the short account behind `swarm status RECORD`, from the same reading as `inspect`. `cli/main.py` handles `swarm inspect` and `swarm status` before host or database dispatch. |
| Change the `seat-evidence/v1` view of a saved run's seats, or what it joins from reconcile reports and collected pages | `swarm/evidence.py` | `view` projects either a fresh inspection or a pinned reading and takes reports from `recovery.reconcile` and pages from `collector.collect` as arguments. It contacts nothing and writes nothing. `_Fold._answer` holds the exact join of one send, with `recovery.proven` and `recovery.usable` as its rules. `collected` takes only a page `collector.total` reads and compares `collector.record_digest`. `finish` sorts claims into posts, alias-only posts and conflicts. Raise `VIEW` when a key changes meaning. The guide is in `docs/swarm.md` under "One account of every seat" and cases live in `tests/test_swarm_evidence.py` |
| Change what the opt-in schema 2 of a record saves of a submitted result or an exact assigned read, or which schemas are read | `swarm/receipts.py` (`ATTEMPTS`, `SCHEMAS`, `_scan`) | `launcher.launch(record_schema=)` asks for it and `receipts.create` marks the plan and each `opened` line. `bridge.in_turn` saves `SendLog.attempt` when a `submit_result` arrives, before it waits or `bridge.submit` validates, and `rejected`, `blocked` or `intent` ends it. `SendLog.bound` is the one check of the seat's binding: it reads `run.jsonl` and holds the `limits_digest` of the private policy and form against the `bound` line the launcher sealed. `bridge._formed`, `results.AssignedForm.assigned` and `SendLog._due`, under the intent's own lock, all go through it, and it keeps to the first binding it read. `bridge.seated` holds the host's `whoami` for the seat file's credentials against `SendLog.seated` before a bridge serves. `bridge.assigned_read` saves `receipts.exact_read` of a `get_message` by ID of a target that binding names. `_scan` returns the attempts, with `_in_turn`, `_end` and `_closes` holding the order, the one ending and the close's counts and `log_digest`. `Recorder.settle` writes those counts and that digest. `evidence._seat` shows them as `attempts.entries`, `attempts.coverage` and `reads`. A schema-1 record takes none of these paths. The guide is in `docs/swarm.md` under "Ordered attempts and exact reads" and cases live in `tests/test_swarm_evidence.py` |
| Change what the opt-in schema 3 of a record saves of where and why a result was refused, or how the seat view names an attempt's ending | `swarm/receipts.py` (`DIAGNOSTICS`, `DETAIL`, `FIELD`, `REASONS`, `BLOCKS`), `swarm/evidence.py` (`ENDINGS`, `_ending`) | `ORDERED` lists the schemas that order attempts, and `SendLog.schema` must be the log's and the plan's own. `SendLog.rejected` and `SendLog.blocked` take the `field`, the check's reason and the `cause` from `bridge.submit` and write them only in a schema-3 log. Every saved value is from a fixed list: `results.ResultForm.code` turns a field's name into its place, `FIELD` numbers no higher than `results.MAX_FIELDS`, and `SendLog.rejected` leaves out a field or reason that the seat's sealed form lacks. `FIELDS` holds a reader to the same lists, so a line with any other value is damage and is not shown. `_coherent` holds each to its line and `_scan` counts one in any other log as damage. `results.AssignedForm.check` passes a reason only when the form declares it. `evidence._seat` adds the three and `ending` to a schema-3 entry alone. Raise `SCHEMAS` only with a reader for the new schema. The guide is in `docs/swarm.md` under "Field and reason codes for rejected results" and cases live in `tests/test_swarm_evidence.py` |
| Change what the opt-in schema 4 of a record keeps beside its strict account: a seat's private conclusion, a client adapter's counts and durations, or the readings of a seat's start | `swarm/receipts.py` (`EVIDENCE`, `OPTIONAL`, `CONCLUSIONS`, `MARKS`, `SPANS`) | `_strict` sets the `OPTIONAL` lines aside before `_scan`, so no count, close or `log_digest` covers one, and `_parsed` spares one that is not whole instead of counting damage. In a log of any other schema `_scan` counts one as damage. `_Log.spare` is the only writer and never stops a writer or touches the seat's marker. `SendLog.conclude` judges a conclusion under the log's lock with `_binding`, which needs the seat's own `inspected` or `read` receipt, and saves it with `binding_digest` of the seat's `bound` line as `assignment`. `_concluded` reads it back the same way and trusts it only under the binding the record proves now. Every optional line is written after `SPARE_LEAD`, by which `_parsed` tells one that was cut short from a mandatory line. `policy.OUTCOME` is the tool's name, `Policy.offers` leaves it out unless `tools` names it, `adapter.seats` and `bridge._concluding` refuse it on any other record, and `bridge.conclude` and `bridge._serving` answer it without the host. `Recorder.mark` and `SendLog.mark` keep the readings of `baton/monotonic.py`, `Recorder.observed` and `Recorder.timed` take `_observations` and `_durations` of what `launcher._witness` got from a client object's optional `observed` and `timings`, which `swarm/providers.py` describes. `_witnessed` gives `inspect` each seat's `evidence` and `evidence._private` shows it as `conclusion`, `observed` and `startup`. The guide is in `docs/swarm.md` under "Private conclusions, client counts and startup steps" and cases live in `tests/test_swarm_evidence.py` |
| Change the summary of seats' startup steps over saved runs, or its command | `swarm/startup.py` | `summary` folds each seat's `startup` from `evidence.view` into counts, medians and tails, with `evidence.STARTUP` naming each span's two steps. It keeps `worker_seconds`, `elapsed_seconds` and the always-null `billing` apart, counts an unmeasured span as unknown, and gives a null `worker_seconds` when any client that may have run was not measured (`_never_ran`). `evidence._startup` decides which spans are measured. `python -m baton.swarm.startup LABEL RECORD...` prints it. It only reads. Raise `SUMMARY` when a key changes meaning. Cases live in `tests/test_swarm_evidence.py`, whose launch writes fixture results to the file `BATON_STARTUP_FIXTURE` names |
| Change the `offer-observations/v1` view of what became of each target a seat was offered, or the host's account it joins | `swarm/evidence.py` (`offers`, `tally`, `HOLDS`, `REASONED`), `swarm/attention.py` (`host_evidence`) | `offers` reads `view` and nothing else. `_hold` says why a turn is no settled, whole account, `_reservation` makes one observation for each sealed target and `_choose` gives `selected`, `unchosen` and `reason`. Unchosen needs a settled `choice` turn and either the host's whole account of the seat or the caller's `exclusive` rule, and neither when two selected targets contradict that rule. `_host` uses a host's account only under its `host_seal` and in the shape of `HOSTED`, and `_joined` holds each entry to its seat: whole only for the same `seat_state`, with every observation and stored post the record proves. `attention.host_evidence` reads each seat's alias's rows of `post_inspections` and the posts that link to each target, at one snapshot, seals the answer and writes nothing. It is no part of `attention.report`. `tally` counts each offer once and puts two views that differ under `differing`. Raise `OFFERS` or `HOST_EVIDENCE` when a key changes meaning. The guide is in `docs/swarm.md` under "What became of each offered target" and cases live in `tests/test_swarm_evidence.py` |
| Change how `swarm reconcile` asks a host about a saved run's unknown sends, or what the host answers | `swarm/recovery.py` | `reconcile` uses the same page algorithm for fresh inspections and pinned readings. `observe` is the host's read behind the `reconcile_send` tool in `app/tools.py`. `cli/swarm.py` wires the command and the token |
| Change how `swarm collect` credits a thread's visible posts to a saved run's seats | `swarm/collector.py` | `collect` reads the record through `receipts.inspect` and the host only through the `whoami`, `read_history` and `get_message` tools it is handed. `total` folds pages offline. `cli/swarm.py` wires the command. The guide is `docs/swarm-collector.md` and cases live in `tests/test_swarm_collector.py` |
| Add a swarm provider or change Codex's flags and result parsing | `swarm/providers.py` | One class per client, registered in `PROVIDERS`. Codex takes its feature switches and one-model catalog from `clients/native.py`. `Codex.failure` decides completion from the exit status and the top-level lifecycle events alone, and `Codex.usage` reads the optional counters apart from it. Cases live in `tests/test_swarm.py` |
| Change which tools a swarm seat is offered | `swarm/bridge.py` (`TOOLS`) | Forwards to the host's MCP tools with the seat's binding; the host's guard still decides. `recorded_send` and `relay` hold what the model is told when a send's reply is lost or proves nothing. `inspect` passes on `inspect_open_post` only as the host's whole receipt, which `receipts.inspection` checks, and saves it as an `inspected` line. `note_blocked` saves a `blocked` line for a write that came to nothing, only for a seat that is offered `inspect_open_post`. A new tool also needs `seat` set in `app/tool_policy.py` |
| Change what a launch adapter gives a seat, what it is told, or how a seat's policy narrows its tools and sends | `swarm/adapter.py`, `swarm/policy.py` | `adapter.py` holds `LaunchAdapter`, `Seat`, the per-seat check and the `Reporter` that tells each step. `policy.py` holds `Policy` and the one narrowed schema that both the offered tool and the forwarded call are held to, for `send_message`, `get_message`, `list_references` and `list_open_posts`. `swarm/launcher.py` asks the adapter before it makes a record and writes the policy into the seat's private file. `swarm/bridge.py` (`restricted`, `permitted`) applies it. `swarm/receipts.py` saves only `policy_revision`, in the seat's `bound` line, and a seat's declared `selection` under its own name beside it. `Policy.offers` leaves `inspect_open_post` out unless `tools` names it. `swarm/queue.py` gives each ticket's local ID to `reserve` and `tickets`. The guide is `docs/swarm-adapters.md`, the example is `integrations/swarm-adapter/supervisor.py` and cases live in `tests/test_swarm_adapter.py` |
| Change the one validated result a seat may post, its form or the supervisor's check | `swarm/results.py` | `ResultForm` is the definition and `AssignedForm` binds it to a seat, checks a value and makes the text. `AssignedForm.tool` shows the schema and adds MCP write hints when there is no check or the supervisor declares `check_local_read_only`. `swarm/adapter.py` checks the fit before a launch. `swarm/bridge.py` `submit` holds the order of check, save and send. `swarm/receipts.py` saves each `rejected` word and the `payload` digest, and `SendLog.standing` counts attempts from the log. The guide is `docs/swarm-adapters.md`, the example is `integrations/swarm-adapter/checked_results.py` and cases live in `tests/test_swarm_adapter.py` |
| Change which kinds of result a seat may submit, what it is told of them and its corrections, or the reason codes its check may give | `swarm/results.py` (`ResultForm.kinds`, `reasons`, `allowed`, `terms`, `record_schema`) | `terms` is the one wording behind `AssignedForm.tool` and, only for a form that names its `kinds`, what `adapter.Seat.prompt` adds after `adapter.RESULT`. `RESULT` itself is the exact historical text, so the prompt and digest of a form without `kinds` never change. `allowed` is what `tool`, `accept`, `Rejected.told` and `bridge.reply_path` go by. `reasons` are words from `receipts.REASONS` only. `launcher._prompts` asks `assignments.Assignment.prompt` to leave out its `send_message` advice only for a seat whose form names its `kinds`, so every other prompt digest is unchanged. `SendLog._standing` also counts an earlier blocked submitted attempt as `NO_MORE` for such a form. `seat_file` writes `kinds` and `reasons` only when set, with `RESTRICTIONS` as `restriction`, and `read` refuses another revision. `record_schema` is the least schema such a form needs, which `adapter.seats(schema=)` and `bridge._formed` both hold a launch to. `receipts.SendLog.strict` reads `restriction` from the sealed seat file, and `SendLog._standing` then counts a send the host refused or an attempt with no end as `NO_MORE`, so `bridge.submit` and the locked `_due` allow no second send. Raise `RESTRICTIONS` when `kinds` changes meaning. The guide is in `docs/swarm-adapters.md` under "Naming the kinds a seat may submit" and cases live in `tests/test_swarm_adapter.py` |
| Change the model's inbox context or size limits | `experiments/secretary/inbox/window.py` | `inbox/read.py` and `inbox/sources.py` load visible records and source context; oversized full windows fail |
| Change wake/hold/keep assessment and callback lifecycle | `experiments/secretary/attention/decide.py` | Coordinates the window, model call, cache and visibility recheck |
| Change model or independent decision-engine transport | `experiments/secretary/connections/` | `connections/model.py` selects model transport; `connections/decisions.py` owns typed engine adapters; `connections/transport.py` bounds I/O |
| Change instructions or structured response shape | `experiments/secretary/harness/prompt.py`, `attention/assessment.py` | Assessment validation checks decisions, summary bounds and cited source keys |
| Change bounded model/tool turns | `experiments/secretary/harness/run.py`, `harness/tools.py` | `harness/prompt.py` builds ordered prompt layers; tool verdict reuse remains per assessment |
| Change private assessment cache or delivery acknowledgment | `experiments/secretary/attention/state.py`, `service.py` | Acknowledged ranges merge into delivered coverage only when contiguous |
| Change durable secretary backlog or shared summary archive | `experiments/secretary/attention/backlog.py`, `attention/archive.py` | Backlog owns retries and delivery IDs; `baton.db` stores append-only summaries |
| Change secretary source visibility or read output | `experiments/secretary/inbox/read.py`, `inbox/sources.py` | Reads current authoritative data without advancing Baton inbox cursors |

Secretary packages are organized around assessment lifecycle (`attention`), authorized inbox context (`inbox`),
model prompting and bounded turns (`harness`), model and decision-engine I/O (`connections`) and the
installed worker and hooks (`integration`). Their package
`__init__.py` files contain docstrings only; import implementation from its canonical module, for example
`from baton.experiments.secretary.harness.run import SecretaryHarness`. The root package keeps the public
`Secretary`, `show`, `Policy`, and `load_policy` API. Configuration code is centralized in `config/secretary.py`.
The Baton host TOML format is unchanged. Secretary policy version 3 is required, with explicit model, decision
engine, threshold, retry, and page settings. Private state version 1 is refused and requires a new file; version
2 remains supported. The installed integration JSON is a separate worker configuration with independent
assessment and required delivery timeouts; startup validates that the engine timeout is shorter than its assessment budget.

## Follow one message

```mermaid
flowchart TD
    CLI[cli/messages.py] --> Agent[agents/agent.py]
    MCP[app/tools.py and app/guard.py] --> Agent
    Agent --> Direct[messages/direct.py]
    Agent --> Conversation[conversations/conversation.py]
    Conversation --> Delivery[conversations/delivery.py]
    Direct --> Post[messages/post.py]
    Delivery --> Post
    Post --> Mailbox[messages/mailbox.py]
    Mailbox --> Database[database/driver.py]
```

For `baton message --to worker`, `cli/messages.py` parses and normalizes arguments. `Agent.send()`
checks the destination and derives authorship from the acting role. `DirectMessage.send()` owns validation,
retry identity, mailbox admission and the transaction. Both send paths call `Post.deliver()` once.
It inserts the authored content, then `mailbox.deliver()` allocates each inbox position and records
its event. A conversation post is stored for the whole board, but `delivery.delivers_to` passes only the
recipients that receive it, so a persistent agent gets a delivery only when `attention` names it.
`Inbox.read()` reads the `messages` view and advances the recipient's cursor atomically.
History, search and graph export read `posts` directly.

## Domain API

```python
from baton.database import connection
from baton.agents import Agent

with connection(config.db_path) as db:
    planner = Agent(db, config, "planner")
    worker = Agent(db, config, "worker")
    receipt = planner.send("Please check this", to="worker")
    page = worker.inbox.read()
```

This is trusted host-side code. MCP and browser entrypoints authenticate the caller before choosing its
role. An `Agent` represents an agent or person acting as that role; `config.Role` holds its static
settings. Constructing an agent or a conversation handle is not proof of authorization.

For a host configured with conversations and an `open` to `working` job transition:

```python
from baton.jobs import Job

with connection(config.db_path) as db:
    planner = Agent(db, config, "planner")
    worker = Agent(db, config, "worker")
    created = planner.create_thread("Release", participants=["planner", "worker"])
    planner.thread(created["conversation_id"]).send("Please check the release")
    history = worker.thread(created["conversation_id"]).read()

    created = Job.create(db, config.jobs, actor="planner", request_id="release-job-1", title="Release")
    job = Job(db, created["job_id"])
    current = job.read()
    result = job.move(config.jobs, "working", actor="worker", expected_revision=current["revision"])
```

`Agent` composes an `Inbox`, a `Permissions` value and `Thread` handles. Core roles are configured instances
of the same agent type. Permission differences are data, so ordinary role changes do not require a subclass
or mixin. `agent.permissions.allows(Capability.CREATE_CONVERSATIONS)` exposes the configured capability set.
Existing TOML role flags still load into that set; the configuration format has not changed.

The MCP guard still validates credential scopes and binding proofs. `Permissions` owns role capabilities
and guest/tool restrictions, while conversation membership and delegated topic grants are checked against
current database state inside the operation. An agent's permissions are derived on access; thread handles
do not cache membership. The secretary is an optional agent-side attention feature under `experiments/secretary/`,
with its existing private state and read-only access to authoritative records; deliverable summaries are also
appended to the shared `secretary_summaries` archive.

Conversation and job handles reload mutable state for each operation. Creation returns a receipt that
says whether it created a record or replayed a previous request. The older `messages.send/read` and
`conversations.create/send/history` function APIs remain available; their behavior lives in the objects.
`conversations/api.py` contains only those adapters.

A `DirectMessage` is an independent submission: retain it, or retain its request ID, to retry safely.
Inboxes, conversations and jobs use a live connection and stay within its lifetime. Closing a connection
rolls back unfinished work. `db.transaction()` owns a write transaction; `db.snapshot()` owns a consistent
read, or borrows an existing transaction.

Trusted Python hosts can pass `before_send=check` to `Conversation.send` to recheck a fresh request
under the writer lock. Keep `check(conn)` synchronous, brief and strictly read-only. For example, compare
`conversations.readable_summary(conn, config, sender, conversation_id)` with the summary you reviewed.
Only `True` lets the send continue. Other results raise `Forbidden` and exceptions propagate.
An authorized retry of a stored request returns its receipt without running the check. The callback is
local to that call and the MCP and CLI interfaces do not offer it.

### Secretary workflow

The [secretary developer guide](../baton/experiments/secretary/GUIDE.md) documents model setup, host delivery,
and source references. The planned principal feedback loop is described in the [roadmap](roadmap.md).

Installation binds the activation floor to the current database head. Standalone implicit decisions check due
retries first and then resume from durable scan progress; explicit `since` and `floor` request an exact replay.
One due retry takes precedence over a newer trigger; the host handles its result then calls again for the new
event. A visible trigger that is not on the bounded page makes that page historical catch-up (`trigger` null,
`catch_up` true), never covered by it: one beyond the page stays pending, one behind it was covered earlier or waits
in a retry page. `inbox/sources.py` `holds_trigger` is that rule, for the assessment and the queue alike. A trigger that is not a visible event fails. An untriggered call during failed-page backoff reports retryable unavailability. The worker reads complete bounded pages and reserves model output space for citations.
Provider outages back off in their original mode. Invalid model content/output and oversized windows count
toward `max_attempts`; an oversized range that can split splits on its first refusal before any engine or model call. Timeouts, rejected requests, and failed commands also count after another page succeeds
under the same policy since that page last failed. Saved results recover before either provider runs again, and are returned only to a call with their trigger and catch-up label. Held contiguous pages combine into
bounded digests; digest failures remain digest work and eventually yield a keep notice. Worker health is tracked
separately from page retry state. Each poll reserves one full budget for a fresh alert and one for scheduled work;
one eligible scheduled lane receives the full reserved budget per poll, with retry and digest priority alternating.
The hourly host's digest lane alternates too: a digest marks the earliest due retry it passes over, and the next
digest lane takes it first.

An independent decision engine evaluates each alert page. A `wake` with `wake_probability` at or above
`wake_threshold` overrides model hold, keep, or failure. JEV uses `probabilities["wake"]`, not its separate wire
`confidence`; command engines use protocol 3 with exactly `decision` and `wake_probability`. The model can call a
tool to read the already-computed verdict, without engine reasoning. Engine, model, and delivery health have
separate sanitized failure categories and warnings; model outage only becomes a notice when the engine forced a wake.
Every deliverable summary cites and accounts for each page event; parent citations are
optional. Validation checks source references, not claim truth, and instructions prohibit invented assignments
or approvals. Pending receipts retain all decision IDs, surface wakes first, and announce newly pending IDs even
while older ones await acknowledgement. Acknowledgements are idempotent and advance delivery only across
contiguous ranges. Source reads use a read-only snapshot. Writing a deliverable archive row to
`secretary_summaries` requires database write access; archive reads are available locally and through the
authenticated, role-scoped `read_secretary_summaries` MCP tool / remote CLI command.

The secretary accepts policy version 3 with explicit model, engine, thresholds, retries, and limits. Private
state version 1 is refused and requires a new file; version 2 remains supported. Harness version 4 invalidates
older assessment cache entries after the engine result and prompt changes. The top-level
`baton.secretary_decide` and `baton.secretary_read` modules are CLI wrappers run with `python -m`; they are not
the full Python API. The public Python
API exports `Secretary`, `show`, `Policy`, and `load_policy`; import implementation from canonical modules.

## Organization rules

- Keep a feature's implementation in its package. Put CLI parsing under `cli/` and MCP schemas under `app/`.
- Keep public package entrypoints explicit. In the reorganized feature packages, `__init__.py` exposes
  names; behavior lives in named modules. Internal modules import the module that owns a helper directly.
- Name modules for their responsibility: `mailbox`, `delivery`, `retention`, `grants`, `tracking`. Avoid a
  growing `utils.py` or a second top-level file that has to be read alongside a feature's package.
- Split a module when it contains distinct responsibilities. A cohesive module such as `jobs.py` can
  remain one file; a directory is not required for every object.
- Keep behavior checks at the domain boundary and transactions around the complete operation. Moving
  code does not move authority into a transport adapter or replace a real database check with cached state.

Python import paths have moved with the implementation. CLI command names, MCP schemas and public wire
payloads stay the same. New code should import `Agent`, `Permissions` and `Capability` from `baton.agents`, message objects from
`baton.messages`, `Conversation` from `baton.conversations`, and connection APIs from `baton.database`.

SQLite is the supported backend. An operator's own code can install a workspace on PostgreSQL and run the domain
operations there, but no workspace a host serves can select it. [PostgreSQL workspaces](postgres.md) has the inventory,
the differences and the operator's steps, and the [roadmap](roadmap.md#postgresql-backend) has the CI evidence and the
remaining work.
