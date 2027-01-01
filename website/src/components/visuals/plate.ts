import { stage, ramp, clamp, type Stage, type Story, type Frame } from './stage';
import { plates, type PictureName, type PlateName } from './plates';
import type { Tone } from './scene';
import type { Textures } from './draw';

export type Point = [number, number];
/** What tools/scenes.py measures in a 3D scene. All positions are on a stage 1000 wide. */
export interface Plate {
  width: number;
  height: number;
  /** Stage units per unit of the 3D scene. */
  unit: number;
  at: Record<string, { p: number[]; foot: number[]; top: number[] }>;
  /** Connections with the stretches that nothing stands in front of. */
  links: Record<string, { a: number[]; b: number[]; seen: number[][] }>;
  ring?: { c: number[]; rx: number; ry: number; seen: number[][] };
  /** The area that each later state changes: x, y, width, height. */
  states: Record<string, number[]>;
  /** The scene also has pictures from the dark studio, for dark pages. */
  dark?: boolean;
  /** Outlines of the parts a story can switch one by one, from back to front. */
  cells?: Record<string, number[]>;
  /** Cells that the first picture does not show. */
  ghosts?: string[];
  /** Outline of what a state adds to the first picture, for states that add something in front of cells. */
  covers?: Record<string, number[]>;
}
export interface Note {
  /** Part to describe, by the id it has in tools/scenes.py. */
  at: string;
  name?: string;
  detail?: string;
  /** below puts the words on the floor, tag puts them in a chip above the part. */
  place?: 'below' | 'tag' | 'side';
  tone?: Tone;
  /** Fine adjustment in stage units. */
  dx?: number;
  dy?: number;
  align?: CanvasTextAlign;
  /** Show only during these states. */
  during?: string[];
}
export interface Step {
  title: string;
  seconds: number;
  /** Which rendered state is on screen. Defaults to the first one. */
  state?: string;
  /** Routes along the connections, such as 'client front hub'. They run one after another. */
  go?: string[];
  tone?: Tone;
  /** New words for a part, by id. */
  say?: Record<string, string>;
  /** Parts to light up. */
  hot?: string[];
  /** Carry a job from one part to another. */
  carry?: { from: string; to: string; tone?: 'lime' | 'teal' | 'white' }[];
  /** Send light around the ring. */
  spin?: boolean;
}
export interface Plan {
  plate: PlateName;
  title: string;
  description: string;
  notes: Note[];
  steps: Step[];
  /** Step to show when motion is off, and how far into it, from 0 to 1. */
  poster: [number, number];
  /** Draw extra measurements over the picture. */
  over?: (s: Stage, now: Moment) => void;
  overAssets?: (keyof Textures)[];
}
export interface Moment {
  plate: Plate;
  step: number;
  /** Seconds since the step began, and the share of the step that has passed. */
  since: number;
  progress: number;
  state: string;
  still: boolean;
}

export const glows = { lime: '#a3ec13', teal: '#00ddcb', amber: '#ffb53b' };
export const inks = { lime: '#3f6d00', teal: '#00736b', amber: '#a04400' };
const FADE = 0.55;
const sprites = { lime: 'job', teal: 'jobteal', white: 'jobwhite' } as const;

export function link(plate: Plate, a: string, b: string) {
  const direct = plate.links[a + '-' + b];
  if (direct) return { a: direct.a as Point, b: direct.b as Point, seen: direct.seen };
  const back = plate.links[b + '-' + a];
  if (!back) throw Error('No connection between ' + a + ' and ' + b);
  return {
    a: back.b as Point,
    b: back.a as Point,
    seen: back.seen.map(([p, q]) => [1 - q, 1 - p]).reverse(),
  };
}

/** Length of a connection on the stage. */
export function reach(plate: Plate, from: string, to: string) {
  const { a, b } = link(plate, from, to);
  return Math.hypot(b[0] - a[0], b[1] - a[1]);
}

/** A pulse of light in the two channels of a connection, x stage units after its start.
 * Hidden stretches stay dark. */
export function pulse(s: Stage, plate: Plate, from: string, to: string, x: number, tone: Tone, power = 1) {
  const { c } = s;
  const { a, b, seen } = link(plate, from, to);
  const dx = b[0] - a[0],
    dy = b[1] - a[1],
    len = Math.hypot(dx, dy),
    k = plate.unit;
  // The rail's own axes: along the connection, and across it on the floor.
  const ux = dx / len,
    uy = dy / len,
    side = Math.sign(uy) * Math.sign(ux);
  const wx = 0.8660254 * Math.sign(ux),
    wy = -0.5 * side * Math.sign(ux);
  const tail = Math.min(2.1 * k, len * 0.8);
  if (x <= 0 || x >= len + tail) return;
  c.save();
  c.globalAlpha *= power;
  c.transform(ux, uy, wx, wy, a[0], a[1]);
  c.beginPath();
  for (const [p, q] of seen) c.rect(p * len, -0.6 * k, (q - p) * len, 1.2 * k);
  c.clip();
  // Across the floor one unit of the scene covers 0.8165 stage units.
  const w = k * 0.8165;
  for (const off of [-0.127, 0.127]) {
    const g = c.createLinearGradient(x - tail, 0, x, 0);
    g.addColorStop(0, glows[tone] + '00');
    g.addColorStop(0.55, glows[tone] + 'dd');
    g.addColorStop(0.86, '#ffffff');
    g.addColorStop(1, '#ffffff');
    c.fillStyle = g;
    c.fillRect(x - tail, (off - 0.042) * w, tail, 0.084 * w);
  }
  c.globalCompositeOperation = 'lighter';
  const g = c.createRadialGradient(x - 4, 0, 0, x - 4, 0, 0.52 * k);
  g.addColorStop(0, glows[tone] + 'bb');
  g.addColorStop(0.4, glows[tone] + '4a');
  g.addColorStop(1, glows[tone] + '00');
  c.fillStyle = g;
  c.fillRect(x - k, -k, 2 * k, 2 * k);
  c.restore();
}

function orbit(s: Stage, plate: Plate, t: number, tone: Tone) {
  if (!plate.ring) return;
  const { c } = s,
    { c: m, rx, ry, seen } = plate.ring,
    tau = Math.PI * 2;
  c.save();
  c.translate(m[0], m[1]);
  c.scale(1, ry / rx);
  c.beginPath();
  for (const [p, q] of seen) {
    c.moveTo(0, 0);
    c.arc(0, 0, rx * 1.3, p * tau, q * tau);
    c.closePath();
  }
  c.clip();
  for (let i = 0; i < 4; i++) {
    const h = ((t * 0.34 + i / 4) % 1) * tau;
    for (let j = 0; j < 16; j++) {
      c.strokeStyle = j < 4 ? '#ffffff' : glows[tone];
      c.globalAlpha = (1 - j / 16) ** 1.4;
      c.lineWidth = 0.1 * plate.unit;
      for (const off of [-0.08, 0.08]) {
        c.beginPath();
        c.arc(0, 0, rx + off * plate.unit * 1.2247, h - (j + 1.15) * 0.03, h - j * 0.03);
        c.stroke();
      }
    }
  }
  c.restore();
}

/** A slim tag with a name in regular letters. The tip of its pointer is at x, y. */
export function tag(s: Stage, x: number, y: number, words: string, size = 19, dark = false, lean = 0) {
  const { c } = s;
  c.font = '400 ' + size + 'px ' + s.font;
  if ('letterSpacing' in c) c.letterSpacing = -size * 0.02 + 'px';
  const w = c.measureText(words).width + size * 1.1,
    h = size * 1.5,
    tip = 7,
    r = 7;
  const left = Math.max(4, Math.min(996 - w, x - w / 2 + lean * (w / 2 - 16))),
    right = left + w,
    low = y - tip,
    top = low - h;
  c.save();
  c.shadowColor = '#2233331f';
  c.shadowBlur = 10;
  c.shadowOffsetY = 3;
  c.fillStyle = dark ? '#1f262b' : '#ffffff';
  c.beginPath();
  c.moveTo(left + r, top);
  c.arcTo(right, top, right, low, r);
  c.arcTo(right, low, left, low, r);
  c.lineTo(x + 6, low);
  c.lineTo(x, y);
  c.lineTo(x - 6, low);
  c.arcTo(left, low, left, top, r);
  c.arcTo(left, top, right, top, r);
  c.closePath();
  c.fill();
  c.restore();
  c.strokeStyle = dark ? '#56646a' : '#cbd5d3';
  c.lineWidth = 1.1;
  c.stroke();
  s.txt(words, left + w / 2, top + h / 2 + 0.5, size, dark ? '#f1f5f5' : '#1c2829', false);
}

/** A small label above an object. It points at x, and shift moves the box to one side. */
export function chip(
  s: Stage,
  x: number,
  y: number,
  words: string,
  tone?: Tone,
  detail = '',
  shift = 0,
  size = 31,
) {
  const { c } = s;
  const measure = 'letterSpacing' in c;
  c.font = '700 ' + size + 'px ' + s.font;
  if (measure) c.letterSpacing = -size * 0.044 + 'px';
  const w1 = c.measureText(words).width;
  c.font = '400 ' + size + 'px ' + s.font;
  if (measure) c.letterSpacing = -size * 0.02 + 'px';
  const w2 = detail ? c.measureText(detail).width + (words ? 12 : 0) : 0;
  const half = size * 0.87;
  const w = w1 + w2 + 38,
    left = Math.max(8, Math.min(992 - w, x + shift - w / 2));
  c.save();
  c.shadowColor = '#22333329';
  c.shadowBlur = 18;
  c.shadowOffsetY = 5;
  c.fillStyle = '#ffffff';
  // One outline for the box and its pointer.
  const r = 13,
    top = y - half,
    low = y + half,
    tip = Math.max(left + r + 10, Math.min(left + w - r - 10, x));
  c.beginPath();
  c.moveTo(left + r, top);
  c.arcTo(left + w, top, left + w, low, r);
  c.arcTo(left + w, low, left, low, r);
  c.lineTo(tip + 9, low);
  c.lineTo(tip, low + 11);
  c.lineTo(tip - 9, low);
  c.arcTo(left, low, left, top, r);
  c.arcTo(left, top, left + w, top, r);
  c.closePath();
  c.fill();
  c.restore();
  c.strokeStyle = '#c4cfcd';
  c.lineWidth = 1.5;
  c.stroke();
  s.txt(words, left + 19, y + 1, size, tone ? inks[tone] : '#111b1c', true, 'left');
  if (detail) s.txt(detail, left + 19 + w1 + (words ? 12 : 0), y + 1, size, '#48595c', false, 'left');
}

export function plateStory(plan: Plan): Story {
  const plate: Plate = plates[plan.plate];
  const { steps, notes } = plan;
  const starts: number[] = [];
  let seconds = 0;
  for (const st of steps) {
    starts.push(seconds);
    seconds += st.seconds;
    if (st.state && !plate.states[st.state] && !['base'].includes(st.state))
      throw Error(plan.plate + ' has no state ' + st.state);
    for (const route of st.go ?? []) {
      const ids = route.split(' ');
      ids.slice(1).forEach((id, i) => link(plate, ids[i], id));
    }
    const named = [
      ...(st.hot ?? []),
      ...Object.keys(st.say ?? {}),
      ...(st.carry ?? []).flatMap((job) => [job.from, job.to]),
    ];
    for (const id of named) if (!plate.at[id]) throw Error(plan.plate + ' has no part ' + id);
  }
  for (const n of notes) if (!plate.at[n.at]) throw Error(plan.plate + ' has no part ' + n.at);
  const picture = (state: string) =>
    (state === 'base' ? plan.plate : plan.plate + '-' + state) as PictureName;
  const used = [...new Set(['base', ...steps.map((st) => st.state ?? 'base')])];
  const words = (n: Note, i: number) => {
    // The newest wording stays until a later step replaces it. The cycle starts afresh.
    for (let j = i; j >= 0; j--) {
      const v = steps[j].say?.[n.at];
      if (v !== undefined) return v;
    }
    return n.detail ?? '';
  };

  function draw(c: CanvasRenderingContext2D, images: Textures, t: number, o: Frame) {
    const H = plate.height;
    const card = o.dark;
    // The studio is always bright. On a dark page it becomes a framed picture.
    const s = stage(c, images, t, { ...o, dark: false });
    const i = starts.reduce((p, a, j) => (t >= a ? j : p), 0);
    const step = steps[i],
      since = t - starts[i];
    const state = step.state ?? 'base';
    const before = i ? (steps[i - 1].state ?? 'base') : state;
    const mix = i ? ramp(since, step.carry ? 0.3 : 0, step.carry ? 0.95 : FADE) : 1;
    c.save();
    if (card) {
      c.beginPath();
      c.roundRect(0, 0, 1000, H, 26);
      c.clip();
      s.box(0, 0, 1000, H, '#ffffff');
    }
    const paint = (id: string, a: number) => {
      const img = images[picture(id)];
      if (!img || a <= 0) return;
      const [x, y, w, h] = id === 'base' ? [0, 0, 1000, H] : plate.states[id];
      s.layer(a, () => c.drawImage(img, x, y, w, h));
    };
    paint('base', 1);
    if (before === state) {
      if (state !== 'base') paint(state, 1);
    } else {
      // Fade the new state over the old one. Going back to the start fades the old one out.
      if (before !== 'base') paint(before, state === 'base' ? 1 - mix : 1 - ramp(mix, 0.55, 1));
      if (state !== 'base') paint(state, mix);
    }

    const tone = step.tone ?? 'lime';
    const routes = (step.go ?? []).map((r) => r.split(' '));
    const hops = routes.reduce((n, r) => n + r.length - 1, 0);
    const visited = new Set([...(step.hot ?? []), ...routes.flat()]);
    if (hops) {
      const lead = i && before !== state ? 0.35 : 0.1;
      const each = (step.seconds - lead - 0.2) / Math.max(hops + 0.7, 2.2);
      let n = 0;
      for (const r of routes)
        for (let j = 1; j < r.length; j++, n++)
          for (const lag of [0, 0.42, 0.84]) {
            const head = o.still ? 0.62 - lag * 0.5 : (since - lead) / each - n - lag;
            const len = reach(plate, r[j - 1], r[j]);
            pulse(s, plate, r[j - 1], r[j], head * (len + Math.min(2.1 * plate.unit, len * 0.8)), tone);
          }
    }
    if (step.spin) orbit(s, plate, o.still ? 0.4 : t, tone);
    for (const { from, to, tone: jobTone = 'lime' } of step.carry ?? []) {
      const p = ramp(since, 0.05, 1.05);
      if (since > 1.12 || o.still) continue;
      const A = plate.at[from].p,
        B = plate.at[to].p,
        size = 5.28 * plate.unit * 1.05;
      const img = images[sprites[jobTone]];
      const lift = Math.sin(Math.PI * p) * Math.min(150, 40 + Math.hypot(B[0] - A[0], B[1] - A[1]) * 0.42);
      s.layer(ramp(since, 0, 0.12) * (1 - ramp(since, 0.98, 1.12)), () => {
        if (img)
          c.drawImage(
            img,
            A[0] + (B[0] - A[0]) * p - size / 2,
            A[1] + (B[1] - A[1]) * p - lift - size * 0.681,
            size,
            size,
          );
      });
    }
    const now = { plate, step: i, since, progress: clamp(since / step.seconds), state, still: !!o.still };
    plan.over?.(s, now);

    for (const n of notes) {
      const shown = !n.during || n.during.includes(state);
      const was = !n.during || n.during.includes(before);
      const a = shown === was ? (shown ? 1 : 0) : shown ? mix : 1 - mix;
      if (a <= 0) continue;
      const spot = plate.at[n.at];
      const detail = words(n, i),
        old = i ? words(n, i - 1) : detail;
      const swap = detail === old ? 1 : ramp(since, 0.12, 0.42);
      const value = swap < 0.5 ? old : detail;
      const ink = Math.abs(swap - 0.5) * 2;
      const hover = s.focused(spot.p[0], (spot.top[1] + spot.foot[1]) / 2, 150, spot.foot[1] - spot.top[1]);
      const live = visited.has(n.at) || hover;
      const color = n.tone ?? tone;
      s.layer(a, () => {
        if (n.place === 'tag') {
          if (value || n.name)
            s.layer(ink, () =>
              chip(
                s,
                spot.top[0],
                spot.top[1] - 42 + (n.dy ?? 0),
                n.name ?? value,
                n.tone,
                n.name ? value : '',
                n.dx,
              ),
            );
          return;
        }
        const align = n.align ?? (n.place === 'side' ? 'left' : 'center');
        const x = spot.foot[0] + (n.dx ?? 0),
          y = spot.foot[1] + (n.place === 'side' ? 0 : 33) + (n.dy ?? 0);
        if (n.name) s.txt(n.name, x, y, 33, hover ? inks[color] : s.ink, true, align, 330);
        if (value)
          s.layer(ink, () =>
            s.txt(value, x, y + (n.name ? 39 : 0), 30, live ? inks[color] : s.gray, false, align, 330),
          );
      });
    }
    s.heading(steps.map((st, j) => [starts[j], st.title]));
    c.restore();
  }
  const [p, share] = plan.poster;
  return {
    title: plan.title,
    description: plan.description,
    seconds,
    posterTime: starts[p] + share * steps[p].seconds,
    aspect: 1000 / plate.height,
    steps: steps.map((st, j) => ({ title: st.title, at: starts[j] })),
    assets: [
      ...used.map(picture),
      ...new Set(steps.flatMap((st) => (st.carry ?? []).map((m) => sprites[m.tone ?? 'lime']))),
      ...(plan.overAssets ?? []),
    ],
    draw,
  };
}
