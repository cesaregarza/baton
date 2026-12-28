"use strict";
// What the page knows and where it puts it. Nothing here draws or touches the document.

const MINUTE = 60_000;
const IDLE = 10 * MINUTE; // A quiet stretch longer than this is folded away,
const SEAM = 90; // and takes this many seconds on the reel instead.
const GOLDEN = Math.PI * (3 - Math.sqrt(5));
const STEP = 5.6; // Distance between neighboring posts.
const RIM = 3.4; // Clear water around a colony.
const RING_GAP = 5; // Clear water on each side of the line between two days.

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

  /** Take in a batch. What is already in place stays there. Returns whether the batch held anything new. */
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
    for (const colony of new Set(posts.map(([id]) => this.posts.get(id).colony))) {
      if (colony.x === undefined) this.bed.settle(colony);
      colony.posts.forEach(locate);
    }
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
  const furthest = (from) => Math.max(from.hands, ...from.replies.map(furthest));
  for (let each = post; each.replies.length; line.push(each)) {
    each = each.replies.reduce((a, b) => (furthest(b) > furthest(a) ? b : a));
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
 * Where the colonies settle, in the order they began. Each day starts outside everything from the days before, so
 * the reef has growth rings. Within a day this is front-chain packing: a new circle touches two on the front, the
 * loop of circles that can still be reached from outside.
 */
class Bed {
  constructor() {
    this.rings = [];
    this.size = 0;
  }

  settle(colony) {
    const day = new Date(colony.root.at).toDateString();
    if (day !== this.day) this.startDay(day, colony.root.at);
    if (!this.near) this.settleFirst(colony);
    else this.settleNext(colony);
    this.size = Math.max(this.size, Math.hypot(colony.x, colony.y) + colony.radius);
    this.rings.at(-1).radius = this.size + RING_GAP;
  }

  startDay(day, at) {
    this.day = day;
    this.rings.push({ at, radius: 0 });
    this.near = undefined;
  }

  /** The reef so far is one circle that the first colony of a day touches. The very first has nothing to touch. */
  settleFirst(colony) {
    const core = this.size ? { x: 0, y: 0, radius: this.size + 2 * RING_GAP } : undefined;
    const away = core ? core.radius + colony.radius : 0;
    Object.assign(colony, { x: away * Math.cos(colony.turn), y: away * Math.sin(colony.turn) });
    this.near = link(colony);
    if (core) join(join(this.near, link(core)), this.near);
  }

  settleNext(colony) {
    let { near } = this;
    let far = near.next;
    if (near === far) {
      Object.assign(colony, { x: near.circle.x + near.circle.radius + colony.radius, y: near.circle.y });
    }
    for (let hit = near !== far; hit; ) {
      touchBoth(far.circle, near.circle, colony);
      hit = false;
      const met = firstHit(near, far, colony);
      if (met) {
        hit = true;
        if (met.ahead) far = met.link;
        else near = met.link;
        join(near, far);
      }
    }
    const placed = link(colony);
    join(join(near, placed), far);
    this.near = innermost(placed);
  }
}

const link = (circle) => {
  const made = { circle };
  return join(made, made);
};

/** Put `next` after `link` on the front. Returns `next`. */
function join(link, next) {
  link.next = next;
  next.previous = link;
  return next;
}

/** Move circle `c` so that it touches both `a` and `b`, on the outside of the front. */
function touchBoth(a, b, c) {
  const [dx, dy] = [b.x - a.x, b.y - a.y];
  const apart = dx * dx + dy * dy;
  const toA = (a.radius + c.radius) ** 2;
  const along = (apart + toA - (b.radius + c.radius) ** 2) / (2 * apart);
  const across = Math.sqrt(Math.max(0, toA / apart - along * along));
  c.x = a.x + along * dx + across * dy;
  c.y = a.y + along * dy - across * dx;
}

/** The first circle on the front that `colony` runs into, looking both ways from where it would go. */
function firstHit(near, far, colony) {
  let ahead = far.next;
  let behind = near.previous;
  let [aheadBy, behindBy] = [far.circle.radius, near.circle.radius];
  while (ahead !== behind.next) {
    if (aheadBy <= behindBy) {
      if (overlaps(ahead.circle, colony)) return { link: ahead, ahead: true };
      aheadBy += ahead.circle.radius;
      ahead = ahead.next;
    } else {
      if (overlaps(behind.circle, colony)) return { link: behind, ahead: false };
      behindBy += behind.circle.radius;
      behind = behind.previous;
    }
  }
  return undefined;
}

function overlaps(a, b) {
  return Math.hypot(a.x - b.x, a.y - b.y) < a.radius + b.radius - 1e-6;
}

/** The place on the front closest to the center, where the next circle goes. */
function innermost(front) {
  const far = ({ circle: a, next: { circle: b } }) =>
    Math.hypot(a.x * b.radius + b.x * a.radius, a.y * b.radius + b.y * a.radius) / (a.radius + b.radius);
  let [best, least] = [front, far(front)];
  for (let each = front.next; each !== front; each = each.next) {
    const reach = far(each);
    if (reach < least) [best, least] = [each, reach];
  }
  return best;
}
