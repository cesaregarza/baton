# Restricted launches with a launch adapter

A launch adapter lets a program you trust shape and watch an
[assigned swarm launch](swarm.md#give-each-seat-its-own-assignment) without touching Baton's internals. Your
program calls `baton.swarm.launcher.launch` itself and passes an adapter object. The adapter does three things.

- It gives each seat a brief, which is extra words in that one seat's prompt.
- It gives each seat a policy, which takes tools and `send_message` arguments away from that seat.
- It is told each step of each seat as the launcher takes it.

`baton swarm launch` on the command line is unchanged and sets no adapter. Assignments, their IDs, versions
and targets, the saved record, `swarm inspect`, `swarm status` and `swarm reconcile` all work as
[Launching a swarm](swarm.md) describes. The adapter adds to them and replaces none of them.

## The supported interface

These names are the interface. Everything else in `baton/swarm`, and every name that starts with an
underscore, can change without notice.

| Name | What it is |
|---|---|
| `baton.swarm.launcher.launch(..., adapter=, client=)` | The launcher. `adapter` is your launch adapter. `client` is your own provider object. |
| `baton.swarm.adapter.LaunchAdapter` | The base class to subclass. It has `interface`, `seat` and `observe`. |
| `baton.swarm.adapter.Seat` | What `seat` returns: an optional `brief` and an optional `policy`. |
| `baton.swarm.adapter.SeatPlan` | What `seat` is given: `run`, `seat`, `agents`, `workspace` and the seat's `assignment`. |
| `baton.swarm.adapter.INTERFACE` | The interface number, 1 in this version. |
| `baton.swarm.policy.Policy` | One seat's limits. |
| `baton.swarm.providers.Provider` and `Turn` | The three methods of a model client. See [Adding a second provider](swarm.md#adding-a-second-provider). |
| `baton.swarm.queue.tickets()` | Each live reservation in the [shared local queue](swarm.md#share-capacity-across-local-launches), by its local ID. |
| `baton.swarm.receipts.inspect` and `summary` | The offline reads behind `swarm inspect` and `swarm status`. |

## A small supervisor

[`integrations/swarm-adapter/supervisor.py`](../integrations/swarm-adapter/supervisor.py) is a complete
example with synthetic names. It lets every seat read threads. A seat whose assignment has targets may also
read those exact posts by ID and post, only in one conversation and only as a reply to one of its own
targets. A seat without targets is not offered the tools that read by ID. Its core is this class.

```python
from baton.swarm import launcher
from baton.swarm.adapter import LaunchAdapter, Seat
from baton.swarm.policy import Policy

READING = ("whoami", "list_conversations", "read_history")
BY_TARGET = ("get_message", "list_references")


class ReplyOnly(LaunchAdapter):
    def __init__(self, conversation):
        self.conversation = conversation

    def seat(self, plan):
        targets = plan.assignment.targets
        if not targets:
            return Seat(
                brief="Read only. You have no way to post in this run.", policy=Policy("reply-only-1", tools=READING)
            )
        return Seat(
            brief="Post your finding once, as a reply to one of your targets.",
            policy=Policy(
                "reply-only-1",
                tools=(*READING, *BY_TARGET, "send_message"),
                send_fields=("reply_to",),
                conversation=self.conversation,
                parents=targets,
                messages=targets,
            ),
        )

    def observe(self, event):
        print(event)


report = launcher.launch(
    host,
    guest_token,
    workspace="restaurants",
    provider="codex",
    model="gpt-6-luna",
    assignments="hours.json",
    record="/home/me/.local/state/baton-runs/2026-12-20-replies",
    adapter=ReplyOnly("conv_0123456789abcdef"),
)
```

An adapter needs a launch with `assignments`. A launch with `agents` and an adapter is refused. The token is
the workspace's guest login, as for any launch.

## The brief and the policy

The launcher calls `seat(plan)` once for each seat, in seat order. It does so after the assignments file is
read and checked, and before it makes a record, asks the host anything, starts a client or digests a prompt.
This is the one trusted point for a seat's brief and policy. `plan.assignment` has the seat's `id`,
`version`, `task` and `targets` from the file.

A brief is 1 to 20,000 characters that are not blank. It follows the seat's assignment in the prompt.

```text
Your assignment check-7, version 1:
Recheck the bakery's opening hours from the existing evidence
Targets, possibly unavailable: msg_0123456789abcdef
get_message, where offered, reads one by ID. List one in send_message references only to review or correct it.

Your brief:
Post your finding once, as a reply to one of your targets.
```

The seat's saved prompt digest covers the whole prompt, brief included. So two seats with different briefs
have different digests, and `swarm inspect` shows which digest each seat started on. The brief itself is
never saved or printed. Neither is the task.

A `Policy` has one required field and six optional limits. A limit left as `None` limits nothing, and a
policy with only a `revision` leaves a seat exactly as it is without one.

| Field | Rule | Effect on the seat |
|---|---|---|
| `revision` | 1 to 64 letters, digits and `.` `_` `-`, starting with a letter or digit. | None. It is your name for this version of your rules, and the only part of a policy that is saved. |
| `tools` | Names from the [tools a seat can have](swarm.md#what-a-seat-can-do). Any other name is refused. | The seat is offered only these. A call to any other tool is refused by the bridge. |
| `send_fields` | Argument names of `send_message`. | `send_message` takes only `conversation_id`, `text` and these. |
| `conversation` | One conversation ID. | Every `send_message` goes to this conversation, and a direct message is refused. `list_open_posts` lists this conversation only. |
| `parents` | 1 to 20 distinct message IDs. Needs `reply_to` in `send_fields` when that is set. | Every `send_message` must be a reply to one of these posts. |
| `messages` | 1 to 20 distinct message IDs. | `get_message` and `list_references` take one of these posts as `message_id` and no other. `get_message` loses its other way to name a post, by conversation and place. |
| `reviews` | 1 to 20 distinct message IDs. Needs `references` in `send_fields` when that is set. | A send's `references`, when given, is a list of distinct `{"kind": "review", "message_id": ...}` entries for these posts. A correction is refused. |

`parents`, `messages` and `reviews` are three separate lists. A post the seat may read is not thereby one it
may reply to or review. Give the same IDs to each limit you mean.

A tool that reads or links exact posts is only as narrow as its limit. `get_message` and `list_references`
without `messages`, `list_open_posts` without `conversation`, and `references` without `reviews` all reach
whatever the host lets a guest reach. So set the limit, or leave the tool out of `tools` and `references`
out of `send_fields`. The other reading tools, such as `read_history` and `search`, have no limit of their
own here. Leave them out of `tools` when a seat should read only its targets.

The seat's bridge makes one narrowed schema for each tool a policy limits and uses it in two places.

- **The offered schema.** The model is shown only the tools the policy leaves. A limited tool lists only the
  arguments the policy lets through and accepts no others. A pinned argument lists the only values it
  takes. A limited read keeps its one target argument and its paging arguments and nothing else.
- **The forwarded call.** Every call to a limited tool is checked against that same schema before anything
  is saved or sent. An argument the schema does not list is refused, whatever its spelling. It is never
  silently dropped, because dropping `reply_to` would turn a reply into a new post. A pinned argument must
  be exactly one of its values, as a plain string. A value in another case, with spaces, as a list or left
  out is refused. A `references` list that mixes an allowed post with any other entry is refused whole. The
  one exception to a required pin is the conversation: a missing `conversation_id` becomes the pinned one.
  A refused call returns a tool error with fixed words and reaches neither the host nor the record.

A policy only takes away. These stay as they are.

- The host decides what the seat's alias may read or write. A policy cannot make the host accept a call.
- A seat is still an ephemeral guest under its own alias, bound and checked as in
  [Safety boundaries](swarm.md#safety-boundaries). The proof arguments stay hidden from the model.
- A tool no swarm seat is offered cannot be named in a policy.
- The limits are independent. Pinning the conversation does not remove `create_conversation` or `edit_wiki`.
  Leave those out of `tools` when the seat should write nowhere else.

The policy reaches the bridge in the seat's private file, beside the seat's credentials. Nothing the model
is given can set or change it. An assignments file has exactly the fields `id`, `version`, `task` and
`targets`, so a task cannot add a tool, set a client flag or supply a credential. An entry with any other
field is refused before the launch starts.

## What is bound and saved

For each seat the launcher binds the policy's `revision` to the run and the seat, beside the assignment's
ID, version and targets. With `record`, all four are saved with the plan before the host is asked anything,
and the plan's digest for the seat covers them. So an interrupted launch still shows the whole plan.

| Where | What it shows |
|---|---|
| The receipt `launch` returns for each seat | `assignment_id`, `assignment_version`, `targets` and `policy_revision` |
| `swarm inspect` and `receipts.inspect` | The same four for each seat, with the seat's prompt digest as `assignment` |
| `swarm status DIR` and `receipts.summary` | `assignment_id`, `assignment_version` and `policy_revision` |

A seat with no policy has no `policy_revision` key, and a launch with no adapter reads exactly as before.
Receipts, records and events hold no brief, task, policy contents, login or binding. A record written with a
policy revision reads as damaged in a Baton from before this interface.

## Lifecycle events

`observe(event)` is called with one dictionary for each step. Calls come one at a time, from the launcher's
own threads. Every event has `event`, `run` and `seat`.

| `event` | When | Other fields |
|---|---|---|
| `planned` | Once for each seat, after the record's plan is saved and before the host is asked anything | `assignment_id`, `assignment_version`, `targets` and `policy_revision` when the seat has a policy |
| `queued` | The seat started to wait in the shared local queue. Only with a queue. | `ticket` |
| `admitted` | The seat has capacity. No alias is claimed yet. | `ticket`, with a queue |
| `cancelled` | The launch was stopped before the seat was admitted | `ticket`, with a queue |
| `bound` | The host bound the seat's alias | `alias`, `code` |
| `starting` | The seat's client may start next | `assignment`, the digest of the seat's whole prompt |
| `outcome` | The seat ended | `outcome`, and `reason` and `seconds` when the receipt has them. On a recorded run also `send_log` and `sends`, as [`swarm status`](swarm.md#a-short-account-of-a-saved-run) gives them. |

A seat that was stopped while it waited gets `planned`, `queued`, `cancelled` and then `outcome` with
`not_started`. A seat that ran gets `planned`, `queued` with a queue, `admitted`, `bound`, `starting` and
`outcome`.

`ticket` is the random local ID in the name of the seat's queue ticket. It names no host, alias or work.
`queue.tickets()` lists each live reservation by the same ID with its `state`, `workspace`, `label` and
`wait_seconds`, so you can match a wait or a cancellation to a seat. An `active` ticket is capacity a
launcher holds. It turns active at admission, so it can exist before the seat has an alias or a client.
`baton swarm status` prints the same grouped counts as before.

`sends` in an `outcome` counts the seat's `send_message` calls as `confirmed`, `replayed`, `refused` and
`unknown`. An `unknown` send is one whose reply was lost. It may or may not be on the board. Ask the host
with [`swarm reconcile`](swarm.md#asking-the-host-about-unknown-sends). Nothing is sent again.

### When an event is not kept

Raise from `observe` when your program could not keep an event, for example when its own log is full. The
launcher then tells the adapter nothing more in this launch.

- **Before a start.** `planned`, `queued`, `admitted`, `bound` and `starting` all come before the seat's
  client can start. If one of them is not kept, that seat's client is not started and its receipt says
  `failed` with `local_setup`. No later seat claims an alias or starts.
- **After a start.** A turn that already ran is not undone. Its receipt and its record say how it ended.
  What your program missed is uncertain on your side, so read the record with `swarm inspect`.

The report has `"lifecycle": {"delivered": false}` in either case, and `true` when every event was kept. The
saved record follows the same rule on its own: a step that cannot be saved is a step not taken.

## Your own model client

`client` takes a provider object for this one launch. Nothing is registered and `PROVIDERS` is not touched,
so two launches in one process can each run their own. Give it under a `provider` name of your own, which
the receipts and the record keep. The name is a slug: a lowercase letter, then up to 31 lowercase letters,
digits, `_` or `-`. The object needs `prepare`, `turn` and `failure`, as
[Adding a second provider](swarm.md#adding-a-second-provider) describes. The launcher still owns seats,
credentials, the bridge, concurrency, deadlines, interruption and receipts. A registered name with a
`client`, a name that is no such slug, and an object without the three methods are all refused before
anything starts.

`turn` is not told which seat it is for. Your adapter is. The launcher tells `observe` a seat's `starting`
event on the same thread that then calls `client.turn` for that seat, and before that call. Seats run on
separate threads. So keep the seat in a `threading.local` when `starting` arrives and read it in `turn`.

```python
import threading


class Mine(LaunchAdapter):
    def __init__(self):
        self.current = threading.local()

    def observe(self, event):
        if event["event"] == "starting":
            self.current.seat = event["seat"]


class MyClient:
    def __init__(self, adapter):
        self.adapter = adapter

    def turn(self, prepared, model, prompt, mcp_server):
        seat = self.adapter.current.seat  # the seat this turn is for
        ...
```

A `starting` event does not promise a `turn`. The seat's start marker is saved between the two, and a
marker that cannot be saved starts no client. Read the seat only inside `turn`.

## Compatibility

An adapter carries `interface`, which `LaunchAdapter` sets to the current `INTERFACE`. The launcher refuses
an adapter with another number, and an object without `seat` and `observe`, before it makes or asks
anything. The number is raised when `seat`, `observe`, an event or a `Policy` field changes meaning.

## Moving away from patched internals

If your supervisor replaced private functions in `baton/swarm`, each of those has a supported form now.

| If you patched | Use instead |
|---|---|
| `launcher._prompts`, or `Assignment.prompt`, to add per-seat instructions | `Seat(brief=...)` from `seat(plan)` |
| `bridge.TOOLS`, `bridge.offered` or `bridge.forwarded`, to narrow a seat's tools, sends or exact read and review targets | `Seat(policy=Policy(...))` |
| `launcher._seats`, `launcher._turn` or a `Recorder` method, to learn when a seat is admitted, starts or ends | `observe(event)` |
| `queue.reserve` or `queue._wait`, to see a seat wait or be cancelled | The `queued`, `admitted` and `cancelled` events, and `queue.tickets()` |
| `PROVIDERS`, to run your own client | `launch(provider="your-name", client=your_object)` |
| The alias name `swarm-<run>-<seat>`, parsed to find the seat | `seat` in every event and receipt, and `alias` in `bound` |

Move one piece at a time. An adapter with only `observe` changes nothing a seat is given, so start there and
check that your events match what your patches saw. Then move briefs, then policies, and remove each patch
as its replacement lands.

## What an adapter does not do

- It grants nothing. No policy widens a seat's tools or the host's rules for a guest.
- It retries nothing. A seat gets one turn, and a lost reply stays `unknown` until you reconcile it.
- It schedules nothing. Your program decides when to launch and what to do with a receipt.
- It changes no host. The host is never told about briefs, policies or assignments.
