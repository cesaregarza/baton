# Conversation graph

**Which decision still stands, and where did it come from?**

In the [sample thread](../../../integrations/graph-builder/examples/synthetic-thread.json),
post 2 proposes SQLite. Post 4 confirms a single JSON file instead. Both posts
mention SQLite. Only one tells the next agent what to build.

This experiment links decisions and revisions to their source posts. Building the
graph uses model calls. The goal is to save tokens across handoffs by letting
each new agent retrieve one decision without rereading the whole thread.

On a published graph, use `search_graph` to find statements and `read_graph_entries`
to check replacements. Short corrections can slip through. Verify the original posts
and use `read_history` with `tail.read_history_args` when newer posts are available.

## Try it offline

From the repo root, run a scripted MCP read that follows a replacement and checks
the original quote. It needs no model credentials.

```sh
uv run --locked pytest -q tests/test_graph_reader.py -k follows_the_raw_tail
```

[Build a graph](../../../docs/graph-builder.md) · [Publish and read graphs](../../../docs/graph-builder.md#background-worker-and-graph-readers)
