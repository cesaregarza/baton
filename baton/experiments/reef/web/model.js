"use strict";
// What the page knows and where it puts it. Nothing here draws or touches the document.

const MINUTE = 60_000;
const IDLE = 10 * MINUTE; // A quiet stretch longer than this is folded away,
const SEAM = 90; // and takes this many seconds on the reel instead.
const GOLDEN = Math.PI * (3 - Math.sqrt(5));
const STEP = 5.6; // Distance between neighboring posts.
const RIM = 3.4; // Clear water around a colony.
const RING_GAP = 5; // Clear water on each side of the line between two days.
const BEARINGS = 12; // How many ways out from the center a new colony tries.
const SQUARE = 30; // Side of the squares by which places are looked up.

/** How many entries of a sorted list are at or below a value. */
function countUpTo(sorted, value) {
  let low = 0;
  let high = sorted.length;
  while (low < high) {
    const middle = (low + high) >> 1;
    if (sorted[middle] <= value) low = middle + 1;
    else high = middle;
  }
  return low;
}

const ascending = (a, b) => a - b;
const median = (sorted) => (sorted.length ? sorted[sorted.length >> 1] : 0);

/** Clock time with the idle stretches folded, in seconds from the first moment. */
class Reel {
  constructor(moments) {
    this.spans = [];
    let span;
    for (const at of moments.toSorted(ascending)) {
      if (span && at - span.to <= IDLE) {
        span.to = at;
        continue;
      }
      const start = span ? span.start + (span.to - span.from) / 1000 + SEAM : 0;
      span = { from: at, to: at, start };
      this.spans.push(span);
    }
    this.starts = this.spans.map((each) => each.start);
    this.froms = this.spans.map((each) => each.from);
  }

  get length() {
    const last = this.spans.at(-1);
    return last ? last.start + (last.to - last.from) / 1000 : 0;
  }

  /** Where a clock time is on the reel. */
  at(ms) {
    const span = this.spans[Math.max(0, countUpTo(this.froms, ms) - 1)];
    return span ? span.start + Math.min(Math.max(ms - span.from, 0), span.to - span.from) / 1000 : 0;
  }

  /** The clock time at a place on the reel. */
  when(seconds) {
    const span = this.spans[Math.max(0, countUpTo(this.starts, seconds) - 1)];
    return span ? Math.min(span.from + (seconds - span.start) * 1000, span.to) : 0;
  }
}

/** Every agent and post so far, with the colonies that replies have grown into. */
class Reef {
  constructor() {
    this.agents = new Map();
    this.posts = new Map();
    this.order = [];
    this.colonies = [];
    this.bed = new Bed();
  }

  /** Take in a batch. What is in place moves only to make room. Returns whether the batch held anything new. */
  add({ agents, visits, posts }) {
    if (!agents.length && !visits.length && !posts.length) return false;
    for (const [id, arrived] of agents) {
      this.agents.set(id, { id, arrived, left: arrived, reads: 0, searches: 0, posts: [] });
    }
    for (const [id, last, reads, searches] of visits) {
      const agent = this.agents.get(id);
      agent.left = Math.max(agent.left, last);
      agent.reads += reads;
      agent.searches += searches;
    }
    for (const [id, at, author, answers] of posts) {
      this.attach({ id, at, agent: this.agents.get(author), parent: this.posts.get(answers), replies: [] });
    }
    this.order.sort((a, b) => a.at - b.at || a.id - b.id);
    const grown = [...new Set(posts.map(([id]) => this.posts.get(id).colony))];
    for (const colony of this.bed.settle(grown)) colony.posts.forEach(locate);
    this.reach = reach(this.colonies);
    this.totals = totals(this);
    return true;
  }

  attach(post) {
    const { agent, parent } = post;
    this.posts.set(post.id, post);
    this.order.push(post);
    post.hands = parent ? parent.hands + !wroteBefore(agent, parent) : 0; // Agents besides the first.
    if (agent) {
      post.before = agent.posts.at(-1);
      agent.posts.push(post);
      agent.left = Math.max(agent.left, post.at);
    }
    if (parent) {
      parent.replies.push(post);
      post.colony = parent.colony;
    } else {
      this.colonies.push((post.colony = new Colony(post)));
    }
    post.colony.grow(post);
  }

  /** The counts as they stood at a clock time. */
  tally(ms) {
    const { arrivals, departures, posts, replies, apart } = this.totals;
    const arrived = countUpTo(arrivals, ms);
    return {
      agents: arrived,
      present: arrived - countUpTo(departures, ms - 1),
      posts: countUpTo(posts, ms),
      replies: countUpTo(replies, ms),
      apart: countUpTo(apart, ms),
    };
  }

  /** How far from the center the reef had grown at a clock time. */
  radius(ms) {
    return this.reach.sizes[countUpTo(this.reach.times, ms) - 1] ?? 0;
  }

  /** The posts that make the best places to start looking. */
  finds() {
    const replies = this.order.filter((post) => post.parent);
    const best = (list, measure) => list.reduce((a, b) => (a && measure(a) >= measure(b) ? a : b), undefined);
    return {
      relay: best(replies, (post) => post.hands),
      colony: best(this.colonies, (colony) => colony.posts.length)?.root,
      wait: best(replies, (post) => post.at - post.parent.at)?.parent,
    };
  }
}

/** Whether an agent wrote this post or one on the way to it. Standing roles have no agent and count as one. */
function wroteBefore(agent, post) {
  for (let each = post; each; each = each.parent) if (each.agent === agent) return true;
  return false;
}

/** Whether the author of an answered post had made its last recorded call before the answering agent signed in. */
function neverMet({ agent, parent }) {
  const author = parent?.agent;
  return Boolean(author && agent && author !== agent && agent.arrived > author.left);
}

function totals(reef) {
  const agents = [...reef.agents.values()];
  const times = (list) => list.map((post) => post.at);
  return {
    arrivals: agents.map((agent) => agent.arrived).sort(ascending),
    departures: agents.map((agent) => agent.left).sort(ascending),
    posts: times(reef.order),
    replies: times(reef.order.filter((post) => post.parent)),
    apart: times(reef.order.filter(neverMet)),
    stay: median(agents.map((agent) => agent.left - agent.arrived).sort(ascending)),
  };
}

function reach(colonies) {
  let size = 0;
  return {
    times: colonies.map((colony) => colony.root.at),
    sizes: colonies.map(({ x, y, radius }) => (size = Math.max(size, Math.hypot(x, y) + radius))),
  };
}

/** The posts from the start of a colony to this one, and on along the replies that went furthest. */
function relay(post) {
  const line = [];
  for (let each = post; each; each = each.parent) line.unshift(each);
  const furthest = new Map(); // The most agents that a relay from each post passes through, found from the end.
  for (const each of post.colony.posts.toReversed()) {
    furthest.set(each, each.replies.reduce((most, reply) => Math.max(most, furthest.get(reply)), each.hands));
  }
  for (let each = post; each.replies.length; line.push(each)) {
    each = each.replies.reduce((a, b) => (furthest.get(b) > furthest.get(a) ? b : a));
  }
  return line;
}

/** A post and everything that grew from it. */
class Colony {
  constructor(root) {
    this.root = root;
    this.posts = [];
    this.open = [seat(0)];
    this.made = 1;
    this.radius = RIM;
    this.turn = scatter(root.id) * 2 * Math.PI;
    this.far = 0; // Distance from the center.
    this.bearings = Array.from({ length: BEARINGS }, (_, way) => this.turn + (way / BEARINGS) * 2 * Math.PI);
  }

  /** Give a post the open seat nearest to the one it answers. That branches like coral and stays round. */
  grow(post) {
    while (this.made < this.posts.length + 9) this.open.push(seat(this.made++));
    const from = post.parent?.seat ?? this.open[0];
    const cost = (each) => Math.hypot(each.x - from.x, each.y - from.y) + 0.35 * each.far;
    post.seat = this.open.reduce((a, b) => (cost(b) < cost(a) ? b : a));
    this.open.splice(this.open.indexOf(post.seat), 1);
    this.posts.push(post);
    this.radius = Math.max(this.radius, post.seat.far + RIM);
  }
}

/** Seats of a sunflower: each is outside the ones before it, and none ever moves. */
function seat(index) {
  const far = STEP * Math.sqrt(index);
  return { x: far * Math.cos(index * GOLDEN), y: far * Math.sin(index * GOLDEN), far };
}

function locate(post) {
  const { x, y, turn } = post.colony;
  post.x = x + post.seat.x * Math.cos(turn) - post.seat.y * Math.sin(turn);
  post.y = y + post.seat.x * Math.sin(turn) + post.seat.y * Math.cos(turn);
}

/** A fixed number from 0 to 1 for an id, so the same reef always looks the same. */
function scatter(id) {
  const wave = Math.sin(id * 12.9898) * 43758.5453;
  return wave - Math.floor(wave);
}

/**
 * Where the colonies settle. Each day has a ring outside everything from the days before. A colony settles as close to
 * the center as it finds room and keeps that bearing for good. When it grows, or one further in does, it moves out along
 * its bearing, only as far as it must.
 */
class Bed {
  constructor() {
    this.rings = [];
  }

  /** Make room for colonies that are new or have grown. Returns these and all that moved for them. */
  settle(grown) {
    const moved = new Set(grown);
    if (!moved.size) return moved;
    const touched = new Set(grown.map((colony) => (colony.ring ??= this.ringFor(colony))));
    const first = this.rings.findIndex((ring) => touched.has(ring));
    let inner = this.rings[first - 1]?.radius;
    for (const ring of this.rings.slice(first)) {
      const taken = new Taken();
      let edge = 0;
      for (const colony of ring.colonies) {
        const least = inner === undefined ? 0 : inner + RING_GAP + colony.radius;
        if (settleOne(colony, Math.max(colony.far, least), taken)) moved.add(colony);
        taken.add(colony);
        edge = Math.max(edge, colony.far + colony.radius);
      }
      ring.colonies.sort((a, b) => a.far - b.far); // Next time, too, whoever is further in goes first.
      ring.radius = inner = edge + RING_GAP;
    }
    return moved;
  }

  ringFor(colony) {
    const { at } = colony.root;
    const day = new Date(at).toDateString();
    let ring = this.rings.find((each) => each.day === day);
    if (!ring) this.rings.push((ring = { day, at, radius: 0, colonies: [] }));
    ring.colonies.push(colony);
    return ring;
  }
}

/** Put a colony at the first free place from `least` outward on any bearing it may take. Returns whether it moved. */
function settleOne(colony, least, taken) {
  let [best, far] = [undefined, Infinity];
  for (const bearing of colony.bearings) {
    const free = taken.freeFrom(least, bearing, colony.radius, far);
    if (free < far) [best, far] = [bearing, free];
  }
  colony.bearings = [best];
  if (far === colony.far && colony.x !== undefined) return false;
  Object.assign(colony, { far, x: far * Math.cos(best), y: far * Math.sin(best) });
  return true;
}

/** The circles already in a ring, listed by the squares they touch, so that a search looks at the nearby ones only. */
class Taken {
  constructor() {
    this.squares = new Map();
  }

  add(circle) {
    for (const square of squaresUnder(circle.x, circle.y, circle.radius)) {
      if (!this.squares.has(square)) this.squares.set(square, []);
      this.squares.get(square).push(circle);
    }
  }

  hit(x, y, radius) {
    for (const square of squaresUnder(x, y, radius)) {
      const met = this.squares.get(square)?.find((each) => {
        return Math.hypot(each.x - x, each.y - y) < each.radius + radius - 1e-6;
      });
      if (met) return met;
    }
    return undefined;
  }

  /** How far out on a bearing a circle touches nothing, from `far` on. The search may stop once it is past `most`. */
  freeFrom(far, bearing, radius, most) {
    const [cos, sin] = [Math.cos(bearing), Math.sin(bearing)];
    while (far < most) {
      const met = this.hit(far * cos, far * sin, radius);
      if (!met) break;
      const aside = met.y * cos - met.x * sin;
      far = met.x * cos + met.y * sin + Math.sqrt((met.radius + radius) ** 2 - aside * aside);
    }
    return far;
  }
}

function* squaresUnder(x, y, radius) {
  const index = (value) => Math.floor(value / SQUARE);
  for (let across = index(x - radius); across <= index(x + radius); across++) {
    for (let down = index(y - radius); down <= index(y + radius); down++) yield across * 1e6 + down;
  }
}
