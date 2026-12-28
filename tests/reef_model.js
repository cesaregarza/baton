// Runs the page's model without a browser: node reef_model.js BATCH. Prints the final counts.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const model = path.join(__dirname, "../baton/experiments/reef/web/model.js");
const { Reef, Reel, relay } = vm.runInThisContext(`${fs.readFileSync(model, "utf8")}; ({ Reef, Reel, relay })`);
const batch = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));

const whole = new Reef();
whole.add(batch);
assertApart(whole);
assert.equal(whole.add({ agents: [], visits: [], posts: [] }), false);

// A page that follows a swarm gets it in small pieces, and most colonies start with one post.
const followed = new Reef();
for (let next = 0; next < batch.posts.length; next += 3) {
  const before = followed.colonies.map(({ x, y, far }) => ({ x, y, far }));
  followed.add({ ...(next ? { agents: [], visits: [] } : batch), posts: batch.posts.slice(next, next + 3) });
  before.forEach(({ x, y, far }, index) => {
    const colony = followed.colonies[index];
    assert(colony.far >= far && Math.abs(x * colony.y - y * colony.x) < 1e-3, "a colony has left its bearing");
  });
  if (next % 150 === 0) assertApart(followed);
}
assertApart(followed);
assert.deepEqual(followed.tally(Infinity), whole.tally(Infinity));

/** No colony touches another, and each lies in the ring of its day. */
function assertApart({ colonies, bed }) {
  colonies.forEach((a, index) => {
    for (const b of colonies.slice(index + 1)) {
      assert(Math.hypot(a.x - b.x, a.y - b.y) > a.radius + b.radius - 1e-3, "two colonies overlap");
    }
  });
  const days = [...new Set(colonies.map(dayOf))];
  assert.equal(bed.rings.length, days.length);
  for (const colony of colonies) {
    const day = days.indexOf(dayOf(colony));
    const far = Math.hypot(colony.x, colony.y);
    assert(far + colony.radius < bed.rings[day].radius, "a colony lies outside its day");
    if (day) assert(far - colony.radius > bed.rings[day - 1].radius, "a colony lies inside an earlier day");
  }
}

function dayOf(colony) {
  return new Date(colony.root.at).toDateString();
}

const deepest = whole.finds().relay;
const line = relay(deepest);
assert.equal(line[0].parent, undefined);
line.slice(1).forEach((post, index) => assert.equal(post.parent, line[index]));

const deep = new Reef();
const chain = Array.from({ length: 12_000 }, (_, index) => [index + 1, 5_000 + index, null, index || null]);
deep.add({ agents: [], visits: [], posts: [...chain, [12_001, 20_000, null, 1]] }); // The start has two answers.
assert.equal(relay(deep.order[0]).length, chain.length, "a thread may be deeper than calls can nest");

const pair = new Reef();
const turns = [1, 2, 1, 2, 3].map((agent, index) => [index + 1, 5_000 + index, agent, index || null]);
pair.add({ agents: [[1, 0], [2, 0], [3, 0]], visits: [], posts: turns });
assert.deepEqual(pair.order.map((post) => post.hands), [0, 1, 1, 1, 2], "an agent that comes back is counted twice");

const [morning, evening] = [1_000_000, 90_000_000];
const reel = new Reel([evening, morning, morning + 60_000, evening + 30_000]);
assert.equal(reel.length, 60 + 90 + 30);
for (const at of [morning, morning + 60_000, evening, evening + 30_000]) assert.equal(reel.when(reel.at(at)), at);

console.log(JSON.stringify(whole.tally(Infinity)));
