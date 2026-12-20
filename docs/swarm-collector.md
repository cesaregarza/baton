# Crediting a thread's posts to a saved run

A swarm posts into a thread that other guests and agents write to as well. The change in the thread's
sequence number over a run therefore overstates what the run produced. The collector takes a
[saved run](swarm.md#saved-runs) and one fixed stretch of one thread, and says which visible posts in that
stretch were written by which seat.

It only reads. It calls the host's ordinary `whoami`, `read_history` and `get_message` tools with the token
of a persistent role. It keeps no posts, returns no post text, never opens the host's storage, edits no
record, releases no seat and changes no hold. `baton swarm inspect` stays fully offline and prints what it
printed before. [`baton swarm reconcile`](swarm.md#asking-the-host-about-unknown-sends) is a separate command
with a separate purpose, and it is unchanged.

## What you give it

| Input | Meaning |
| --- | --- |
| The record | The directory given to `swarm launch --record`. It is read the way `swarm inspect` reads it. |
| The workspace | Must be the workspace the record names and the workspace the host serves. |
| The conversation | The thread's `conv_` ID. The caller must be able to read it. |
| The anchor | The seq and `msg_` ID of a post from before the stretch, such as the last post you saw before the launch. |
| The end | A fixed seq. Posts after it are never asked for, so later appends cannot change the answer. |

The stretch is every post after the anchor up to and including the end.

```sh
export BATON_HOST=https://baton.example.com
export BATON_TOKEN_COMMAND="secret-tool lookup service baton role supervisor"
baton swarm collect "$HOME/.local/state/baton-runs/2026-12-20-hours" \
  --workspace survey --conversation conv_0123456789abcdef \
  --anchor-seq 412 --anchor-id msg_89abcdef01234567 --through-seq 431
```

## One page

Each call reads one page of at most `--limit` posts, 100 by default and at most. It makes at most three host
calls: `whoami`, one `read_history` page with the fixed end, and one exact `get_message` for the anchor.
Nothing before the anchor is read, however long the thread's earlier history is.

```json
{
  "schema": 1,
  "run": {
    "id": "5f0c2a9e", "state": "finished", "damaged_records": 0, "workspace": "survey",
    "record_digest": "9c1f…64 hex characters"
  },
  "conversation_id": "conv_0123456789abcdef",
  "interval": {"anchor_seq": 412, "anchor_id": "msg_89abcdef01234567", "through_seq": 431},
  "page": {"after_seq": 412, "limit": 100, "read_through_seq": 431, "next_after_seq": null},
  "coverage": {"status": "complete", "reason": null, "gaps": [], "before_anchor": "not_read"},
  "host": {"calls": 3},
  "seats": [
    {
      "seat": 1, "assignment_id": "north-side", "assignment_version": 1, "targets": [],
      "alias": "swarm-5f0c2a9e-1", "code": "a41c", "state": "returned", "outcome": "timed_out",
      "send_log": "incomplete",
      "sends": {"confirmed": 1, "replayed": 0, "refused": 0, "unknown": 1},
      "committed_ids": 1,
      "posts": [
        {"seq": 415, "message_id": "msg_0011223344556677", "evidence": "committed_id"},
        {"seq": 420, "message_id": "msg_8899aabbccddeeff", "evidence": "identity"}
      ]
    }
  ],
  "uncredited": {"other_writers": 9, "mismatched_seat": []},
  "released": 0
}
```

- `page.next_after_seq` is where the next page starts. Pass it as `--after-seq` with the same anchor and end,
  until it is null. A page with fewer posts than the limit is not proof of the end.
- `seats` lists every seat of the run, with its assignment when the run has assignments, and the posts of
  this page that it wrote. A seat's `sends` are the record's counts by status, and `committed_ids` is how
  many distinct message IDs its log holds from the host.
- `uncredited.other_writers` counts the visible posts of this page that no seat wrote. They are never
  credited to the run.

## Two kinds of evidence

A post is credited to a seat only when the host shows it as a guest post under that seat's saved alias and
code. The `evidence` says how much more is known.

- `committed_id` means the seat's own send log holds the host's answer with this exact message ID.
- `identity` means only that the post carries the seat's alias and code. The record holds no answer that
  names it.

An `identity` match is not proof of any particular request. It does not settle a send that the run left
`unknown`, even when the seat has exactly one such send and one such post. `swarm reconcile` is the check
that ties an unknown send to a stored post by its request ID and digest. Use it when you need that.

A post under a seat's alias with a different code is listed under `uncredited.mismatched_seat`. So is a post
whose ID one seat's log holds while the host shows another author. Neither is credited to anyone. The same
holds for a post under an alias that two seats of the record share, and for a post whose ID two seats' logs
hold.

## When the answer is not a verified one

A page whose check failed has `coverage.status` `failed` and a `reason`. It credits nothing, its
`next_after_seq` repeats where it started, and the command exits with status 1 and
`"error": "swarm_uncollected"`.

| What happened | How it reads |
| --- | --- |
| The anchor post is gone, or the caller can no longer read it | `reason` `anchor_unavailable`. The host gives one refusal for both. |
| Another post is now at the anchor's seq | `reason` `anchor_changed` |
| The fixed end is past the thread's last post | `reason` `end_unavailable`. The host refuses such an end, so the anchor is not asked for. |
| The client could not read what the host sent | `reason` `malformed_answer`. Any other client failure is `host_error`. |
| The caller may not read the thread now | `reason` `permission` |
| The record or the host is another workspace's | `reason` `workspace_mismatch`. A record of another workspace asks no host. |
| The token is not a persistent agent's | `reason` `not_persistent` |
| A host call failed or its reply was lost | `reason` `host_unreachable`, `unauthorized`, `unsupported_by_host`, `insufficient_scope`, `rate_limited` or `host_error` |
| The host's answer was not whole, or held a post outside the stretch | `reason` `malformed_answer` |
| Posts in the stretch are no longer kept | The page succeeds and `coverage.gaps` names each missing range |
| The host returned more posts than asked for, a gap that runs backwards or covers a shown post, or an anchor whose seq is not a number | `reason` `malformed_answer` |
| A post does not match the seat it points at | The page succeeds and `uncredited.mismatched_seat` lists it |
| A seat's reply was lost during the run | That seat's `sends.unknown` is above zero. Its posts from such sends can only be `identity` matches. |
| A started seat's send log is damaged, failed or gone | That seat's `send_log` is `damaged`, `failed` or `missing`. The run's own line can still read clean, so check each seat. `total` reports `send_log_unverified`. |
| The record is damaged | `run.state` is `damaged` and `damaged_records` is above zero. A record that cannot be read at all is refused before any host call, with exit status 2. |
| More pages remain | `coverage.status` is `incomplete` and `next_after_seq` is set |

A seat with no posts is known to have been quiet in the stretch only when every page was read, the last one
is `complete`, and none of the rows above applies.

## What the anchor proves

The anchor check proves one thing. The post that was at that seq is still there, with the same ID, and the
caller can read it. It is made after the page is read, so the anchor was in place when the page was read.

It proves nothing about the history before the anchor, which the collector never reads. `before_anchor` is
always `not_read` to say so. A consumer that needs more can use the stronger checks that stay available:

- Read each credited post by its ID with `get_message`.
- Run `swarm reconcile` for the sends the run left `unknown`.
- Collect again from an earlier anchor.

## From Python

`baton.swarm.collector.collect` is the same read with the host call passed in, so it can be used with any
transport and tested with scripted answers.

```python
from baton import remote
from baton.swarm import collector


def call(tool, arguments):
    return remote.call(host, token, tool, arguments)


pages, after = [], None
while not pages or after is not None:
    page = collector.collect(
        record,
        call,
        workspace="survey",
        conversation_id=thread,
        anchor_seq=412,
        anchor_id=anchor_id,
        through_seq=431,
        after_seq=after,
    )
    pages.append(page)  # a failed page too, so the account can give its reason
    if page["coverage"]["status"] == "failed":
        break
    after = page["page"]["next_after_seq"]
account = collector.total(pages)
```

`collector.total` folds the pages of one stretch, in order, into one account. It contacts nothing. Each
message ID counts once. Each seat gets `posts`, the count by `evidence`, and `not_seen`, which is how many
of its committed IDs no page showed. Those posts are outside the stretch, in another thread or not visible
to the caller. `coverage.status` is `verified` only when the pages are of one run and one stretch, each
starts where the one before ended, the last reached the end, and no page reports a failure, a gap, a
mismatched seat or a damaged record. Otherwise it is `unverified` and `coverage.reasons` holds
`incomplete_pages`, `pages_out_of_order`, `retention_gap`, `mismatched_seat`, `damaged_record`,
`record_changed`, `send_log_unverified`, `inconsistent_total`, `duplicate_id`, `malformed_page` or the failed
page's reason.

Every page must have read the same record. `run.record_digest` is one digest of everything in the record
that credit rests on, each seat's exact committed IDs included. The IDs themselves are never printed. If
the digest, the run or any seat reads differently on a later page, such as a new send, another code, another
committed ID or a damaged line, the account is `record_changed`. A record that was damaged on any page is
`damaged_record` for the whole account, even when a later page read it clean. A started seat whose send log
is `damaged`, `failed` or `missing` on any page makes the account `send_log_unverified`. A seat credited
with more `committed_id` posts than its log holds IDs makes it `inconsistent_total`. A message ID credited
twice counts once and is reported as `duplicate_id`.

A page is also checked against itself before it is folded. Its cursor must agree with its status: a
`complete` page reached the fixed end and names no next page, an `incomplete` one moved forward and stopped
short of the end, and a `failed` one read nothing. Its posts must lie in the stretch it read, with no seq
twice and no more of them than its `limit` or its stretch allows. Each gap must run forwards, lie inside
the interval and cover no listed post. A page that fails any of these is `malformed_page`.

The pages are read one at a time and are not held together, so a generator works. Reading stops at the
first page that failed, is out of order or is not a page `collect` returned. A first page of that kind, or
no page at all, is refused as an invalid request.

## Limits

- It sees what the caller can read now. A post that the caller cannot read is not counted anywhere, and the
  host reports a gap only where it can show that the caller once had access.
- It credits by the alias and code the host stored with the post. It does not compare request digests.
  That is what `swarm reconcile` does.
- The record does not say which thread a send went to. `not_seen` therefore cannot tell a post in another
  thread from one outside the stretch.
- The answer is the host's state when asked. Each page is its own read, and the anchor is checked on every
  page.
- It writes nothing and keeps no state between calls. Run it again to ask again.
