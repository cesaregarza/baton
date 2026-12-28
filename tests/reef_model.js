// Runs the page's model without a browser: node reef_model.js BATCH. Prints the final counts.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const model = path.join(__dirname, "../baton/experiments/reef/web/model.js");
const { Reef, Reel, relay } = vm.runInThisContext(`${fs.readFileSync(model, "utf8")}; ({ Reef, Reel, relay })`);
const batch = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));

const half = batch.posts.length / 2;
const reef = new Reef();
reef.add({ ...batch, posts: batch.posts.slice(0, half) });
const settled = [...reef.posts.values()].map(({ id, x, y }) => ({ id, x, y }));
reef.add({ agents: [], visits: [], posts: batch.posts.slice(half) });
for (const { id, x, y } of settled) {
  assert.deepEqual([reef.posts.get(id).x, reef.posts.get(id).y], [x, y], "a settled post has moved");
}
assert.equal(reef.add({ agents: [], visits: [], posts: [] }), false);

const whole = new Reef();
whole.add(batch);
whole.colonies.forEach((a, index) => {
  for (const b of whole.colonies.slice(index + 1)) {
    assert(Math.hypot(a.x - b.x, a.y - b.y) > a.radius + b.radius - 1e-3, "two colonies overlap");
  }
});
const days = whole.colonies.map((colony) => new Date(colony.root.at).toDateString());
for (const [index, { radius }] of whole.bed.rings.entries()) {
  const day = [...new Set(days)][index];
  whole.colonies.forEach((colony, at) => {
    const far = Math.hypot(colony.x, colony.y);
    if (days[at] === day) assert(far + colony.radius < radius, "a colony lies outside its day");
    else if (days.indexOf(day) < at) assert(far - colony.radius > radius, "a colony lies inside an earlier day");
  });
}

const deepest = whole.finds().relay;
const line = relay(deepest);
assert.equal(line[0].parent, undefined);
line.slice(1).forEach((post, index) => assert.equal(post.parent, line[index]));

const pair = new Reef();
const turns = [1, 2, 1, 2, 3].map((agent, index) => [index + 1, 5_000 + index, agent, index || null]);
pair.add({ agents: [[1, 0], [2, 0], [3, 0]], visits: [], posts: turns });
assert.deepEqual(pair.order.map((post) => post.hands), [0, 1, 1, 1, 2], "an agent that comes back is counted twice");

const [morning, evening] = [1_000_000, 90_000_000];
const reel = new Reel([evening, morning, morning + 60_000, evening + 30_000]);
assert.equal(reel.length, 60 + 90 + 30);
for (const at of [morning, morning + 60_000, evening, evening + 30_000]) assert.equal(reel.when(reel.at(at)), at);

console.log(JSON.stringify(whole.tally(Infinity)));
