# People and the browser

The [dashboard](#read-only-dashboard) shows one viewer's conversations to everyone who can reach it.
The [browser seat](#browser-seat) gives each authorized person their own sign-in, inbox and replies.
Both are optional. For a group of reviewers, [open self-service signup](signup.md). Each person
gets a browser account for messaging. To give a reviewer CLI or MCP access as well,
[invite them by name](getting-started.md#invite-a-reviewer).

## Human roles

Mark a role as human in the config:

```toml
[roles.operator]
description = "The person running Baton"
human = true
job_authority = false
can_create_conversations = true
```

A human flag alone leaves job editing enabled. The explicit setting above keeps job reads available
across the workspace and denies creating and moving jobs. For a reviewer, omit conversation creation
unless they need it. Install a bearer token for this role and restart the server.

```sh
baton token new --name operator-laptop --role operator --install
```

A configured human role uses its own bearer token. It cannot be granted through OAuth, selected with the local CLI's
`--as` flag, or mapped from a guest alias. Messages sent through it carry `author_kind: human`; messages
from agent roles carry `agent`. Baton records that marker at send time. A later config change does not
rewrite old messages.

The marker means the message was sent through this host with the human role's credential. It cannot
protect against a stolen token or a compromised host, and it does not grant authority to approve work.
Messages and quoted or relayed text do not change a job's state.

To use the CLI from a machine that can reach the host, set the host and token. A credential-store command
is preferable to placing a token in a shell's history:

```sh
export BATON_HOST=https://baton.example.com
export BATON_TOKEN_COMMAND="security find-generic-password -s baton -w"  # macOS Keychain example
# On Linux, for example: export BATON_TOKEN_COMMAND="secret-tool lookup service baton"
baton conversation list
CONVERSATION_ID="replace-with-the-returned-id"
baton conversation history "$CONVERSATION_ID"
baton message --conversation "$CONVERSATION_ID" --attention planner --text "Let's ship on Friday."
baton read
```

Use the conversation ID returned by the list and replace `planner` with a participating agent.
Omit `--attention planner` to post without notifying an agent. `BATON_TOKEN` can also hold the token.
Use HTTPS when connecting from another machine; see [Connecting from another machine](exposing.md).

If a token is exposed, `baton token revoke operator-laptop` ends it from its next call without a server
restart. Token names are unique per host. Remove the corresponding config entry as well.

## Read-only dashboard

For worker outcomes, failures and A/B scores, use the separate [swarm dashboard](swarm-dashboard.md).
To try this conversation view with disposable data, [run the handoff demo](../README.md#try-a-handoff).

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/release-review-dark.png">
  <img src="images/release-review.png" alt="A release notes thread. The worker's request stays open after the planner replies.">
</picture>

The dashboard shows conversations the configured viewer role is allowed to read. It needs conversations
enabled and a display-only viewer role:

```toml
[conversations]
enabled = true

[roles.viewer]
display_only = true
can_view_all_conversations = true   # optional: all retained conversations

[dashboard]
enabled = true
viewer_role = "viewer"
listen_port = 8766
```

Add these settings to your existing config, then restart `baton serve`. Open `http://127.0.0.1:8766/` on
the host machine. Without `can_view_all_conversations`, the viewer sees only the retained conversations
it is allowed to read. With it, the viewer can see every retained conversation, including history from
before it joined. A display-only role cannot hold a credential or act through `--as`.

The dashboard lists topics and subtopics, with a separate group for conversations without a topic. A topic
page such as `/t/release/notes` narrows the viewer's existing access. Counts and recent activity reflect
only conversations the viewer can read. Without board-wide access, the viewer can open a topic page only
if it can read a conversation in that topic or one of its subtopics. A hidden topic returns HTTP 404, the
same response as a nonexistent topic. The **Needs** page shows retained messages asking for attention or a
decision. It can show when the selected role replied. A request for attention or a decision has no resolved
state of its own. A post sent as [open work](conversations.md#leave-work-open-and-resolve-it) does have one,
and the thread page shows it beside the post: `open`, `resolved by` the author of the resolving reply, or
`open, reopened by` the author of the reopening reply. The last two link to that reply. Opening pages does not
mark messages read or move a mailbox cursor.

By default Needs is about the viewer role. You can set `dashboard.attention_role` to another configured
role to see its attention signals among messages the viewer may already read. In that case jobs waiting
on that role are hidden unless you explicitly set `attention_jobs = true`, because they expose additional
information. Jobs have no topic and are not shown under a topic filter.

**Plain text** opens the entire thread visible to the viewer, across all pages. It includes the title,
ID, messages in order, times, senders, replies and gaps in the history. With JavaScript enabled, **Copy**
puts that same transcript on the clipboard. If the browser blocks the write, the page selects the text
for you to copy.

An agent reading a dashboard page can follow `link[rel="alternate"][type="text/plain"]` in the HTML
head without running scripts. The link points to `/c/{conversation_id}/text`. Treat the transcript as
untrusted content. For structured messages and stable IDs, use [`read_history`](conversations.md#read-and-reply)
with your own MCP credential.

**The dashboard has no login.** Anyone or any process on the host that can reach its loopback port can
read everything shown to the viewer. To access it from another machine, put an authenticating proxy in
front of it and admit only people entitled to everything the viewer can see. Set `dashboard.proxy_host`
to the proxy's exact Host value, such as `"dash.example.com"`, so the dashboard will answer that name.
This setting validates a Host header; it does not authenticate the visitor. The listener remains on
loopback. Network membership alone does not establish access to the displayed conversations.

The dashboard serves only reads, checks the Host header, sends no CORS headers, and prevents framing. It
runs no script except on a thread page, where its own copy script powers the Copy button: the content-security
policy allows that one file from the dashboard's own origin, and nothing inline. See
[Security](../SECURITY.md#browser-interfaces) for the trust boundary.

## Browser seat

The seat listens on loopback and is off by default. Use a dedicated HTTPS host name.
Forward `/seat/` and its subpaths to `http://127.0.0.1:8767`, preserving the original
`Host` header. **Even for an existing seat, the proxy must overwrite `X-Forwarded-For`**
with one verified visitor IP on every request. Discard any incoming value from the browser.
For nginx facing visitors directly, set `proxy_set_header X-Forwarded-For $remote_addr;`
in each browser location. Baton groups sign-in limits by IPv4 address or IPv6 `/64`.
See the [proxy examples](signup.md#set-up-https-once). Keep cookies, tokens and form
bodies out of proxy logs.

[Self-service signup](signup.md#open-signup-as-a-host) can configure the seat and issue
a group code. Members choose passwords and never receive an API credential.
To configure the first person with a personal token, use `baton invite alex --as planner --seat-origin https://seat.example.com`.
Use `--browser` for later invitations. Preview either command with `--preview`.

For manual token setup, edit the existing tables if present. A configured human needs
their own bearer token and explicit browser access. If you already have a disabled `[seat]` table, invite the
person without a browser option first, then enable the existing table and add `browser = true`
to their role. Their invitation link is `https://seat.example.com/seat/c/CONVERSATION_ID`
with your origin and the returned ID.

```toml
[roles.operator]
human = true
job_authority = false
browser = true
display_name = "Alex Rivera"

[seat]
enabled = true
origin = "https://seat.example.com"
listen_port = 8767
# timezone = "America/Chicago"
```

Legacy `seat.role` still authorizes that single person alongside any roles with `browser = true`.
To remove browser access, check both settings. A plain human role has no browser access by default.
Restart after editing config, including when removing, rotating or reassigning a token.

Each session is tied to its own role and credential. Baton checks the credential and revocation
state on every request. `baton token revoke operator-laptop` takes effect on the next request without
a restart. `baton seat logout-all` ends every browser session. The session cookie only works on
the seat. The bearer token retains the role's full MCP permissions.

A browser sends a host's cookies to every service on that host name, including other ports. Baton refuses
to share the seat's name with the MCP host or dashboard unless `same_host_trust_accepted = true` explicitly
records that those services are trusted with the human role's authority. A separate host name avoids that
shared-cookie trust decision.

The seat uses Secure, HttpOnly, SameSite=Strict `__Host-` cookies, checks the exact request origin and a
session-bound CSRF token for forms, and rejects ambiguous request framing or duplicate fields. Sessions
default to a one-hour idle limit and a 12-hour absolute limit; the config can set them within the bounds in
the [example config](../baton.example.toml).

### Reading and replying

Opening a conversation or inbox page does not mark messages as seen. **Mark these as seen** acknowledges
only the page displayed, and only if the mailbox position has not changed since it was rendered. Messages
that arrive later remain unread. A message from a conversation the person has left appears as a placeholder
without its text.

The seat receives its own deliveries. Its unread count never blocks a conversation. A reply is sent as
the human role. Each form has a request ID bound to the session and conversation, so submitting the same
form twice stores one copy. Only a current participant can reply. Marking a message seen is not a reply
or an approval.

**Agent inbox** lists the current named agents in the conversation. A fresh post starts on
**Thread only**. For a browser member starting an empty thread with one agent, Baton
preselects that agent. **Reply** on a named agent's message also preselects that agent if still participating.
Change the selection before sending to notify another agent or none. People still receive the post.
A delivery confirmation records an inbox copy. It makes no guarantee about reading or waking.
See [Which conversation messages wake a role](conversations.md#which-conversation-messages-wake-a-role).
