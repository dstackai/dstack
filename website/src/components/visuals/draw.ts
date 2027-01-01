import { HEIGHT, WIDTH, moment, project } from './scene';
import { railSpan, parts as catalogue } from './parts';
import type { Graph, Part, Model, Tone } from './scene';
import type { PictureName } from './plates';
export type Texture = Model | 'wide' | 'tall' | 'logo' | 'railx' | 'raily' | PictureName;
export type Textures = Partial<Record<Texture, CanvasImageSource>>;
type Ctx = CanvasRenderingContext2D;
const accent = { lime: '#a3ec13', teal: '#00ddcb', amber: '#ffb53b' };
const ink = { lime: '#437300', teal: '#00776f', amber: '#985000' };
const clamp = (t: number) => Math.max(0, Math.min(1, t));
const smooth = (t: number) => clamp(t) ** 2 * (3 - 2 * clamp(t));
const widths: Partial<Record<Model, number>> = {
  silver: 0.41,
  fresh: 0.41,
  ocean: 0.41,
  weights: 0.41,
  blade: 0.41,
  pod: 0.41,
  teamkey: 0.41,
  clientkey: 0.41,
  nvidia: 0.41,
  amd: 0.41,
  tt: 0.41,
  tpu: 0.41,
  rack: 0.42,
  trays: 0.395,
  chip: 0.408,
  gateway: 0.38,
  office: 0.345,
  globe: 0.345,
  router: 0.167,
  registry: 0.37,
  worker: 0.37,
  cloud: 0.374,
  volume: 0.362,
};
const colorOf = (a: Part, b: Part): Tone => (a.tone === 'lime' ? b.tone : a.tone);

export function glow(c: Ctx, x: number, y: number, r: number, col: string, opacity: number) {
  c.save();
  c.globalAlpha *= clamp(opacity);
  const g = c.createRadialGradient(x, y, 0, x, y, r);
  g.addColorStop(0, col);
  g.addColorStop(0.4, col + '88');
  g.addColorStop(1, col + '00');
  c.fillStyle = g;
  c.fillRect(x - r, y - r, r * 2, r * 2);
  c.restore();
}
function stripe(c: Ctx, x: number, y: number, w: number, h: number, color: string) {
  c.fillStyle = color;
  c.fillRect(x, y, w, h);
}
// Work in rail-local axes. The second axis is the other isometric direction,
// including when a signal runs back across a link.
function rail(c: Ctx, a: Part, b: Part, t?: number) {
  const p = project(a),
    q = project(b),
    s = Math.sign(q.x - p.x),
    k = (q.y - p.y) / (q.x - p.x);
  const len = Math.abs(q.x - p.x),
    accentColor = accent[colorOf(a, b)];
  c.save();
  c.transform(s, k * s, 1, -k, p.x, p.y);
  if (t === undefined) {
    stripe(c, 0, -13, len, 29, '#53656230');
    for (const dy of [-18, -14, 14, 18]) stripe(c, 0, dy, len, 1.3, '#939ea1');
    for (const [dy, w, col] of [
      [-10, 20, '#59686e'],
      [-9, 18, '#d7e1e3'],
      [-8, 16, '#ffffff'],
      [-7, 14, '#263131'],
      [-5, 3.8, accentColor],
      [1.2, 3.8, accentColor],
      [-5, 0.85, '#ffffffac'],
      [1.2, 0.85, '#ffffffac'],
    ] as const)
      stripe(c, 0, dy, len, w, col);
    for (const point of [0.36, 0.64])
      for (const offset of [-9, 9]) {
        stripe(c, point * len - 6, offset - 2.7, 12, 5.4, '#596669');
        stripe(c, point * len - 4, offset - 2.3, 8, 2.1, '#e1e9e9');
      }
  } else {
    c.beginPath();
    c.rect(0, -24, len, 48);
    c.clip();
    for (const off of [-3, 3]) {
      const head = t * (len + 42) - 12 - off * 3;
      glow(c, head, off, 16, accentColor, 0.7);
      const g = c.createLinearGradient(head - 55, 0, head + 6, 0);
      g.addColorStop(0, accentColor + '00');
      g.addColorStop(0.5, accentColor);
      g.addColorStop(0.8, '#fff');
      g.addColorStop(0.96, '#fff');
      g.addColorStop(1, accentColor + '00');
      c.fillStyle = g;
      c.fillRect(head - 55, off - 2.35, 61, 4.7);
    }
  }
  c.restore();
}
// A long ray-traced rail is centred on the link and clipped to its ends, which the parts cover.
// Its picture is railSpan times wider than the picture of a part.
function track(c: Ctx, a: Part, b: Part, images: Textures) {
  const p = project(a),
    q = project(b);
  const image = images[(q.y - p.y) / (q.x - p.x) > 0 ? 'railx' : 'raily'];
  if (!image) return rail(c, a, b);
  const x = (p.x + q.x) / 2,
    y = (p.y + q.y) / 2;
  const size = ((a.size + b.size) / 2) * railSpan;
  const from = Math.min(p.x, q.x),
    width = Math.abs(q.x - p.x);
  c.save();
  c.beginPath();
  c.rect(from, 0, width, HEIGHT);
  c.clip();
  // The anchor on the floor sits at the same height in every picture.
  c.drawImage(image, x - size / 2, y - size * 0.681, size, size);
  c.restore();
}
export function light(c: Ctx, n: Part, strength: number, t: number) {
  const { x, y } = project(n),
    s = n.size / 5.28,
    col = accent[n.tone];
  c.save();
  c.translate(x, y);
  c.scale(s, s);
  c.globalCompositeOperation = 'screen';
  c.globalAlpha *= strength;
  const p = (u: number, v: number, z: number) =>
    [(u + v) * 0.7071, (u - v - 2 * (z - 0.21)) * 0.408248] as const;
  if (n.model === 'chip') {
    c.save();
    c.translate(0, -1.37);
    c.transform(0.7071, 0.40825, 0.7071, -0.40825, 0, 0);
    for (let i = 0; i < 10; i++)
      for (let j = 0; j < 10; j++) {
        c.globalAlpha = strength * (0.1 + 0.8 * (0.5 + 0.5 * Math.cos(t * 6 + (i - j) * 0.76)) ** 3);
        stripe(c, (i - 5) * 0.123, (j - 5) * 0.123, 0.096, 0.096, col);
      }
    c.restore();
  }
  if (n.model === 'rack') {
    for (let i = -1; i <= 1; i++)
      for (let k = 0; k < 15; k++)
        glow(
          c,
          ...p(0.87 * i + 0.307, -0.96, 0.55 + k * 0.177),
          0.165,
          col,
          0.5 + 0.48 * Math.sin(k * 0.53 + t * 5),
        );
  }
  if (n.model === 'gateway') {
    for (let i = -1; i <= 1; i++)
      glow(c, ...p(0.745 * i, 0, 2.63), 0.5, col, 0.16 + 0.1 * Math.sin(i + t * 6));
  }
  c.restore();
}
function text(
  c: Ctx,
  label: string,
  x: number,
  y: number,
  size: number,
  width: number,
  color: string,
  weight = 700,
  font = FONT,
) {
  c.font = weight + ' ' + size + 'px ' + font;
  c.textAlign = 'center';
  c.textBaseline = 'middle';
  if ('letterSpacing' in c) c.letterSpacing = -size * 0.03 + 'px';
  c.fillStyle = color;
  c.fillText(label, x, y, width);
}
/** Used when the page does not say which font it has. */
export const FONT = 'Inter, Arial, sans-serif';
export interface DrawOptions {
  /** Font family for every label. The React component passes the font of the page. */
  font?: string;
  dark?: boolean;
  focus?: string;
  still?: boolean;
  headline?: boolean;
  /** The picture is as narrow as on a phone, so names that stand beside objects are larger. */
  small?: boolean;
}
export function paint(c: Ctx, graph: Graph, images: Textures, seconds: number, options: DrawOptions = {}) {
  const { scene, parts, links } = graph;
  const { beat, progress } = options.still
    ? { beat: scene.beats[scene.poster], progress: 0.62 }
    : moment(scene, seconds);
  const t = options.still ? 1 : seconds,
    dark = options.dark;
  const fg = dark ? '#f2f7f8' : '#141b1c',
    quiet = dark ? '#c3d0d5' : '#4c595c';
  c.save();
  c.setTransform(c.canvas.width / WIDTH, 0, 0, c.canvas.height / HEIGHT, 0, 0);
  c.clearRect(0, 0, WIDTH, HEIGHT);
  for (const [a, b] of links) track(c, a, b, images);
  const active = new Set(beat.paths.flat());
  for (const path of beat.paths) {
    for (let hop = 1; hop < path.length; hop++) {
      for (let j = 0; j < 3; j++) {
        const phase = progress * (path.length + 0.82) - 0.83 * (hop - 1) - j * 0.56;
        if (phase >= 0 && phase <= 1) rail(c, parts.get(path[hop - 1])!, parts.get(path[hop])!, phase);
      }
    }
  }
  const peers = new Set(
    links
      .filter((pair) => pair.some((n) => n.id === options.focus))
      .flat()
      .map((n) => n.id),
  );
  const emphasis = options.still ? 1 : smooth(progress * 9) * smooth((1 - progress) * 8);
  const order = [...scene.parts].sort((a, b) => a.depth - b.depth);
  for (const n of order) {
    const { x, y } = project(n),
      img = images[n.model],
      size = n.size;
    const focus = n.id === options.focus;
    const hot = focus ? 1 : active.has(n.id) ? emphasis : 0;
    const lift = focus ? 8 : 0;
    c.save();
    c.translate(0, -lift);
    if (options.focus && !focus && !peers.has(n.id)) c.globalAlpha = 0.46;
    // Large parts have a wider picture, which keeps all parts in proportion.
    const span = size * (n.model in catalogue ? catalogue[n.model as keyof typeof catalogue].span : 1);
    if (img) c.drawImage(img, x - span / 2, y - span * 0.681, span, span);
    if (hot) light(c, n, hot, t);
    c.restore();
  }
  for (const n of order) {
    if (!n.name) continue;
    const { x, y } = project(n);
    const baseline = y + n.size * (widths[n.model] ?? 0.4) * 0.58 + 33;
    const width = Math.min(265, x * 2 - 10, (WIDTH - x) * 2 - 10);
    const value = beat.values?.[n.id] ?? n.detail;
    const tone = value.includes('excluded') ? 'amber' : n.tone;
    const col = active.has(n.id) || n.id === options.focus ? (dark ? accent[tone] : ink[tone]) : quiet;
    text(c, n.name, x, baseline, 33, width, fg, 700, options.font);
    if (value) text(c, value, x, baseline + 39, 30, width, col, 400, options.font);
  }
  if (options.headline !== false) {
    c.globalAlpha = options.still ? 1 : 0.32 + 0.68 * smooth(progress * 10) * smooth((1 - progress) * 10);
    text(c, beat.title, 500, 49, 39, 956, fg, 700, options.font);
  }
  c.restore();
}
export function pick(scene: Graph['scene'], x: number, y: number) {
  return scene.parts.find((n) => {
    const p = project(n);
    return Math.hypot(x - p.x, y - p.y + n.size * 0.16) < n.size * 0.39;
  })?.id;
}
