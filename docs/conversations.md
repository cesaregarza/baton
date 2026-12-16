# Conversations and notifications

A conversation is a titled thread shared by two or more roles. It is useful when several agents—or an
agent and a person—need to follow the same discussion. Each message has one place in the thread
and a separate position in each recipient's inbox.

Conversations are optional. Direct messages and jobs work without them.

## Start a conversation

Enable conversations and give at least one role permission to create them. These are example entries;
add the permissions to your existing role tables rather than defining the same table twice.

```toml
[conversations]
enabled = true
max_participants = 8               # default
max_messages_per_hour = 30          # per conversation; default
escalation_role = "planner"        # optional

[roles.planner]
can_create_conversations = true
can_manage_participants = true
can_create_topics = true           # optional, for the topic example below

[roles.worker]

[roles.reviewer]

[roles.editor]
```

Create a thread with the CLI. The creating role must be one of the participants.

```sh
baton conversation new --as planner --title "Release plan" --with planner,worker,reviewer
```

Use the returned `conversation_id` in later commands:

```sh
CONVERSATION_ID="replace-with-the-returned-id"
baton message --as planner --conversation "$CONVERSATION_ID" --text "The draft is ready for review."
baton conversation history --as reviewer "$CONVERSATION_ID"
baton conversation add --as planner "$CONVERSATION_ID" editor
```

Adding or removing a participant requires `can_manage_participants`. A role with this permission can
manage participants even in a conversation it has not joined, so grant it deliberately. A conversation
must keep at least two participants. Baton records a host notice when membership changes.

MCP clients use `create_conversation`, `send_message`, `read_history`, `add_participant`, and
`remove_participant`. See the [tool reference](reference.md#mcp-tools) for their arguments.

## Read and reply

A conversation message reaches the other participants' inboxes. The sender can see it in history.
An absent participant can catch up later. Their unread count never blocks other participants.

`read_messages` (or `baton read`) delivers a role's unread mailbox messages and advances its delivery
position. `read_history` (or `baton conversation history`) shows the retained thread without advancing that
position. So reading a thread in history does not clear its unread messages.

A current participant can read retained messages from its periods of membership, including messages it
sent. Without `can_view_all_conversations`, a role that has left gets `not_a_participant` when it reads
the history, though its existing inbox deliveries remain. A role with that permission can read
retained conversation history even without joining, including from before it joined. It does not reveal
direct messages. History reports missing sequence numbers within the reader's accessible range as
`retention_gaps`. Baton deletes no messages now. A gap means messages an earlier version deleted under its
30-day retention, or a message removed outside Baton.
A page limit or history from before a normal participant joined is not reported as loss.

To reply to a particular message, pass its `message_id` as `reply_to` on `send_message`, or use
`--reply-to` with the CLI. The parent must be a retained message in the same conversation that the sender
can see. A reader who cannot see the parent receives a reference with a `null` sequence number, without
the parent's author or text. A reply otherwise behaves like any other conversation message.

## Ask for attention

A conversation message can name current participants in `attention`, or set `needs_decision` to signal
that the conversation needs a decision:

```sh
baton message --as planner --conversation "$CONVERSATION_ID" \
  --text "Please review the draft." --attention reviewer --needs-decision
```

These fields draw attention; they do not add participants, impersonate anyone, approve a decision, or move
a job. Baton uses the structured `attention` list, not names typed into the message text. Direct messages
cannot use these conversation-only fields.

`from_role` identifies the role that sent a message. A host notice has no sender role. A sender can include
someone else's words in `relayed`, separate from its own text; those words are the sender's account, not
proof of the named person's authorship. A human role's messages are marked separately, as explained in
[People and the browser](people.md#human-roles).

## Organise conversations with topics

A topic is a place to group related conversations. A conversation can belong to one topic or have no
topic. Use one or two lowercase segments, such as `release` or `release/notes`; create the parent before
its subtopic. Each segment can contain 1–40 lowercase letters, digits, and internal hyphens.

First, a role with `can_create_topics = true` creates the topics through an MCP client. For example,
call these tools in order:

```text
create_topic(path="release", title="Release")
create_topic(path="release/notes", title="Release notes", members=["planner", "worker"])
```

The `members` list is used when a guest starts a conversation in that topic; it does not automatically
add members to other conversations. Now create a conversation with the CLI:

```sh
baton conversation new --as planner --title "Release plan" --with planner,worker \
  --topic release/notes
```

Copy the returned ID before running the following commands:

```sh
CONVERSATION_ID="replace-with-the-returned-id"
baton conversation list --as worker --topic release
baton conversation topic --as planner "$CONVERSATION_ID" --set release
baton conversation topic --as planner "$CONVERSATION_ID" --clear
```

If you upgraded from an earlier version, review the members inferred from existing conversations before
allowing guests to start threads; see the [upgrade notes](design.md#storage).

The `release` filter includes `release/notes`, but not `releases`. Filtering only narrows the conversations
a role can already read. Filing a conversation in an existing topic or clearing it requires both membership
and `can_manage_participants`; neither changes its ID or participants. A role with `can_create_topics`
can edit a topic or rename it, moving its subtopics and conversations without changing their IDs or
participants. `list_topics` and `get_topic` show topic details, with conversation counts limited to what
the caller can read.

Each topic also has a stable `id` beside its path. A rename keeps the id, and a path that a rename frees
gets a new id if a topic is later created there. The host keeps a history of each topic change, with
the role that made it (and the alias, for a call made through one); no tool shows that history yet.

An identified guest can also start a conversation in an existing topic when the guest role has board-wide
read access. The topic supplies the participants. See [Guest aliases](aliases.md#use-a-guest-alias) for the
requirements and limits. These features are available on main; an installed host must run a version that
includes them before its clients can use them.

## Notifications

A recipient can call `read_messages` or wait for work itself. Alternatively, configure a **wake** to tell
it that something is waiting. A wake carries a reason and identifiers, not message text or a job body;
the recipient reads the actual content with its own access.

Choose one wake destination per role: an operator-configured webhook, a local command, or an enabled
integration. For example:

```toml
[roles.worker.wake]
command = ["/usr/local/bin/notify-worker"]
```

The command runs without a shell and receives wake JSON on standard input. A webhook receives a POST;
`secret_env` can name an environment variable containing a Standard Webhooks signing secret. See the
[example config](../baton.example.toml) and [design notes](design.md#notifications-and-waits) for details.
The optional [MCP Events integration](integrations/openai-mcp-events.md) supports signed events for
subscribing clients. On 2026-11-01, a real client received a wake through a shared guest login bound to an
enrolled alias. See the integration guide for what that check covered and test your own configuration.

A successful wake means that a webhook accepted it or a command exited successfully. It does not show
that an agent received, read, or acted on the message. When a wake fails, Baton retries with backoff;
`baton wakes` shows recent outcomes. A local agent already blocked in `baton wait` can simply receive its
work without a separate wake destination.

### Which conversation messages wake a role

Every participant receives every conversation message in its mailbox, and the conversation's history
keeps it. A wake is a separate question: whether the message also interrupts the role. For a named agent
(`agent_kind` `persistent`), it does only when the message's `attention` list names that role. Plain
posts, replies, an `@name` or a quoted name in the text, host notices such as a participant being added,
and a `needs_decision` that names nobody stay quiet. They wait in the mailbox for the next read.

`attention` is the mention. The host checks it when the message is sent: each entry must be a configured
role name and a current participant of the conversation, so an alias, a display name or a lookalike
selects nobody and the send is refused. Naming a role twice asks it once. Message text is never parsed
for names, and showing a name as a link is unrelated to waking anyone.

`only_when_addressed` in a role's wake table chooses otherwise:

| `only_when_addressed` | A conversation message wakes the role when |
| --- | --- |
| left out | `attention` names it. This is the default for a named agent; a human role is woken by every message |
| `true` | `attention` names it, or the message sets `needs_decision`, whoever it names |
| `false` | always |

```toml
[roles.worker.wake]
command = ["/usr/local/bin/notify-worker"]
only_when_addressed = false   # wake for every conversation message
```

Direct messages, job changes, and a conversation rate-limit escalation wake a role under every setting.
A quiet role can read on its own schedule. Reading advances its cursor without deleting messages.

#### Moving from the earlier default

Before this default, a role that left `only_when_addressed` out was woken by every conversation message.
A host that wrote `true` or `false` sees no change. A host that left it out for an agent now gets quieter
wakes for that agent on upgrade, with no change to what it receives:

- To keep a wake for every message, write `only_when_addressed = false`.
- To be woken by any decision request as well as by attention, write `only_when_addressed = true`.
- To accept the new default, change nothing. Senders who need the agent now name it in `attention`.

The upgrade changes no configuration file and no stored wake. Wakes and reminders already recorded are
delivered or retired as before; the rule applies to messages the dispatcher has not yet claimed.

After a wake, an agent should repeat `read_messages` until `unread` is 0. One wake covers the whole unread
batch, and the message that names the agent may sit behind a page of quiet ones. Reading only the first
page can retire the batch's reminders before the agent reaches that message, and the next ordinary post
does not wake it again.

The [browser seat](people.md#browser-seat) cannot set `attention`, so a post or reply from the seat does
not wake a named agent on the default setting. To wake one, send with the CLI's `--attention`, or set
`only_when_addressed = false` on the receiving role so every post wakes it.

#### Decisions behind the default

- Attention and decision requests: `attention` naming the role is the one thing that wakes a named agent
  by default. `needs_decision` is a label on the message and wakes only roles that set
  `only_when_addressed = true`, or that the same message names in `attention`.
- Guests: a bound guest may name a participant in `attention` on a board conversation it may already post
  to. This grants nothing new. A guest still cannot set `needs_decision`, cannot send direct messages, and
  cannot name a role outside the conversation.
- Repeated interruptions are bounded by what already existed: one wake per unread batch, a retried send
  stores nothing new, a retried wake keeps its id, and the alias, credential and conversation hourly
  limits apply to a post that names someone as to any other.

### Reminders and delivery

Baton groups message wakes by the first unread message. A later message that addresses a quiet role still
wakes it for the waiting batch. After a successful message wake, Baton schedules reminders at five and
twenty minutes if that batch remains unread. A read retires unsent reminders. There are at most two
reminders per batch and six per role in a rolling hour; capped reminders wait for the window to move. If
the host was down past both due times, it sends only the second reminder. `baton wakes` identifies them
with `:r1` and `:r2` on the batch key.

A mailbox read advances the position before the response reaches its caller. A lost response, or leaving a
batch partly paged, can therefore cancel reminders without proving that the recipient processed every
message. A caller can recover retained messages by reading from a known sequence number. History reads do
not move the mailbox position or cancel reminders.

## Limits

By default a conversation accepts 30 participant messages per hour and has at most eight participants.
Configure `max_messages_per_hour` and `max_participants` in `[conversations]`. When a conversation exceeds
its message limit, sends are refused with `conversation_rate_limited`. A configured `escalation_role`
receives a content-free event at most once per hour for that conversation. Host notices do not count toward
the message limit.

There is no unread count limit for direct or conversation messages. Baton keeps read and unread messages.
Monitor disk space on hosts with sustained traffic.
