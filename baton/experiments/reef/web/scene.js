"use strict";
// Draws the reef with WebGL. Each mark is uploaded once with the times that concern it, and the shaders work out
// what it looks like at the moment asked for. Playing, scrubbing and running backwards are all the same draw.

const CURVE = 14; // Pieces in a drawn branch.
const LONGEST_VISIT = 120; // Seconds. A long-lived agent is drawn coming in this long before it posts.
const NEVER = 1e9;

const COMMON = `#version 300 es
precision highp float;
uniform vec4 view;    // World to clip space: scale x, scale y, offset x, offset y.
uniform float unit;   // Device pixels in one world unit.
uniform float dpr;
uniform float now;    // Seconds on the reel.
uniform float wake;   // How many of those seconds a passing effect lasts.
uniform float focus;  // The colony in focus, or -1.
uniform vec3 hands[5];
uniform vec3 sand;
uniform vec3 foam;
const vec4 UNSEEN = vec4(0., 0., 2., 1.); // Outside the drawn volume.
vec4 clip(vec2 at) { return vec4(at * view.xy + view.zw, 0., 1.); }
vec3 coral(float count) { return hands[int(clamp(count, 0., 4.))]; }
float lit(float colony) { return focus < 0. || abs(colony - focus) < .5 ? 1. : .16; }
`;

const FRAGMENT = `#version 300 es
precision highp float;
`;

const SHADERS = {
  // A branch grows from the answered post to the reply while the answering agent is on the board.
  branches: {
    inputs: { ends: 4, facts: 4 },
    vertex: `${COMMON}
      in vec2 corner; in vec4 ends; in vec4 facts; // Facts: arrived, posted, hands, colony.
      out vec3 color; out float side; out float strength;
      void main() {
        float from = min(facts.x, facts.y - wake * .5);
        float grown = clamp((now - from) / (facts.y - from), 0., 1.);
        float t = corner.x * grown;
        vec2 along = ends.zw - ends.xy;
        vec4 seed = ends * vec4(1.3, 7.7, 3.1, 5.9);
        float bend = (fract(sin(seed.x + seed.y + seed.z + seed.w) * 917.) - .5) * .5;
        vec2 middle = (ends.xy + ends.zw) * .5 + vec2(-along.y, along.x) * bend;
        vec2 at = mix(mix(ends.xy, middle, t), mix(middle, ends.zw, t), t);
        vec2 way = normalize(mix(middle - ends.xy, ends.zw - middle, t) + 1e-5);
        float wide = max(mix(1.1, .55, t), .5 * dpr / unit);
        gl_Position = now < from ? UNSEEN : clip(at + vec2(-way.y, way.x) * corner.y * wide);
        color = mix(coral(facts.z - 1.), coral(facts.z), t) * mix(.62, .8, t);
        side = corner.y;
        strength = lit(facts.w) * mix(.62, .95, smoothstep(.6, 3., unit / dpr));
      }`,
    fragment: `${FRAGMENT}
      in vec3 color; in float side; in float strength; out vec4 ink;
      void main() { ink = vec4(color * (1. + .25 * side), 1.) * strength; }`,
  },
  // A post stays from the moment it is written. Its first reply turns it from sand to coral.
  polyps: {
    inputs: { at: 2, facts: 4, answers: 2 },
    vertex: `${COMMON}
      in vec2 at; in vec4 facts; in vec2 answers; // Facts: posted, hands, colony, replies. Answers: first, last.
      out vec3 color; out float size; out float body; out float fresh; out float strength;
      void main() {
        float age = now - facts.x;
        float answered = smoothstep(answers.x - wake * .1, answers.x + wake * .3, now);
        float built = smoothstep(answers.x, max(answers.y, answers.x + wake), now);
        float radius = 1.7 + answered * .3 + built * min(.42 * sqrt(facts.w), 2.);
        float seen = max(radius * unit, 1.35 * dpr) * (1. - .6 * exp(-9. * age / wake));
        fresh = exp(-2.2 * age / wake);
        size = seen * (1.25 + 3.2 * fresh) + 2. * dpr;
        body = seen;
        color = mix(sand, coral(facts.y), facts.y > .5 ? 1. : answered);
        strength = lit(facts.z);
        gl_PointSize = 2. * size;
        gl_Position = age < 0. ? UNSEEN : clip(at);
      }`,
    fragment: `${FRAGMENT}
      in vec3 color; in float size; in float body; in float fresh; in float strength; out vec4 ink;
      void main() {
        vec2 from = (gl_PointCoord * 2. - 1.) * size;
        float far = length(from);
        float solid = 1. - smoothstep(body - .7, body + .7, far);
        vec2 facing = from / max(body, 1.) * vec2(-.55, -.83);
        float light = 1. + .28 * (facing.x + facing.y);
        float mouth = smoothstep(5., 12., body) * (1. - smoothstep(.2, .46, far / body)) * .42;
        float halo = fresh * .55 * pow(max(0., 1. - far / size), 2.);
        ink = (vec4(color * (light - mouth), 1.) * solid + vec4(color * halo, 0.) * (1. - solid)) * strength;
      }`,
  },
  // An agent swims in, writes its post and is gone. One that posts nothing only passes along the rim.
  sparks: {
    inputs: { course: 4, facts: 4 },
    vertex: `${COMMON}
      uniform float lag;
      in vec4 course; in vec4 facts; // Course: start, end. Facts: arrived, posted, left, whether it posted.
      out float strength; out float size; out float posted;
      void main() {
        float moment = now - lag * wake;
        posted = facts.w;
        float to = facts.y;
        float from = min(facts.x, to - wake * .8);
        float gone = max(facts.z, to + wake * .35);
        float t = clamp((moment - from) / (to - from), 0., 1.);
        float ease = t * t * (3. - 2. * t);
        vec2 line = course.zw - course.xy;
        vec2 sway = vec2(-line.y, line.x) * sin(ease * 3.14159) * .16;
        vec2 rim = mix(course.xy, course.zw, ease);
        rim *= mix(1., length(course.xy) / max(length(rim), 1.), 1. - posted);
        vec2 at = posted > .5 ? mix(course.xy, course.zw, ease) + sway : rim;
        strength = smoothstep(from, from + (to - from) * .25, moment) * (1. - smoothstep(to, gone, moment));
        strength *= (1. - lag * 3.4) * mix(.5, 1., posted) * (focus < 0. ? 1. : .3);
        size = clamp(2.1 * unit, 2.4 * dpr, 7. * dpr) * (1. - lag * 2.);
        gl_PointSize = size * 5.;
        gl_Position = moment < from || moment > gone ? UNSEEN : clip(at);
      }`,
    fragment: `${FRAGMENT}
      uniform vec3 foam;
      in float strength; in float size; in float posted; out vec4 ink;
      void main() {
        float far = length(gl_PointCoord * 2. - 1.) * size * 2.5;
        float core = 1. - smoothstep(size * .4, size * .75, far);
        float halo = pow(max(0., 1. - far / (size * 2.5)), 2.) * .4 * posted;
        ink = vec4(foam * (core + halo), core) * strength;
      }`,
  },
  // A ring spreads from a post when somebody answers it.
  ripples: {
    inputs: { facts: 4 },
    vertex: `${COMMON}
      in vec4 facts; // Where, when and in which colony.
      out float spread; out float strength;
      void main() {
        spread = (now - facts.z) / (wake * 1.3);
        strength = pow(1. - clamp(spread, 0., 1.), 1.5) * .8 * lit(facts.w);
        gl_PointSize = clamp(26. * unit, 16. * dpr, 120. * dpr);
        gl_Position = spread < 0. || spread > 1. ? UNSEEN : clip(facts.xy);
      }`,
    fragment: `${FRAGMENT}
      uniform vec3 foam;
      in float spread; in float strength; out vec4 ink;
      void main() {
        float far = length(gl_PointCoord * 2. - 1.);
        float edge = sqrt(spread) * .9;
        ink = vec4(foam, 0.) * strength * (1. - smoothstep(0., .13, abs(far - edge)));
      }`,
  },
};

const later = (ms) => new Promise((resume) => setTimeout(resume, ms));

class Scene {
  /** A scene that is ready to draw. Compiling its shaders can take seconds, and the page goes on meanwhile. */
  static async open(canvas, palette) {
    const scene = new Scene(canvas, palette);
    const { gl } = scene;
    const layers = Object.values(scene.layers);
    const beside = gl.getExtension("KHR_parallel_shader_compile");
    const compiling = ({ program }) => beside && !gl.getProgramParameter(program, beside.COMPLETION_STATUS_KHR);
    while (layers.some(compiling)) await later(30);
    for (const layer of layers) layer.uniforms = scene.uniforms(layer);
    return scene;
  }

  constructor(canvas, palette) {
    this.canvas = canvas;
    this.gl = canvas.getContext("webgl2", { alpha: true, premultipliedAlpha: true, antialias: true });
    if (!this.gl) throw new Error("This page needs WebGL 2.");
    this.palette = palette;
    this.layers = Object.fromEntries(Object.entries(SHADERS).map(([name, code]) => [name, this.layer(code)]));
    const { gl } = this;
    this.strip = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, this.strip);
    const corners = Array.from({ length: (CURVE + 1) * 2 }, (_, i) => [(i >> 1) / CURVE, i % 2 ? 1 : -1]).flat();
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(corners), gl.STATIC_DRAW);
    gl.enable(gl.BLEND);
    gl.blendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
  }

  layer({ inputs, vertex, fragment }) {
    const { gl } = this;
    const program = gl.createProgram();
    [...Object.keys(inputs), "corner"].forEach((name, index) => gl.bindAttribLocation(program, index, name));
    for (const [type, source] of [
      [gl.VERTEX_SHADER, vertex],
      [gl.FRAGMENT_SHADER, fragment],
    ]) {
      const shader = gl.createShader(type);
      gl.shaderSource(shader, source);
      gl.compileShader(shader);
      gl.attachShader(program, shader);
    }
    gl.linkProgram(program);
    return { program, inputs, buffer: gl.createBuffer(), array: gl.createVertexArray(), count: 0 };
  }

  uniforms({ program }) {
    const { gl } = this;
    if (!gl.getProgramParameter(program, gl.LINK_STATUS)) throw new Error(gl.getProgramInfoLog(program));
    return Array.from({ length: gl.getProgramParameter(program, gl.ACTIVE_UNIFORMS) }, (_, index) => {
      const { name } = gl.getActiveUniform(program, index);
      return [name.replace("[0]", ""), gl.getUniformLocation(program, name)];
    });
  }

  /** Upload a reef. Times become seconds on the reel. */
  load(reef, reel) {
    const number = new Map(reef.colonies.map((colony, index) => [colony, index]));
    const time = (post) => reel.at(post.at);
    const replies = reef.order.filter((post) => post.parent);
    this.number = number;
    this.fill("branches", replies, (post) => [
      ...[post.parent.x, post.parent.y, post.x, post.y],
      ...[arrival(post, reel), time(post), post.hands, number.get(post.colony)],
    ]);
    this.fill("polyps", reef.order, (post) => [
      ...[post.x, post.y, time(post), post.hands, number.get(post.colony), post.replies.length],
      ...(post.replies.length ? [time(post.replies[0]), time(post.replies.at(-1))] : [NEVER, NEVER]),
    ]);
    this.fill("ripples", replies, (post) => [
      ...[post.parent.x, post.parent.y, time(post), number.get(post.colony)],
    ]);
    this.fill("sparks", courses(reef, reel), (course) => course);
  }

  fill(name, items, row) {
    const { gl } = this;
    const layer = this.layers[name];
    const sizes = Object.values(layer.inputs);
    const width = sizes.reduce((a, b) => a + b);
    const data = new Float32Array(items.length * width);
    items.forEach((item, index) => data.set(row(item), index * width));
    layer.count = items.length;
    gl.bindVertexArray(layer.array);
    gl.bindBuffer(gl.ARRAY_BUFFER, layer.buffer);
    gl.bufferData(gl.ARRAY_BUFFER, data, gl.STATIC_DRAW);
    const branched = name === "branches";
    let offset = 0;
    for (const [at, size] of sizes.entries()) {
      gl.enableVertexAttribArray(at);
      gl.vertexAttribPointer(at, size, gl.FLOAT, false, width * 4, offset * 4);
      gl.vertexAttribDivisor(at, branched ? 1 : 0);
      offset += size;
    }
    if (branched) {
      gl.bindBuffer(gl.ARRAY_BUFFER, this.strip);
      gl.enableVertexAttribArray(sizes.length);
      gl.vertexAttribPointer(sizes.length, 2, gl.FLOAT, false, 0, 0);
    }
    gl.bindVertexArray(null);
  }

  /** Draw one moment. The camera's scale is in page pixels for one world unit. */
  draw({ now, wake, camera, colony, width, height, dpr }) {
    const { gl, canvas, layers } = this;
    const [across, down] = [Math.round(width * dpr), Math.round(height * dpr)];
    if (canvas.width !== across || canvas.height !== down) Object.assign(canvas, { width: across, height: down });
    gl.viewport(0, 0, across, down);
    gl.clearColor(0, 0, 0, 0);
    gl.clear(gl.COLOR_BUFFER_BIT);
    const scale = [(2 * camera.scale) / width, (-2 * camera.scale) / height];
    const shared = {
      view: [...scale, -camera.x * scale[0], -camera.y * scale[1]],
      ...{ unit: camera.scale * dpr, dpr, now, wake, focus: colony ? this.number.get(colony) : -1 },
      ...this.palette,
    };
    const show = (name, mode, extra) => this.run(layers[name], mode, { ...shared, ...extra });
    show("branches", gl.TRIANGLE_STRIP);
    show("polyps", gl.POINTS);
    show("ripples", gl.POINTS);
    for (const lag of [0.24, 0.18, 0.12, 0.06, 0]) show("sparks", gl.POINTS, { lag });
  }

  run({ program, uniforms, array, count }, mode, values) {
    const { gl } = this;
    gl.useProgram(program);
    for (const [name, at] of uniforms) {
      const value = values[name];
      if (typeof value === "number") gl.uniform1f(at, value);
      else if (value.length === 4) gl.uniform4fv(at, value);
      else gl.uniform3fv(at, value);
    }
    gl.bindVertexArray(array);
    if (mode === gl.POINTS) gl.drawArrays(mode, 0, count);
    else gl.drawArraysInstanced(mode, 0, (CURVE + 1) * 2, count);
    gl.bindVertexArray(null);
  }
}

/** When the author of a post came for it: on arrival, or after its post before this one. */
function arrival(post, reel) {
  const at = reel.at(post.at);
  if (!post.agent) return at;
  return Math.max(reel.at(post.before ? post.before.at : post.agent.arrived), at - LONGEST_VISIT);
}

/** One course for each post an agent wrote, and one along the rim for each agent that wrote none. */
function courses(reef, reel) {
  const rows = [];
  for (const agent of reef.agents.values()) {
    const [arrived, left] = [reel.at(agent.arrived), reel.at(agent.left)];
    const rim = reef.radius(agent.arrived) + 46;
    if (!agent.posts.length) {
      const bearing = scatter(agent.id) * 2 * Math.PI;
      const on = (angle) => [rim * Math.cos(angle), rim * Math.sin(angle)];
      rows.push([...on(bearing), ...on(bearing + 0.32), arrived, Math.max(left, arrived + 1), left, 0]);
      continue;
    }
    for (const post of agent.posts) {
      const bearing = Math.atan2(post.y, post.x) + (scatter(agent.id) - 0.5) * 0.9;
      const last = post === agent.posts.at(-1);
      const at = reel.at(post.at);
      const start = [rim * Math.cos(bearing), rim * Math.sin(bearing)];
      rows.push([...start, post.x, post.y, arrival(post, reel), at, last ? Math.min(left, at + LONGEST_VISIT) : at, 1]);
    }
  }
  return rows;
}
