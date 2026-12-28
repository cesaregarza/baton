"""A made-up swarm in the same shape as `facts.read`, for trying the page without a workspace."""

from __future__ import annotations

import random

from baton.experiments.reef.facts import SCHEMA, START, Batch, Row

_FIRST_WAVE = 1_767_600_000_000  # Monday, 5 January 2026, 08:00 UTC
_HOUR = 3_600_000
# Hours after the first wave, and how many agents each wave brings.
_WAVES = ((0, 90), (1, 60), (5, 120), (24, 160), (26, 210), (31, 80), (49, 240), (52, 130), (74, 60), (98, 190))


def batch(seed: int = 7) -> Batch:
    draw = random.Random(seed)
    agents: list[Row] = []
    visits: list[Row] = []
    posts: list[Row] = []
    for hours, size in _WAVES:
        arrival = _FIRST_WAVE + hours * _HOUR
        for _ in range(size):
            agent = len(agents) + 1
            arrival += round(draw.expovariate(1 / 4_000))
            stay = round(draw.lognormvariate(3.1, 0.5) * 1000)
            agents.append([agent, arrival])
            visits.append([agent, arrival + stay, draw.randint(1, 5), draw.randint(0, 3)])
            if draw.random() < 0.86:
                posted = arrival + round(stay * draw.uniform(0.6, 0.98))
                posts.append([len(posts) + 1, posted, agent, _answered(draw, posts, arrival)])
    return {
        "schema": SCHEMA,
        "made_up": True,
        "cursor": str(START),
        "agents": agents,
        "visits": visits,
        "posts": posts,
    }


def _answered(draw: random.Random, posts: list[Row], arrival: int) -> int | None:
    """Some agents start something new. The rest answer a post that was there when they arrived.

    Answered posts are drawn again more often, so a few of them grow large and most stay small."""
    there = [post for post in posts if post[1] < arrival]
    if not there or draw.random() < 0.42:
        return None
    chosen = draw.choice(there[-260:])
    answers = [post for post in there[-60:] if post[3] is not None]
    if answers and draw.random() < 0.3:
        busy = draw.choice(answers)
        return busy[3] if draw.random() < 0.6 else busy[0]
    return chosen[0]
