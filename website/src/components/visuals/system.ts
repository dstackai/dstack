import { stage, ramp, clamp, type Stage, type Story, type Frame } from './stage';
import { plates, type PictureName, type PlateName } from './plates';
import { chip, tag, glows, inks, pulse, link, reach, type Plate, type Point } from './plate';
import type { Tone } from './scene';
import type { Textures } from './draw';

/**
 * Stories about a running system. Every machine in the picture is a cell that the story can switch
 * on its own, many requests can be on their way at once, and numbers count while things happen.
 */

/** Switch cells to the look they have in one of the rendered states. */
export interface Change {
  cells: string[];
  to: string;
  /** Seconds after the shot begins, and seconds between one cell and the next. */
  at?: number;
  each?: number;
}
/** Light that travels along the connections, such as 'front hub up'. */
export interface Flow {
  route: string;
  at?: number;
  /** Seconds one pulse needs for the whole route. */
  lasts?: number;
  tone?: Tone;
  times?: number;
  every?: number;
  /** Stop after this share of the route, for a request that is refused. */
  until?: number;
}
type Words = string | ((share: number, now: Clock) => string);
export interface Shot {
  title: string;
  seconds: number;
  /** Number of the chapter this shot belongs to. */
  chapter: number;
  /** Rendered state of the objects that are not cells. */
  state?: string;
  light?: Change[];
  flow?: Flow[];
  /** New words for a label. A function receives the share of the shot that has passed. */
  say?: Record<string, Words>;
  /** Colour of a label's second line from this shot on. */
  tint?: Record<string, Tone | undefined>;
  /**
   * Second at which a label takes its new words and colour. It keeps the old ones until then, so
   * that no label is ahead of the picture. Functions run from the start of the shot.
   */
  when?: Record<string, number>;
}
export interface Label {
  id: string;
  /** Part or mark that the label belongs to. */
  at: string;
  name?: string;
  detail?: Words;
  /** A card above the object, text at its foot, text just above it, or a slim tag that points at it. */
  place?: 'tag' | 'floor' | 'above' | 'slim';
  /** Mark on a pad. The name lies there, in the perspective of the scene. */
  pad?: string;
  align?: CanvasTextAlign;
  tone?: Tone;
  size?: number;
  /** Regular instead of bold letters. */
  light?: boolean;
  dx?: number;
  dy?: number;
  /** Moves the box of a slim tag to the left (-1) or right (1). It still points at the same spot. */
  lean?: number;
  /** Shots that show it. Without this it is always there. */
  from?: number;
  to?: number;
}
export interface Chapter {
  name: string;
  note: string;
}
export interface Clock {
  t: number;
  shot: number;
  since: number;
  share: number;
  /** When a shot begins. */
  start: (shot: number) => number;
  still: boolean;
  /** The state a cell shows. */
  look: (cell: string) => string;
  /** How many of these cells are on. The fraction grows shortly before the next one switches on. */
  count: (cells: string[]) => number;
}
export interface System {
  plate: PlateName;
  title: string;
  description: string;
  chapters: Chapter[];
  shots: Shot[];
  labels: Label[];
  /** False for a picture that speaks for itself: no captions, and no room for them. */
  captions?: boolean;
  /** Shot to show when motion is off, and how far into it, from 0 to 1. */
  poster: [number, number];
  /** Extra drawing above the picture and under the labels, such as cards and jobs on a belt. */
  over?: (s: Stage, now: Clock, plate: Plate) => void;
  /** Pictures of parts that `over` draws. */
  assets?: (keyof Textures)[];
}

export const range = (prefix: string, from: number, to: number) =>
  Array.from({ length: to - from + 1 }, (_, i) => prefix + (from + i));

const FADE = 0.4;

/** The empty height above the picture and its names. */
function free(plate: Plate, labels: Label[]) {
  const over = { tag: 75, slim: 52, above: 32, floor: 0 };
  const tops = [
    ...Object.values(plate.at).map((v) => v.top[1]),
    ...labels.map((l) => plate.at[l.at].top[1] + (l.dy ?? 0) - over[l.place ?? 'floor']),
  ];
  return Math.max(0, Math.floor(Math.min(...tops) - 14));
}

/** Words that lie on a pad, along the connections between neighbours. Pads are white in every theme. */
function print({ c, txt }: Stage, plate: Plate, [x, y]: number[], words: string) {
  const k = plate.unit,
    a = Math.SQRT1_2 * k,
    b = k / Math.sqrt(6);
  c.save();
  // One unit to the right in the text is one unit along the floor of the scene.
  c.transform(a, -b, a, b, x, y);
  c.scale(0.01, 0.01);
  txt(words, 0, 0, 58, '#1c2829', false);
  c.restore();
}

/** A white card with a hairline border, for facts that have no place in the scene. */
export function card(s: Stage, x: number, y: number, w: number, h: number) {
  const { c } = s;
  c.save();
  c.shadowColor = '#2233331f';
  c.shadowBlur = 22;
  c.shadowOffsetY = 7;
  s.box(x, y, w, h, '#ffffff', 16);
  c.restore();
  c.strokeStyle = '#cfd8d6';
  c.lineWidth = 1.5;
  c.beginPath();
  c.roundRect(x, y, w, h, 16);
  c.stroke();
}

/** One line of a card: what it is on the left, how much on the right. */
export function row(
  s: Stage,
  x: number,
  y: number,
  w: number,
  name: string,
  value: string,
  tone?: Tone,
  size = 27,
) {
  s.txt(name, x, y, size, s.gray, false, 'left');
  s.txt(value, x + w, y, size, tone ? inks[tone] : s.ink, true, 'right');
}

/** A job as a cartridge on a belt or in the air. The scale matches the parts of the scene. */
export function cartridge(
  s: Stage,
  images: Textures,
  plate: Plate,
  x: number,
  y: number,
  tone: 'lime' | 'teal' | 'white',
  k = 1.12,
  alpha = 1,
) {
  const img = images[({ lime: 'job', teal: 'jobteal', white: 'jobwhite' } as const)[tone]];
  const size = 5.28 * plate.unit * k;
  if (img && alpha > 0) s.layer(alpha, () => s.c.drawImage(img, x - size / 2, y - size * 0.681, size, size));
}

const boxOf = (p: number[]) => {
  const xs = p.filter((_, i) => i % 2 === 0),
    ys = p.filter((_, i) => i % 2);
  return [Math.min(...xs), Math.min(...ys), Math.max(...xs), Math.max(...ys)];
};

export interface SystemStory extends Story {
  /** The state every cell shows once all changes up to this second are done. */
  look: (time: number) => Record<string, string>;
  /** Everything a card or a label can know about this second. */
  clock: (time: number) => Clock;
  shots: Shot[];
  /** The words of a label at the end of a shot. */
  words: (label: string, shot: number) => string;
}

export function systemStory(plan: System): SystemStory {
  const plate: Plate = plates[plan.plate];
  const outlines = plate.cells ?? {};
  const { shots, labels, chapters } = plan;
  const starts: number[] = [];
  let seconds = 0;
  for (const shot of shots) {
    starts.push(seconds);
    seconds += shot.seconds;
  }
  const picture = (state: string, dark = false) =>
    (plan.plate + (dark ? '-dark' : '') + (state === 'base' ? '' : '-' + state)) as PictureName;
  const known = (state: string) => state === 'base' || !!plate.states[state];

  // What each cell looks like over time.
  const looks: Record<string, { at: number; to: string }[]> = {};
  shots.forEach((shot, i) => {
    for (const { cells, to, at = 0, each = 0 } of shot.light ?? []) {
      if (!known(to)) throw Error(plan.plate + ' has no state ' + to);
      cells.forEach((id, n) => {
        if (!outlines[id]) throw Error(plan.plate + ' has no cell ' + id);
        (looks[id] ??= []).push({ at: starts[i] + at + n * each, to });
      });
    }
    if (shot.state && !known(shot.state)) throw Error(plan.plate + ' has no state ' + shot.state);
    if (chapters[shot.chapter] === undefined) throw Error(plan.plate + ' has no chapter ' + shot.chapter);
    for (const { route } of shot.flow ?? []) {
      const ids = route.split(' ');
      ids.slice(1).forEach((id, n) => link(plate, ids[n], id));
    }
    for (const id of [...Object.keys(shot.say ?? {}), ...Object.keys(shot.tint ?? {})])
      if (!labels.some((l) => l.id === id)) throw Error(plan.plate + ' has no label ' + id);
    for (const [id, at] of Object.entries(shot.when ?? {})) {
      if (!(id in { ...shot.say, ...shot.tint })) throw Error(shot.title + ' does not change label ' + id);
      if (at + 0.35 > shot.seconds) throw Error(shot.title + ' ends before label ' + id + ' changes');
    }
  });
  for (const list of Object.values(looks)) list.sort((a, b) => a.at - b.at);
  for (const l of labels)
    for (const id of [l.at, l.pad]) if (id && !plate.at[id]) throw Error(plan.plate + ' has no part ' + id);

  const lookOf = (id: string, t: number) =>
    (looks[id] ?? []).reduce((now, v) => (t >= v.at ? v.to : now), 'base');
  function clock(t: number, still = false): Clock {
    const shot = starts.reduce((p, a, j) => (t >= a ? j : p), 0);
    const look = (id: string) => lookOf(id, t);
    return {
      t,
      shot,
      since: t - starts[shot],
      share: clamp((t - starts[shot]) / shots[shot].seconds),
      start: (n) => starts[n],
      still,
      look,
      count: (cells) => {
        const on = cells.filter((id) => look(id) !== 'base').length;
        const next = Math.min(
          ...cells
            .filter((id) => look(id) === 'base')
            .flatMap((id) => (looks[id] ?? []).filter((v) => v.at > t && v.to !== 'base').map((v) => v.at)),
        );
        return on + Math.min(0.999, clamp(1 - (next - t) / 0.4));
      },
    };
  }

  // Cells come sorted from back to front. A dark cell in front of a lit one has to be drawn again.
  const order = Object.keys(outlines);
  const boxes = Object.fromEntries(order.map((id) => [id, boxOf(outlines[id])]));
  const ghosts = new Set(plate.ghosts ?? []);
  const behind: Record<string, string[]> = {};
  order.forEach((id, i) => {
    const [a, b, c, d] = boxes[id];
    behind[id] = order.slice(0, i).filter((o) => {
      const [e, f, g, h] = boxes[o];
      return a < g - 2 && e < c - 2 && b < h - 2 && f < d - 2;
    });
  });
  const used = [
    ...new Set([
      'base',
      ...shots.map((shot) => shot.state ?? 'base'),
      ...Object.values(looks).flatMap((l) => l.map((v) => v.to)),
    ]),
  ];

  function draw(c: CanvasRenderingContext2D, images: Textures, t: number, o: Frame) {
    const H = plate.height;
    // On a dark page a scene uses its pictures from the dark studio. Without them the bright picture
    // gets a frame.
    const night = !!o.dark && !!plate.dark;
    const s = stage(c, images, t, { ...o, dark: night });
    const now = clock(t, !!o.still);
    const { shot: i, since } = now;
    const shot = shots[i];
    c.save();
    if (o.dark && !night) {
      c.beginPath();
      c.roundRect(0, 0, 1000, H, 26);
      c.clip();
      s.box(0, 0, 1000, H, '#ffffff');
    }
    const area = (state: string) => (state === 'base' ? [0, 0, 1000, H] : plate.states[state]);
    const paint = (state: string, a: number) => {
      const img = images[picture(state, night)];
      if (!img || a <= 0) return;
      const [x, y, w, h] = area(state);
      s.layer(a, () => c.drawImage(img, x, y, w, h));
    };
    paint('base', 1);
    const state = shot.state ?? 'base',
      before = i ? (shots[i - 1].state ?? 'base') : state;
    const mix = i ? ramp(since, 0, 0.6) : 1;
    if (before === state) {
      if (state !== 'base') paint(state, 1);
    } else {
      if (before !== 'base') paint(before, state === 'base' ? 1 - mix : 1 - ramp(mix, 0.55, 1));
      if (state !== 'base') paint(state, mix);
    }

    // One cell from one rendered state, cut out along its silhouette.
    const cut = (id: string, look: string, a: number, p = outlines[id], box = boxes[id]) => {
      const img = images[picture(look, night)] as
        (CanvasImageSource & { width: number; height: number }) | undefined;
      if (!img || a <= 0) return;
      const [x, y, w, h] = area(look);
      let [l, u, r, d] = box;
      l = Math.max(x, l - 1);
      u = Math.max(y, u - 1);
      r = Math.min(x + w, r + 1);
      d = Math.min(y + h, d + 1);
      if (r <= l || d <= u) return;
      const kx = img.width / w,
        ky = img.height / h;
      c.save();
      c.globalAlpha *= clamp(a);
      c.beginPath();
      for (let n = 0; n < p.length; n += 2) c.lineTo(p[n], p[n + 1]);
      c.closePath();
      c.clip();
      if (night) {
        // Glass and edges are transparent here, so the cell replaces what is there instead of covering it.
        c.globalCompositeOperation = 'destination-out';
        c.fillRect(l, u, r - l, d - u);
        c.globalCompositeOperation = 'lighter';
      }
      c.drawImage(img, (l - x) * kx, (u - y) * ky, (r - l) * kx, (d - u) * ky, l, u, r - l, d - u);
      c.restore();
    };
    const lit = new Set<string>();
    for (const id of order) {
      let look = 'base',
        was = 'base',
        m = 1;
      for (const v of looks[id] ?? [])
        if (t >= v.at) {
          was = look;
          look = v.to;
          m = ramp(t, v.at, v.at + FADE);
        }
      if (look === 'base' && (was === 'base' || m >= 1)) {
        if (!ghosts.has(id) && behind[id].some((o) => lit.has(o))) cut(id, 'base', 1);
        continue;
      }
      lit.add(id);
      if (!ghosts.has(id)) cut(id, 'base', 1);
      if (was !== 'base' && m < 1) cut(id, was, look === 'base' ? 1 - m : 1);
      if (look !== 'base') cut(id, look, m);
    }

    for (const { route, at = 0.1, lasts, tone = 'lime', times = 1, every = 0.5, until = 1 } of shot.flow ??
      []) {
      const ids = route.split(' ');
      const lengths = ids.slice(1).map((id, n) => reach(plate, ids[n], id));
      const total = lengths.reduce((a, b) => a + b, 0);
      const span = lasts ?? 0.35 + total / 330;
      for (let k = 0; k < times; k++) {
        const begin = at + k * every;
        const share = o.still ? 0.35 + k * 0.2 : (since - begin) / span;
        const from = share * total;
        let offset = 0;
        lengths.forEach((len, n) => {
          const end = until * total;
          if (from > offset && from < end + 60)
            pulse(s, plate, ids[n], ids[n + 1], from - offset, tone, from > end ? 1 - (from - end) / 60 : 1);
          offset += len;
        });
      }
    }

    // What this state has added stands in front of the cells and of the light on the rails.
    for (const [look, a] of before === state
      ? ([[state, 1]] as const)
      : ([
          [before, state === 'base' ? 1 - mix : 1 - ramp(mix, 0.55, 1)],
          [state, mix],
        ] as const)) {
      const cover = plate.covers?.[look];
      if (cover) cut(look, look, a, cover, boxOf(cover));
    }

    plan.over?.(s, now, plate);

    for (const l of labels) {
      const { from = 0, to = shots.length - 1 } = l;
      const a =
        (i < from || i > to ? 0 : i === from && from ? ramp(since, 0.1, 0.5) : 1) +
        (i === to + 1 ? 1 - ramp(since, 0, 0.3) : 0);
      if (a <= 0) continue;
      let words: Words = l.detail ?? '',
        old: Words = words,
        fresh = false,
        tone = l.tone;
      for (let j = 0; j <= i; j++) {
        const next = shots[j].say?.[l.id];
        const early = j === i && since < (shot.when?.[l.id] ?? 0);
        if (next !== undefined && !(early && typeof next === 'string')) {
          old = words;
          words = next;
          fresh = j === i;
        }
        // The colour changes at the moment when the old words have faded out.
        const fading =
          j === i && typeof next === 'string' && from !== i && since < (shot.when?.[l.id] ?? 0) + 0.2;
        if (!early && !fading && shots[j].tint && l.id in shots[j].tint!) tone = shots[j].tint![l.id];
      }
      const said = (w: Words, share: number) => (typeof w === 'string' ? w : w(share, now));
      const value = said(words, fresh ? clamp(since / (shot.seconds - 0.5)) : 1);
      const swap =
        !fresh || typeof words !== 'string' || from === i
          ? 1
          : ramp(since - (shot.when?.[l.id] ?? 0), 0.05, 0.35);
      const shown = swap < 0.5 ? said(old, 1) : value;
      const ink = Math.abs(swap - 0.5) * 2;
      const spot = plate.at[l.at],
        size = l.size ?? 29;
      s.layer(a, () => {
        if (l.place === 'tag') {
          if (l.name || shown)
            s.layer(l.name ? 1 : ink, () =>
              chip(
                s,
                spot.top[0],
                spot.top[1] - 40 + (l.dy ?? 0),
                l.name ?? shown,
                tone,
                l.name ? shown : '',
                l.dx,
                size,
              ),
            );
          return;
        }
        if (l.pad && l.name) {
          print(s, plate, plate.at[l.pad].p, l.name);
          return;
        }
        if (l.place === 'slim') {
          tag(
            s,
            spot.top[0] + (l.dx ?? 0),
            spot.top[1] - 4 + (l.dy ?? 0),
            l.name ?? shown,
            (l.size ?? 19) * s.zoom,
            night,
            l.lean,
          );
          return;
        }
        const above = l.place === 'above';
        const x = (above ? spot.top : spot.foot)[0] + (l.dx ?? 0),
          y = (above ? spot.top[1] - 16 : spot.foot[1] + 26) + (l.dy ?? 0),
          align = l.align ?? 'center';
        if (l.name) s.txt(l.name, x, y, (size + 1) * (above ? s.zoom : 1), s.ink, !l.light, align, 420);
        if (shown)
          s.layer(ink, () =>
            s.txt(
              shown,
              x,
              y + (l.name ? size + 7 : 0),
              size - 2,
              tone ? inks[tone] : s.gray,
              !!tone,
              align,
              420,
            ),
          );
      });
    }
    s.heading(shots.map((v, j) => [starts[j], v.title]));
    c.restore();
  }
  const [p, share] = plan.poster;
  return {
    title: plan.title,
    description: plan.description,
    seconds,
    posterTime: starts[p] + share * shots[p].seconds,
    aspect: 1000 / plate.height,
    ...(plan.captions === false && { captions: false, crop: free(plate, labels) }),
    steps: shots.map((shot, j) => ({ title: shot.title, at: starts[j] })),
    shots,
    look: (time) => Object.fromEntries(order.map((id) => [id, lookOf(id, time)])),
    clock,
    words: (id, shot) => {
      let words = labels.find((l) => l.id === id)?.detail ?? '';
      for (let j = 0; j <= shot; j++) words = shots[j].say?.[id] ?? words;
      return typeof words === 'string' ? words : words(1, clock(starts[shot] + shots[shot].seconds - 0.01));
    },
    chapters: chapters.map((chapter, n) => ({
      ...chapter,
      at: starts[shots.findIndex((v) => v.chapter === n)],
    })),
    assets: [...used.map((v) => picture(v)), ...(plan.assets ?? [])],
    ...(plate.dark && { darkAssets: [...used.map((v) => picture(v, true)), ...(plan.assets ?? [])] }),
    draw,
  };
}
export { glows, inks, type Point };
