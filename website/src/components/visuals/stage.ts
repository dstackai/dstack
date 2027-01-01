import { FONT, glow, light, paint, type Textures, type DrawOptions } from './draw';
import { part, compile, duration, type Scene, type Model } from './scene';
export interface Frame extends DrawOptions {
  pointer?: [number, number];
}
export interface Story {
  title: string;
  description: string;
  seconds: number;
  posterTime: number;
  assets: (keyof Textures)[];
  /** Pictures that replace the assets on a dark page. Without them the story becomes a framed picture. */
  darkAssets?: (keyof Textures)[];
  aspect?: number;
  mobileAspect?: number;
  /** False if the captions are hidden unless the page asks for them. */
  captions?: boolean;
  /** Height at the top that only the captions need. It is cut off when they are hidden. */
  crop?: number;
  /** The captions of the story and the second each one starts. */
  steps?: { title: string; at: number }[];
  /** The parts of the story, for the list below the picture. */
  chapters?: { name: string; note: string; at: number }[];
  draw: (c: CanvasRenderingContext2D, images: Textures, time: number, opts: Frame) => void;
}
export type Composition = Story | Scene;
export const lengthOf = (s: Composition) => ('seconds' in s ? s.seconds : duration(s));
/** Height of the stage when it is 1000 wide. The walkthrough manages its own two formats. */
export const heightOf = (s: Composition, headline?: boolean) =>
  ('aspect' in s && s.aspect && !s.mobileAspect ? 1000 / s.aspect : 780) - cropOf(s, headline);
/** Whether a picture shows its captions: what the page says, or else what the story prefers. */
export const captioned = (s: Composition, headline?: boolean) =>
  headline ?? ('captions' in s ? s.captions : undefined) ?? true;
const cropOf = (s: Composition, headline?: boolean) =>
  'crop' in s && s.crop && !captioned(s, headline) ? s.crop : 0;
export function playback(s: Composition) {
  const end = lengthOf(s);
  if ('parts' in s) {
    const graph = compile(s);
    return (c: CanvasRenderingContext2D, images: Textures, time: number, opts: Frame) =>
      paint(c, graph, images, time, opts);
  }
  return (c: CanvasRenderingContext2D, images: Textures, time: number, given: Frame) => {
    const opts = { ...given, headline: captioned(s, given.headline) };
    const height = heightOf(s, opts.headline),
      top = cropOf(s, opts.headline);
    c.save();
    c.setTransform(
      c.canvas.width / 1000,
      0,
      0,
      c.canvas.height / height,
      0,
      (-top * c.canvas.height) / height,
    );
    c.clearRect(0, top, 1000, height);
    const t = opts.still ? s.posterTime : ((time % end) + end) % end;
    s.draw(c, images, t, opts);
    // Resolve the transition back to the opening frame, including all counters.
    if (!opts.still && !s.mobileAspect && t > end - 0.64) {
      const mix = ramp(t, end - 0.64, end);
      c.save();
      c.globalCompositeOperation = 'destination-out';
      c.fillStyle = 'rgba(0,0,0,' + mix + ')';
      c.fillRect(0, top, 1000, height);
      c.restore();
      c.save();
      c.globalAlpha = mix;
      s.draw(c, images, 0, opts);
      c.restore();
    }
    c.restore();
  };
}
export const clamp = (v: number) => Math.min(1, Math.max(0, v));
export const ease = (v: number) => clamp(v) ** 2 * (3 - 2 * clamp(v));
export const ramp = (t: number, a: number, b: number) => ease((t - a) / (b - a));
export const span = (t: number, a: number, b: number, d = 0.5) => ramp(t, a, a + d) * (1 - ramp(t, b - d, b));
export const tau = Math.PI * 2;
export type Fill = string | CanvasGradient;
export function stage(c: CanvasRenderingContext2D, images: Textures, t: number, o: Frame) {
  const dark = o.dark,
    ink = dark ? '#f3f8f6' : '#111b1c',
    gray = dark ? '#c5d0d1' : '#48595c',
    line = dark ? '#47555a' : '#d7e0df',
    green = dark ? '#b0e954' : '#497600',
    teal = dark ? '#59ead2' : '#00736b',
    lime = '#93cf19',
    aqua = '#00b7a5',
    amber = dark ? '#ffc16b' : '#ab4905',
    font = o.font ?? FONT;
  function layer(a: number, fn: () => void) {
    if (a <= 0.0001) return;
    c.save();
    c.globalAlpha *= clamp(a);
    fn();
    c.restore();
  }
  function txt(
    s: string,
    x: number,
    y: number,
    n = 34,
    color = ink,
    bold = true,
    align: CanvasTextAlign = 'center',
    max = 960,
  ) {
    c.fillStyle = color;
    c.textAlign = align;
    c.textBaseline = 'middle';
    c.font = (bold ? '700 ' : '400 ') + n + 'px ' + font;
    if ('letterSpacing' in c) c.letterSpacing = -n * (bold ? 0.044 : 0.02) + 'px';
    c.fillText(s, x, y, max);
  }
  function box(x: number, y: number, w: number, h: number, fill: Fill, r = 0) {
    if (w <= 0 || h <= 0) return;
    c.fillStyle = fill;
    if (!r) c.fillRect(x, y, w, h);
    else {
      c.beginPath();
      c.roundRect(x, y, w, h, r);
      c.fill();
    }
  }
  function gradient(x: number, y: number, w: number, h: number, ...colors: string[]) {
    const g = c.createLinearGradient(x, y, x + w, y + h);
    colors.forEach((v, i) => g.addColorStop(i / (colors.length - 1), v));
    return g;
  }
  function spot(x: number, y: number, rx: number, ry: number, col: string, a: number) {
    layer(a, () => {
      c.translate(x, y);
      c.scale(1, ry / rx);
      glow(c, 0, 0, rx, col, 1);
    });
  }
  function disc(x: number, y: number, r: number, col: Fill) {
    c.fillStyle = col;
    c.beginPath();
    c.arc(x, y, r, 0, tau);
    c.fill();
  }
  function focused(x: number, y: number, w: number, h = w) {
    return !!o.pointer && Math.abs(o.pointer[0] - x) < w / 2 && Math.abs(o.pointer[1] - y) < h / 2;
  }
  function model(id: Model, x: number, y: number, size: number, hot = 0) {
    const image = images[id];
    if (!image) return;
    const ref = part(id, id, x, (y - 433) * Math.sqrt(3), size, '');
    const hover = focused(x, y - 0.15 * size, 0.68 * size, 0.64 * size);
    layer(1, () => {
      if (hover) c.translate(0, -7);
      if (hover || hot > 0)
        spot(
          x,
          y - size * 0.13,
          size * 0.6,
          size * 0.51,
          id === 'clientkey' ? '#23dfbc' : '#b4eb38',
          hover ? 0.49 : 0.22 * hot,
        );
      c.drawImage(image, x - size * 0.5, y - size * 0.681, size, size);
      if (hot > 0 && ['rack', 'gateway', 'chip'].includes(id)) light(c, ref, hot, t);
    });
  }
  function heading(titles: [number, string][], y = 55) {
    if (o.headline === false) return;
    const i = titles.reduce((p, [a], j) => (t >= a ? j : p), 0);
    const [a, title] = titles[i],
      b = titles[i + 1]?.[0] ?? Infinity;
    const opacity = (i ? ramp(t, a, a + 0.26) : 1) * (Number.isFinite(b) ? 1 - ramp(t, b - 0.26, b) : 1);
    layer(opacity, () => txt(title, 500, y + 6 * (1 - opacity), 43, ink, true, 'center', 964));
  }
  function bars(x: number, y: number, w: number, h: number, values: number[], color: string) {
    const dx = w / values.length;
    values.forEach((value, i) => {
      const hh = Math.max(2, h * value);
      box(x + i * dx, y - hh, dx * 0.79, hh, gradient(0, y - hh, 0, hh, color, color + '77'), 3);
    });
  }
  return {
    c,
    images,
    t,
    /** Factor for names, so that they can be read on a phone. */
    zoom: o.small ? 1.45 : 1,
    font,
    ink,
    gray,
    line,
    green,
    lime,
    teal,
    aqua,
    amber,
    layer,
    txt,
    box,
    gradient,
    spot,
    disc,
    focused,
    model,
    heading,
    bars,
  };
}
export type Stage = ReturnType<typeof stage>;
