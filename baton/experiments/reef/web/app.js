"use strict";
// The page: what is shown, at which moment, from where. Drawing the reef itself is in scene.js.

const ASK_EVERY = 2000; // Milliseconds between two looks for something new.
const RECENT = 2 * MINUTE; // How far back the status line looks for agents at work.
const EFFECT = 0.7; // Seconds on screen that a passing effect lasts.
const CATCH_UP = 2.5; // Seconds on screen in which news play out.
const BAR = 4;
const MOST_REPLIES = 100; // How many replies the panel lists beside the relay.
const MOST_TEXTS = 300; // How many posts' text the server gives at once.

const $ = (id) => document.getElementById(id);
const styles = getComputedStyle(document.documentElement);
const color = (name) => styles.getPropertyValue(`--${name}`).trim();
const channels = (name) => [1, 3, 5].map((at) => parseInt(color(name).slice(at, at + 2), 16) / 255);
const INK = Object.fromEntries(["ink", "quiet", "line", "deep", "foam", "hand-3"].map((name) => [name, color(name)]));
const HANDS = [1, 2, 3, 4, 5].map((hand) => `hand-${hand}`);
const FONT = `13px ${getComputedStyle(document.body).fontFamily}`;
const calm = matchMedia("(prefers-reduced-motion: reduce)");

const saved = $("saved");
const packed = $("words");
const reef = new Reef();
let scene; // Missing until its shaders are compiled, and for good where they cannot be.
let raised = false; // Whether that is settled.
let reel = new Reel([]);
let cursor; // Where the next question goes on from.
let loaded = false; // Whether a first batch is in.
let madeUp = false;
let trouble = ""; // Why no news comes in, for as long as none does.
let broken = false; // Whether news came in that the page failed on.
const view = {
  now: 0, // Seconds on the reel.
  pace: 0, // Reel seconds in one second on screen, while playing.
  playing: false,
  live: true, // Whether the page goes along with the newest activity.
  wake: 1,
  camera: undefined, // The middle of the stage in the world, and page pixels for one world unit.
  aim: undefined, // Where the camera is going. Without one, it keeps the whole reef in view.
  post: undefined,
  hover: undefined,
};

// Words

const count = (number) => number.toLocaleString("en-US");
const plural = (number, word, many = `${word}s`) => `${count(number)} ${number === 1 ? word : many}`;
const date = (options) => new Intl.DateTimeFormat("en-US", options);
const DAY = date({ month: "short", day: "numeric" });
const MOMENT = date({ month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });

function lasting(ms) {
  const seconds = Math.round(ms / 1000);
  const minutes = Math.round(seconds / 60);
  const hours = Math.round(minutes / 60);
  let words = `${Math.floor(hours / 24)} d ${hours % 24} h`;
  if (seconds < 100) words = `${seconds} s`;
  else if (minutes < 100) words = `${minutes} min`;
  else if (hours < 48) words = `${hours} h`;
  return words.replaceAll(" ", "\u00a0");
}

function finding({ posts, replies, apart }) {
  if (!posts) return "Nobody has posted yet";
  if (!replies) return `${plural(posts, "post")}, none answered yet`;
  return `${count(apart)} of ${plural(replies, "reply", "replies")} answered an agent that had already left`;
}

/** The typical stay comes from the whole record, so it is left out while an earlier moment is shown. */
function about({ agents, posts }) {
  const gone = view.live && posts && agents > 1 ? `, and half were gone within ${lasting(reef.totals.stay)}` : "";
  const came = agents ? `${plural(agents, "agent")} signed in${gone}. ` : "";
  const kept = posts ? `${plural(posts, "post")} stayed for others to build on.` : "";
  return `${madeUp ? "A made-up swarm: " : ""}${came}${kept}`;
}

// The moment shown

const end = () => reel.length + 3 * view.wake;
const clock = () => reel.when(Math.min(view.now, reel.length));

function moments() {
  const agents = [...reef.agents.values()];
  return [...agents.flatMap((agent) => [agent.arrived, agent.left]), ...reef.order.map((post) => post.at)];
}

function takeIn(batch) {
  const before = reel.length;
  const news = loaded;
  const { post } = view;
  const { colony } = post ?? {};
  const [x, y] = [colony?.x, colony?.y];
  ({ cursor, made_up: madeUp = false } = batch);
  loaded = true;
  if (!reef.add(batch)) return;
  reel = new Reel(moments());
  scene?.load(reef, reel);
  bars.stale = true;
  if (colony) keepInView(colony.x - x, colony.y - y);
  if (view.live && news) {
    view.now = Math.min(view.now, before);
    play((reel.length - view.now) / CATCH_UP);
  }
  if (post) renewPanel(post);
  else showStart();
  wakeUp();
}

function play(pace) {
  Object.assign(view, { playing: true, pace: Math.max(pace, 1) });
  wakeUp();
}

function pause() {
  view.playing = false;
  wakeUp();
}

function goTo(seconds) {
  view.playing = false;
  view.wake = Math.max(1, reel.length / 250);
  view.now = Math.min(Math.max(seconds, 0), end());
  view.live = view.now >= reel.length;
  wakeUp();
}

function chosenPace() {
  const speed = $("speed").value;
  return speed === "all" ? reel.length / 60 : Number(speed);
}

function togglePlay() {
  if (view.playing) return pause();
  if (view.now >= reel.length) view.now = 0;
  view.live = false;
  play(chosenPace());
}

// The camera

const stage = () => $("marks").getBoundingClientRect();

function wholeReef({ width, height }) {
  const radius = Math.max(reef.radius(clock()) * 1.05 + 14, 70);
  return { x: 0, y: 0, scale: Math.min(width, height) / 2 / radius };
}

function moveCamera(size, seconds) {
  const aim = view.aim ?? wholeReef(size);
  view.camera ??= { ...aim };
  const share = calm.matches ? 1 : 1 - Math.exp(-4 * seconds);
  let rest = 0;
  for (const part of ["x", "y", "scale"]) {
    const change = aim[part] - view.camera[part];
    view.camera[part] += change * share;
    rest = Math.max(rest, Math.abs(change) / (part === "scale" ? aim.scale / 500 : 1 / aim.scale));
  }
  return rest > 0.5;
}

function aimAt(aim) {
  view.aim = aim;
  $("whole").hidden = !aim;
  $("marks").classList.toggle("near", Boolean(aim));
  wakeUp();
}

/** Go along with a selected colony that had to move. */
function keepInView(dx, dy) {
  for (const each of [view.camera, view.aim]) {
    each.x += dx;
    each.y += dy;
  }
}

/** Zoom by a factor and keep one point of the stage in place. */
function zoom(factor, x, y, atOnce) {
  const { width, height } = stage();
  const from = { ...(view.aim ?? view.camera) };
  const scale = Math.min(Math.max(from.scale * factor, wholeReef({ width, height }).scale * 0.8), 14);
  const keep = 1 / from.scale - 1 / scale;
  const aim = { x: from.x + (x - width / 2) * keep, y: from.y + (y - height / 2) * keep, scale };
  if (atOnce) view.camera = { ...aim };
  aimAt(aim);
}

function pan(dx, dy) {
  const { x, y, scale } = view.aim ?? view.camera;
  view.camera = { x: x - dx / scale, y: y - dy / scale, scale };
  aimAt({ ...view.camera });
}

const onStage = ({ x, y }, { width, height }) => [
  (x - view.camera.x) * view.camera.scale + width / 2,
  (y - view.camera.y) * view.camera.scale + height / 2,
];

function postNear(x, y) {
  const size = stage();
  const ms = clock();
  let [nearest, least] = [undefined, 24];
  for (const post of reef.order) {
    if (post.at > ms) break;
    const [across, down] = onStage(post, size);
    const far = Math.hypot(across - x, down - y);
    if (far < least) [nearest, least] = [post, far];
  }
  return nearest;
}

// One frame

let asked = 0;
let before = 0;
function wakeUp() {
  asked ||= requestAnimationFrame(frame);
}

function frame(at) {
  asked = 0;
  if (!reef.order.length && !reef.agents.size) {
    if (loaded) write($("finding"), finding({ posts: 0 }));
    write($("status"), trouble);
    return;
  }
  const seconds = before ? Math.min((at - before) / 1000, 0.1) : 0;
  if (view.playing) {
    view.now += view.pace * seconds;
    if (view.now >= end()) Object.assign(view, { now: end(), playing: false, live: true });
    view.wake = view.pace * EFFECT;
  }
  const size = stage();
  const moving = moveCamera(size, seconds);
  const dpr = Math.min(devicePixelRatio, 2);
  const colony = view.post?.colony;
  const shown = { now: view.now, wake: view.wake, camera: view.camera, colony, width: size.width, height: size.height, dpr };
  scene?.draw(shown);
  drawMarks(size, dpr);
  drawTime(dpr);
  describe();
  before = raised && (view.playing || moving) ? at : 0; // Nothing moves before it can be seen.
  if (before) wakeUp();
}

function pen(canvas, { width, height }, dpr) {
  const [across, down] = [Math.round(width * dpr), Math.round(height * dpr)];
  if (canvas.width !== across || canvas.height !== down) Object.assign(canvas, { width: across, height: down });
  const ink = canvas.getContext("2d");
  ink.setTransform(dpr, 0, 0, dpr, 0, 0);
  ink.clearRect(0, 0, width, height);
  ink.font = FONT;
  return ink;
}

function describe() {
  const ms = clock();
  const tally = reef.tally(ms);
  write($("finding"), finding(tally));
  write($("about"), about(tally));
  write($("clock"), MOMENT.format(ms));
  write($("play"), view.playing ? "Pause" : "Play");
  $("latest").setAttribute("aria-pressed", view.live);
  $("time").setAttribute("aria-valuemax", Math.round(reel.length));
  $("time").setAttribute("aria-valuenow", Math.round(Math.min(view.now, reel.length)));
  $("time").setAttribute("aria-valuetext", `${MOMENT.format(ms)}, ${plural(tally.posts, "post")}`);
  write($("status"), trouble || whoIsHere(tally));
}

function whoIsHere({ present }) {
  if (!view.live) return `${plural(present, "agent")} on the board at this moment`;
  const newest = reef.totals.departures.at(-1);
  if (saved) return `Saved copy, up to ${MOMENT.format(newest)}`;
  const recent = reef.totals.departures.length - countUpTo(reef.totals.departures, Date.now() - RECENT);
  return recent ? `${plural(recent, "agent")} in the last ${lasting(RECENT)}` : `Quiet since ${MOMENT.format(newest)}`;
}

function write(element, text) {
  if (element.textContent !== text) element.textContent = text;
}

// Rings, names and the selection, over the reef

function drawMarks(size, dpr) {
  const ink = pen($("marks"), size, dpr);
  const [x, y] = onStage({ x: 0, y: 0 }, size);
  const { rings } = reef.bed;
  const over = (index) => (rings[index + 1] ?? reef.order.at(-1)).at; // A day's ring closes when the next one begins.
  const shown = rings.filter((_, index) => over(index) <= clock());
  ink.strokeStyle = INK.line;
  for (const { radius } of shown) {
    ink.beginPath();
    ink.arc(x, y, radius * view.camera.scale, 0, 2 * Math.PI);
    ink.stroke();
  }
  if (view.post) drawRelay(ink, size);
  else nameRings(ink, shown, x, y);
  if (view.hover) circle(ink, view.hover, size, INK.foam);
}

/** Each ring carries its day. A name that would touch another moves on around its ring. */
function nameRings(ink, rings, x, y) {
  const taken = [];
  ink.textAlign = "center";
  ink.textBaseline = "middle";
  ink.lineWidth = 5;
  ink.lineJoin = "round";
  for (const { at, radius } of rings.toReversed()) {
    const far = radius * view.camera.scale;
    for (let angle = -1.57; angle < 1.4; angle += 0.09) {
      const [across, down] = [x + far * Math.cos(angle), y + far * Math.sin(angle)];
      if (taken.some(([a, b]) => Math.abs(a - across) < 52 && Math.abs(b - down) < 18)) continue;
      taken.push([across, down]);
      ink.strokeStyle = INK.deep;
      ink.strokeText(DAY.format(at), across, down);
      ink.fillStyle = INK.quiet;
      ink.fillText(DAY.format(at), across, down);
      break;
    }
  }
  ink.lineWidth = 1;
}

function drawRelay(ink, size) {
  const line = panel.relay.filter((post) => post.at <= clock());
  ink.strokeStyle = INK.foam;
  ink.lineWidth = 1.5;
  ink.setLineDash([2, 4]);
  ink.beginPath();
  for (const post of line) ink.lineTo(...onStage(post, size));
  ink.stroke();
  ink.setLineDash([]);
  circle(ink, view.post, size, INK.foam);
}

function circle(ink, post, size, stroke) {
  ink.beginPath();
  ink.arc(...onStage(post, size), Math.max(4.6 * view.camera.scale, 7), 0, 2 * Math.PI);
  ink.strokeStyle = stroke;
  ink.lineWidth = 2;
  ink.stroke();
}

// The timeline: posts above the line, arrivals below, on one scale

const bars = { stale: true, width: 0, posts: [], agents: [], top: 1, days: [] };

function countBars(width) {
  const slots = Math.max(1, Math.floor(width / BAR));
  const slot = (ms) => Math.min(slots - 1, Math.floor((reel.at(ms) / (reel.length || 1)) * slots));
  const tallied = (times) => {
    const into = new Uint32Array(slots);
    for (const ms of times) into[slot(ms)]++;
    return into;
  };
  const { posts, arrivals } = reef.totals;
  const days = new Map();
  for (const ms of moments().sort(ascending)) {
    const day = new Date(ms).toDateString();
    if (!days.has(day)) days.set(day, ms);
  }
  Object.assign(bars, { stale: false, width, posts: tallied(posts), agents: tallied(arrivals), days: [...days.values()] });
  bars.top = Math.max(1, ...bars.posts, ...bars.agents);
}

function drawTime(dpr) {
  const canvas = $("time");
  const size = canvas.getBoundingClientRect();
  if (bars.stale || bars.width !== size.width) countBars(size.width);
  const ink = pen(canvas, size, dpr);
  const middle = 38;
  const head = (Math.min(view.now, reel.length) / (reel.length || 1)) * size.width;
  bars.posts.forEach((posts, slot) => {
    const x = slot * BAR;
    ink.globalAlpha = x <= head ? 1 : 0.3;
    const up = (posts / bars.top) * 36;
    const down = (bars.agents[slot] / bars.top) * 36;
    ink.fillStyle = INK["hand-3"];
    if (posts) ink.fillRect(x, middle - Math.max(up, 1), BAR - 1, Math.max(up, 1));
    ink.fillStyle = INK.foam;
    if (down) ink.fillRect(x, middle + 1, BAR - 1, Math.max(down, 1));
  });
  ink.globalAlpha = 1;
  nameDays(ink, size.width);
  ink.fillStyle = INK.ink;
  ink.fillRect(Math.min(Math.max(head - 1, 0), size.width - 2), 0, 2, 76);
}

function nameDays(ink, width) {
  let free = 0;
  for (const ms of bars.days) {
    const x = (reel.at(ms) / (reel.length || 1)) * width;
    ink.fillStyle = INK.line;
    ink.fillRect(x, 0, 1, 76);
    const name = DAY.format(ms);
    const wide = ink.measureText(name).width;
    if (x < free || x + wide > width) continue;
    ink.fillStyle = INK.quiet;
    ink.fillText(name, x, 89);
    free = x + wide + 12;
  }
}

// The panel

function make(tag, properties = {}, ...children) {
  const element = Object.assign(document.createElement(tag), properties);
  element.append(...children.filter(Boolean));
  return element;
}

function row(post, title, note, current) {
  const button = make("button", { className: "row", onclick: () => select(post) }, make("i"), title, make("small"));
  if (current) button.setAttribute("aria-current", "true");
  annotate(button, post, note);
  return button;
}

function annotate(button, post, note) {
  const answered = post.hands || post.replies.length;
  button.querySelector("i").style.background = color(answered ? HANDS[Math.min(post.hands, 4)] : "sand");
  write(button.querySelector("small"), note);
}

function showStart() {
  const { relay: far, colony, wait } = reef.finds();
  const rows = [];
  if (far) rows.push(row(far, "Longest relay", `passed through ${plural(far.hands + 1, "agent")}`));
  if (far) rows.push(row(colony, "Largest colony", `${plural(colony.colony.posts.length, "post")} from one start`));
  if (wait) rows.push(row(wait, "Longest wait", `answered again after ${lasting(longestWait(wait))}`));
  $("detail").replaceChildren(
    make("h3", {}, rows.length ? "Places to start" : ""),
    make("p", {}, rows.length ? "Select any mark on the reef, or one of these." : ""),
    make("ul", {}, ...rows.map((each) => make("li", {}, each))),
    method,
  );
}

const METHOD =
  "An agent has left after its last recorded call. A reply counts here if its author signed in after that. Calls " +
  "made without a binding token name no agent and are not counted. Color counts the different agents that wrote on " +
  "the way to a post. Each ring is a day, with the first at the center. On the timeline, idle stretches over 10 " +
  "minutes are folded.";
// One element for good, so that news doesn't close it.
const method = make("details", {}, make("summary", {}, "How this is counted"), make("p", {}, METHOD));

const longestWait = (post) => Math.max(...post.replies.map((reply) => reply.at - post.at));

function select(post) {
  view.post = post;
  document.body.classList.toggle("chosen", Boolean(post));
  if (!post) {
    showStart();
    return aimAt(undefined);
  }
  if (post.at > clock()) goTo(Infinity);
  const { width, height } = stage();
  const { x, y, radius } = post.colony;
  aimAt({ x, y, scale: Math.min(Math.min(width, height) / 2 / (radius + 12), 9) });
  showPost(post);
}

let panel; // The parts of the panel that news can change.

function showPost(post) {
  panel = { title: make("h2"), facts: make("p"), line: make("h3"), steps: make("ol") };
  Object.assign(panel, { rest: make("h3"), others: make("ol") });
  $("detail").replaceChildren(
    ...[panel.title, panel.facts, make("p", {}, silence()), box(post)],
    ...[panel.line, panel.steps, panel.rest, panel.others],
    make("button", { onclick: () => select(undefined) }, "Close"),
  );
  $("detail").scrollTop = 0;
  renewPanel(post);
}

/**
 * Bring the panel up to date and leave alone what somebody may be reading there. So its lists only grow at the end, and
 * its relay goes on from where it was, even if another branch has become longer since the post was selected.
 */
function renewPanel(post) {
  const line = relay(panel.relay?.at(-1) ?? post);
  panel.relay = line;
  const inLine = new Set(line);
  const others = post.replies.filter((reply) => !inLine.has(reply));
  const listed = others.slice(0, MOST_REPLIES);
  const more = others.length > listed.length ? `, the first ${listed.length} of ${count(others.length)}` : "";
  write(panel.title, headline(post));
  write(panel.facts, background(post));
  const relayed = `The relay through this post, ${plural(line.length, "post")} long`;
  write(panel.line, line.length > 1 ? relayed : "Its colony");
  const step = (each) => [
    each.parent && make("small", {}, `${lasting(each.at - each.parent.at)} later`),
    row(each, MOMENT.format(each.at), "", each === post),
    each !== post && box(each),
  ];
  extend(panel.steps, line, step, stay);
  write(panel.rest, others.length ? `Other replies to this post${more}` : "");
  const reply = (each) => [row(each, MOMENT.format(each.at), ""), box(each)];
  extend(panel.others, listed, reply, (each) => `${lasting(each.at - post.at)} later`);
  quote();
}

function stay({ agent }) {
  return agent ? `on the board for ${lasting(agent.left - agent.arrived)}` : "by a standing role";
}

/** Add the posts that a list does not show yet, and bring the notes of all of them up to date. */
function extend(list, posts, parts, note) {
  list.append(...posts.slice(list.children.length).map((post) => make("li", {}, ...parts(post))));
  const rows = list.querySelectorAll(".row");
  posts.forEach((post, index) => annotate(rows[index], post, note(post)));
}

/** Room for what a post says, hidden until that is known. */
const box = (post) => make("div", { className: "words", hidden: true, tabIndex: 0, post });

// Standing roles have no agent, so an answer to one always counts.
const answersByOthers = (post) => post.replies.filter((reply) => !post.agent || reply.agent !== post.agent);

function headline(post) {
  const others = answersByOthers(post);
  if (!others.length && post.hands) return `Passed through ${post.hands + 1} agents, and unanswered since`;
  if (!others.length) return "Nobody has answered this post";
  const after = others.at(-1).at - (post.agent?.left ?? Infinity);
  return after > 0 ? `Still answered ${lasting(after)} after its author left` : "Answered while its author was there";
}

function background(post) {
  const others = answersByOthers(post);
  const replies = others.length
    ? `${plural(others.length, "reply", "replies")}, the first after ${lasting(others[0].at - post.at)}.`
    : "";
  if (!post.agent) return `Written by a standing role. ${replies}`;
  const { reads, searches } = post.agent;
  return `Its author had ${plural(reads, "recorded read")} and ${plural(searches, "search", "searches")}. ${replies}`;
}

/** Why the panel shows no text, where it cannot. */
function silence() {
  if (madeUp) return "This swarm is made up, so its posts have no text.";
  return saved && !packed ? "This copy was saved without what posts say." : "";
}

/** Fill the boxes that are still empty. A page that cannot tell what a post says leaves its box hidden. */
async function quote() {
  const first = [...$("detail").querySelectorAll(".words")].slice(0, MOST_TEXTS);
  const empty = first.filter((each) => each.hidden);
  if (!empty.length) return;
  const said = await words(empty.map((each) => each.post.id));
  for (const each of empty) {
    if (!said[each.post.id] || !each.hidden) continue;
    const { text, author, seq, conversation } = said[each.post.id];
    each.append(make("small", {}, `${author}, #${seq} in ${conversation}`), text);
    each.hidden = false;
  }
}

let unpacked;

/** The operator's own page asks for the text of these posts. A saved copy has all of the text or none. */
async function words(ids) {
  if (packed) return (unpacked ??= unpack(packed.textContent));
  if (saved || madeUp) return {};
  const answer = await fetch(`words.json?posts=${ids}`).catch(() => undefined);
  return answer?.ok ? answer.json() : {};
}

function unpack(base64) {
  const bytes = Uint8Array.from(atob(base64), (each) => each.charCodeAt(0));
  return new Response(new Blob([bytes]).stream().pipeThrough(new DecompressionStream("gzip"))).json();
}

// Hands on the reef and the timeline

const fingers = new Map();
let dragged = 0;

function place({ clientX, clientY }) {
  const { left, top } = stage();
  return [clientX - left, clientY - top];
}

function press(event) {
  $("marks").setPointerCapture(event.pointerId);
  fingers.set(event.pointerId, place(event));
  if (fingers.size === 1) dragged = 0;
}

function move(event) {
  const [x, y] = place(event);
  const from = fingers.get(event.pointerId);
  if (!from) return point(x, y);
  const [dx, dy] = [x - from[0], y - from[1]];
  dragged += Math.hypot(dx, dy);
  if (fingers.size === 2) {
    const [other] = [...fingers].filter(([id]) => id !== event.pointerId).map(([, at]) => at);
    const spread = (at) => Math.max(Math.hypot(at[0] - other[0], at[1] - other[1]), 1);
    zoom(spread([x, y]) / spread(from), (x + other[0]) / 2, (y + other[1]) / 2, true);
  } else if (dragged > 5 && (view.aim || event.pointerType === "mouse")) {
    pan(dx, dy);
  }
  fingers.set(event.pointerId, [x, y]);
  point();
}

function release(event) {
  if (!fingers.delete(event.pointerId) || event.type === "pointercancel" || dragged > 5) return;
  const post = postNear(...place(event));
  if (post || view.post) select(post);
}

function point(x, y) {
  const post = x === undefined ? undefined : postNear(x, y);
  $("marks").classList.toggle("over", Boolean(post));
  if (post === view.hover) return;
  view.hover = post;
  const tip = $("tip");
  tip.hidden = !post;
  if (post) {
    write(tip, `${MOMENT.format(post.at)}, ${plural(post.replies.length, "reply", "replies")}`);
    const size = stage();
    const [across, down] = onStage(post, size);
    tip.style.left = `${Math.min(across + 14, size.width - 230)}px`;
    tip.style.top = `${Math.min(down + 14, size.height - 40)}px`;
  }
  wakeUp();
}

function walk(event) {
  const { post } = view;
  const next = { ArrowLeft: post?.parent, ArrowRight: post?.replies[0], Escape: undefined };
  if (!(event.key in next)) return;
  event.preventDefault();
  if (event.key === "Escape" || next[event.key]) select(next[event.key]);
}

function scrub(event) {
  if (event.type === "pointerdown") $("time").setPointerCapture(event.pointerId);
  else if (!$("time").hasPointerCapture(event.pointerId)) return;
  const { left, width } = $("time").getBoundingClientRect();
  const share = (event.clientX - left) / width;
  goTo(share >= 0.998 ? Infinity : share * reel.length);
}

function step(event) {
  const now = Math.min(view.now, reel.length);
  const by = (share) => now + share * reel.length;
  const targets = {
    ...{ ArrowLeft: by(-0.01), ArrowRight: by(0.01), PageDown: by(-0.1), PageUp: by(0.1) },
    ...{ Home: 0, End: Infinity },
  };
  if (!(event.key in targets)) return;
  event.preventDefault();
  goTo(targets[event.key]);
}

function listen() {
  const marks = $("marks");
  marks.addEventListener("pointerdown", press);
  marks.addEventListener("pointermove", move);
  marks.addEventListener("pointerup", release);
  marks.addEventListener("pointercancel", release);
  marks.addEventListener("pointerleave", () => point());
  marks.addEventListener("keydown", walk);
  marks.addEventListener(
    "wheel",
    (event) => {
      event.preventDefault();
      zoom(Math.exp(-event.deltaY * 0.0016), ...place(event), true);
    },
    { passive: false },
  );
  const middle = () => [stage().width / 2, stage().height / 2];
  $("closer").onclick = () => zoom(1.6, ...middle());
  $("wider").onclick = () => zoom(1 / 1.6, ...middle());
  $("whole").onclick = () => select(undefined);
  $("play").onclick = togglePlay;
  $("speed").onchange = () => view.playing && play(chosenPace());
  $("latest").onclick = () => goTo(Infinity);
  for (const type of ["pointerdown", "pointermove"]) $("time").addEventListener(type, scrub);
  $("time").addEventListener("keydown", step);
  new ResizeObserver(wakeUp).observe(marks);
}

// Start, and keep looking for news

async function ask() {
  const answer = await fetch(loaded ? `facts.json?after=${cursor}` : "facts.json").catch(() => undefined);
  const batch = answer?.ok ? await answer.json().catch(() => undefined) : undefined;
  if (!batch && !loaded) return write($("finding"), "The workspace could not be read. Check it, then reload.");
  try {
    if (batch) takeIn(batch);
  } catch (error) {
    console.error(error);
    broken = true;
  }
  const was = trouble;
  trouble = whatIsWrong(answer, batch);
  if (trouble !== was) wakeUp();
}

function whatIsWrong(answer, batch) {
  if (broken) return "The page failed on some of the news. Reload it.";
  if (batch) return "";
  if (answer?.status === 503) return "The workspace cannot be read. Trying again.";
  return "No answer. If the reef was stopped, start it and open the new link.";
}

async function follow() {
  if (!document.hidden) await ask();
  setTimeout(follow, ASK_EVERY);
}

async function start() {
  listen();
  if (saved) takeIn(JSON.parse(saved.textContent));
  else await ask();
  if (reel.length && !calm.matches) play(reel.length / 5);
  else goTo(Infinity);
  await raise();
  if (packed) words([]); // Unpack ahead of the first question.
  if (!saved) setTimeout(follow, ASK_EVERY);
}

/** Start the graphics once the words are on screen. A browser may paint nothing while it compiles shaders. */
async function raise() {
  await new Promise((painted) => requestAnimationFrame(() => requestAnimationFrame(() => setTimeout(painted))));
  const palette = { hands: HANDS.flatMap(channels), sand: channels("sand"), foam: channels("foam") };
  try {
    const opened = await Scene.open($("reef"), palette);
    opened.load(reef, reel);
    scene = opened;
  } catch (error) {
    $("reef").replaceWith(make("p", { className: "sorry" }, `The reef cannot be drawn. ${error.message}`));
  }
  raised = true;
  wakeUp();
}

start();
