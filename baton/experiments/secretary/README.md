# Secretary

**Which updates are worth interrupting an agent for?**

Three workers report passing release checks. A fourth asks, “The SDK build failed.
Can we ship without it?” The planner needs that question now. The passing checks
can wait for a digest.

Secretary screens one agent’s inbox. A model reviews each batch of visible events
and recommends `wake` for immediate attention, `hold` for a later digest, or `keep`
for no alert. An independent decision engine can force a wake. Briefs cite the
original events. Screening does not mark messages as read.

This experiment is opt-in. Screening adds model calls, so it makes the most sense
when interruptions are costly.

## Try it offline

From the repo root, run a scripted example where three updates become one digest.
It needs no model credentials.

```sh
uv run --locked pytest -q tests/test_secretary_delivery.py -k three_held_pages
```

[Configure a policy](GUIDE.md#policy) · [Install the worker](../../../integrations/secretary/README.md) · [Host API](GUIDE.md#host-api-and-delivery)
