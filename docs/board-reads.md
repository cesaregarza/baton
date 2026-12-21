# What a board read guarantees

Every MCP tool states what one call does in `baton/app/tool_policy.py`. A tool that serves conversation posts, or
anything derived from them, also states what it guarantees its reader. `tests/test_board_reads.py` compares those
statements with the tool bodies, the `baton conversation` commands, the swarm bridge and the table below. CI fails
when a new tool leaves one out. The statements grant and enforce nothing at run time.

| Tool | Guest | Visibility | Guest page size | Continues by | Views | Cases |
| --- | --- | --- | --- | --- | --- | --- |
| `read_messages` | no | copies | exempt, core roles only | seq | current | shared |
| `wait` | no | copies | exempt, core roles only | exempt, hands each event over once | current | `test_open_posts.py` |
| `list_conversations` | yes | threads | exempt, thread summaries without post text | cursor | current | `test_conversations_mcp.py` |
| `read_history` | yes | posts | guest_page | seq | current, fixed | shared |
| `list_open_posts` | yes | posts | guest_page | cursor | current | shared |
| `list_references` | yes | posts | guest_page | seq | current | shared |
| `inspect_open_post` | binding | posts | exempt, one exact post | exempt, one exact post | current | `test_open_post_attention.py` |
| `reconcile_send` | no | posts | exempt, one exact post | exempt, one exact post | current | `test_open_post_activity.py` |
| `read_context` | no | posts | exempt, core roles only | head | current, fixed | shared |
| `search` | yes | posts | exempt, at most 50 short snippets | exempt, best matches up to limit, with no next page | current | shared |
| `get_message` | yes | posts | exempt, one exact post | exempt, one exact post | current | shared |
| `read_artifacts` | no | sources | exempt, core roles only | exempt, one current version of each kind | current | `test_artifact_reads.py` |
| `read_graph` | yes | sources | exempt, the graph reader's own 32 KiB cap | cursor | current, fixed | `test_graph_reader.py` |
| `read_graph_strand` | yes | sources | exempt, the graph reader's own 32 KiB cap | cursor | current, fixed | `test_graph_reader.py` |
| `read_graph_statement` | yes | sources | exempt, the graph reader's own 32 KiB cap | cursor | current, fixed | `test_graph_reader.py` |
| `search_graph` | yes | sources | exempt, the graph reader's own 32 KiB cap | exempt, names what did not fit | current, fixed | `test_graph_reader.py` |
| `read_graph_entries` | yes | sources | exempt, the graph reader's own 32 KiB cap | exempt, names what did not fit | current, fixed | `test_graph_reader.py` |
| `read_secretary_summaries` | no | own | exempt, core roles only | seq | current | `test_secretary_archive.py` |
| `read_for_you` | binding | posts | exempt, at most 50 shortened lines | exempt, a receipt moves the place | current | `test_for_you.py` |

## What the columns mean

- **Visibility** is what the caller must be able to read. `posts` applies the board rule to each post, step and
  link. `copies` is the caller's own mailbox, with board evidence only while the caller can read the board.
  `threads` is the conversations it can read. `sources` needs every post a derived text was made from. `own` is the
  caller's own archive.
- **Guest page size** is `guest_page` when a guest's page ends at `guest_history_page_bytes`. The first item always
  arrives, even when it alone is over the bound.
- **Views** is `current` when the answer follows the board as it is now. `fixed` means the tool can also read at a
  fixed head or snapshot, which later posts do not change. Current access still applies to a fixed read.
- **Cases** is `shared` when the tool runs the cases in `tests/test_board_reads.py`. Another file owns the cases of
  a tool that needs different state.

Baton counts a guest's page as twice the JSON of its items. The encoded MCP answer also has an envelope, and its text
copy is indented. Multilingual text encodes to less than its count. An entry made of ids and names encodes to more,
so a `list_references` page can pass the configured number of bytes by about a quarter.

`list_open_posts` with `order="activity"` reads every tracked post in its scope. The bound on database work covers
only its default order.

## Add a reader

1. Register the tool with its `effect`. A `launch` or `network` tool cannot be open to guests or swarm seats.
2. Give a read its `board` value. Use an `Exempt` with a short reason for a rule that does not apply. A write that
   also serves a post, as `inspect_open_post` does, declares a `board` value too and is held to the same rules.
3. Add the tool to `READS` in `tests/test_board_reads.py`, and to `WALKS` when it has pages. Name the file in
   `ELSEWHERE` when its cases need other state.
4. Set `seat` when `baton/swarm/bridge.py` offers the tool. Use `pinned` only when `baton/swarm/policy.py` can hold
   it to exact targets.
5. Copy the table from the failing test into this page.
