import { systemStory, glows, type Change, type Label, type Shot } from './system';
import { ramp, type Stage } from './stage';
import { link, reach, type Plate } from './plate';
import { plates, type PlateName } from './plates';

/* Stories of the `patchbay` and `frontback` layouts: models on one side of dstack, platforms and clouds on
 * the other. A story names what each model uses. The way there, the light and the plugs follow from the
 * scene, so one list tells the same story in any scene that was built with `stack` in tools/scenes.py.
 * Where models share a gateway, tokens run to it as a stream of dashes. Compute is always a solid line. */

/** One step: a model starts one kind of work on some platforms. */
export interface Start {
  title: string;
  seconds: number;
  model: string;
  /** Word on the panel that lights up. */
  work: 'infer' | 'tune' | 'train';
  /** Objects it takes: a place in a site such as 'k8s 0', several of them as in 'k8s 0 1', or a cloud. A
   * cloud can be shared. */
  uses?: string[];
}
export interface Plan {
  title: string;
  description: string;
  /** Every name in the picture. Without this the platforms have their usual names. */
  labels?: Label[];
  /** False to play without captions, and without the room for them. */
  captions?: boolean;
  /** The last step is the one in which everything runs at once. */
  starts: Start[];
}
/** The light of a model to one of its platforms. What happens inside dstack is not drawn. */
interface Run {
  model: string;
  /** The places from the model to the plug at which it enters dstack. */
  from: string[];
  plug: string;
  /** The plug at which it leaves dstack, and where it goes from there. */
  exit: string;
  to: string[];
  /** Step and second in which the light sets off. */
  shot: number;
  at: number;
  /** Trials report and checkpoints are saved, so this light comes back. */
  back: boolean;
  cells: string[];
}
/** What the steps are about. A story only has the ones it needs. */
const CHAPTERS = [
  { name: 'Inference', note: 'One service on several platforms' },
  { name: 'Optimization', note: 'Trials on free capacity' },
  { name: 'Training', note: 'Fine-tune where there is room' },
  { name: 'One control plane', note: 'For every model, cloud and chip' },
];
const SPEED = 260;
/** The way through dstack or a long gateway, in stage units: a short moment between in and out. */
const INSIDE = 90;

function spark({ c }: Stage, x: number, r: number) {
  const g = c.createRadialGradient(x, 0, 0, x, 0, r);
  g.addColorStop(0, '#ffffff');
  g.addColorStop(0.3, '#ffffffe0');
  g.addColorStop(0.5, glows.lime + '99');
  g.addColorStop(1, glows.lime + '00');
  c.fillStyle = g;
  c.fillRect(x - r, -r, 2 * r, 2 * r);
}

const NAMES: Record<string, string> = {
  metal: 'Bare metal',
  k8s: 'Kubernetes',
  vms: 'VMs',
  cloud: 'Clouds',
  bar: 'Any silicon',
  gate: 'Gateway',
};
/** The usual names in a scene with buildings: plain text right above them, or slim tags that point at them,
 * and what dstack runs on at the end of its panel. If the scene was rendered with room on the pads, the names
 * lie there instead, with the one of the gateway. Change a word or a place in a copy and hand it to `patchbay`
 * as `labels`. */
export function namesOf(name: PlateName, look: 'text' | 'tag' = 'text'): Label[] {
  const { at } = plates[name] as unknown as Plate;
  return Object.entries(NAMES).flatMap(([id, words]): Label[] => {
    const label = { id, name: words, light: true };
    if (at[id + 'name']) return [{ ...label, at: id, pad: id + 'name' }];
    // A gateway explains itself, so it has a name only on a pad.
    if (id === 'gate' || at.gatename) return [];
    // The panel is long, so its label is at its far end.
    const end = at[id + 'end'];
    if (!end && !at[id + 'top']) return [];
    if (look === 'tag')
      return [
        {
          ...label,
          at: id + (end ? 'end' : 'top'),
          place: 'slim',
          size: 19,
          lean: end ? 1 : -0.4,
        },
      ];
    return [
      end
        ? { ...label, at: id + 'end', place: 'above', size: 21, align: 'left', dx: 4, dy: 8 }
        : { ...label, at: id + 'top', place: 'above', size: 21 },
    ];
  });
}

const door = (id: string) => /^g\d+$/.test(id);

export function patchbay(
  name: PlateName,
  { title, description, labels = namesOf(name), captions, starts }: Plan,
) {
  const plate: Plate = plates[name];
  const links = Object.keys(plate.links).map((id) => id.split('-'));
  /** The places from dstack to an object, starting with the plug. */
  const way = (to: string): string[] => {
    const from = links.find(([, b]) => b === to)?.[0];
    if (!from) throw Error(name + ' has no connection to ' + to);
    return [...(from.startsWith('out') ? [from] : way(from)), to];
  };
  const taken = new Set<string>();
  const runs: Run[] = starts.flatMap(({ model, work, uses = [] }, shot) =>
    uses.map((use) => {
      const [site, ...places] = use.split(' ');
      const [exit, ...to] = way(site);
      // A place is a rack, a storey or a row of machines, or two of six chips, behind each other.
      const pairs = !!plate.cells?.[site + 'n5'];
      const wanted = places.length
        ? places.flatMap((n) => [site + 'n' + n, ...(pairs ? [site + 'n' + (+n + 3)] : [])])
        : [site];
      const cells = wanted.filter((id) => plate.cells?.[id] && !taken.has(id));
      if (places.length && cells.length < wanted.length) throw Error(use + ' is not free in ' + name);
      cells.forEach((id) => taken.add(id));
      const from = [model];
      while (!from[0].startsWith('in')) {
        // A long gateway has a door for every model and one way out.
        const next = door(from[0]) ? 'gate' : links.find(([a]) => a === from[0])?.[1];
        if (!next) throw Error(name + ' has no model ' + model);
        from.unshift(next);
      }
      const plug = from[0];
      return { model, from: from.reverse(), plug, exit, to, shot, at: 0.4, back: work !== 'infer', cells };
    }),
  );
  const route = ({ from, exit, to }: Run) => [...from, exit, ...to];
  const gated = Boolean(plate.at.gate);
  const inside = (a: string, b: string) => door(a) || (a.startsWith('in') && b.startsWith('out'));
  const step = (a: string, b: string) => (inside(a, b) ? INSIDE : reach(plate, a, b));
  /** Stage units from the model to a place on its way. */
  const distance = (run: Run, place = run.to[run.to.length - 1]) => {
    const ids = route(run).slice(0, route(run).indexOf(place) + 1);
    return ids.slice(1).reduce((n, id, i) => n + step(ids[i], id), 0);
  };
  /** Second of the step in which the light reaches a place. Machines and clouds are met at their edge. */
  const arrival = (run: Run, place = run.to[run.to.length - 1]) =>
    run.at + (distance(run, place) - (/^(in|out)/.test(place) ? 0 : 60)) / SPEED;

  /** Draw on the surface of a connection, x along it and y across. Hidden stretches are cut away. */
  function track({ c }: Stage, a: string, b: string, paint: (len: number, w: number) => void) {
    const { a: p, b: q, seen } = link(plate, a, b);
    const len = Math.hypot(q[0] - p[0], q[1] - p[1]),
      ux = (q[0] - p[0]) / len,
      uy = (q[1] - p[1]) / len;
    // Across the floor one unit of the scene covers 0.8165 stage units.
    const w = plate.unit * 0.8165;
    // Between the clouds a connection ends at a body that leans over it, so the light stops earlier.
    const gap = a.startsWith('cloud') ? 0.2 * w : -1;
    c.save();
    c.transform(ux, uy, 0.8660254, ux * uy > 0 ? -0.5 : 0.5, p[0], p[1]);
    c.beginPath();
    for (const [m, n] of seen) c.rect(m * len + gap, -w, (n - m) * len - 2 * gap, 2 * w);
    c.clip();
    paint(len, w);
    c.restore();
  }

  /** Light in the channel of a connection, up to a point. */
  function glow(s: Stage, a: string, b: string, upto: number) {
    const { c } = s;
    track(s, a, b, (len, w) => {
      const end = Math.min(upto, len);
      if (end <= 0) return;
      const g = c.createLinearGradient(0, -0.26 * w, 0, 0.26 * w);
      g.addColorStop(0, glows.lime + '00');
      g.addColorStop(0.5, glows.lime + '90');
      g.addColorStop(1, glows.lime + '00');
      c.fillStyle = g;
      c.fillRect(0, -0.26 * w, end, 0.52 * w);
      c.fillStyle = '#86d300';
      c.fillRect(0, -0.065 * w, end, 0.13 * w);
      if (upto < len) spark(s, end, 0.5 * w);
    });
  }

  /** The light of a run up to a distance, with sparks on their way over what is already lit. */
  function light(s: Stage, run: Run, upto: number, sparks: number[] = []) {
    const ids = route(run);
    let past = 0;
    for (let i = 1; i < ids.length && past < upto; i++) {
      const [a, b] = [ids[i - 1], ids[i]];
      if (inside(a, b)) {
        // Nothing to draw.
      } else if (gated && i < run.from.length) {
        // Several models share a line, and a model has several runs. Each line is drawn once, at the end.
        const key = a + '-' + b;
        const left = distance(run, run.plug) - past;
        streams.set(key, { a, b, left, upto: Math.max(upto - past, streams.get(key)?.upto ?? 0) });
      } else {
        glow(s, a, b, upto - past);
        track(s, a, b, (len, w) => {
          for (const x of sparks) if (x - past > -w && x - past < len + w) spark(s, x - past, 0.36 * w);
        });
      }
      past += step(a, b);
    }
  }
  const streams = new Map<string, { a: string; b: string; left: number; upto: number }>();
  /** Tokens on their way to dstack: short dashes that run in the channel of the slim connections. */
  function tokens(s: Stage, t: number) {
    const { c } = s;
    for (const { a, b, left, upto } of streams.values())
      track(s, a, b, (len, w) => {
        const end = Math.min(upto, len),
          dash = 0.24 * w,
          every = 0.46 * w;
        const g = c.createLinearGradient(0, -0.2 * w, 0, 0.2 * w);
        g.addColorStop(0, glows.lime + '00');
        g.addColorStop(0.5, glows.lime + '66');
        g.addColorStop(1, glows.lime + '00');
        c.fillStyle = g;
        c.fillRect(0, -0.2 * w, end, 0.4 * w);
        // Counted from dstack, so the dashes of all models fall into step where their lines meet.
        const first = ((((t * 0.3 * SPEED - left) % every) + every) % every) - every;
        c.fillStyle = '#6fb500';
        for (let x = first; x < end; x += every) {
          const from = Math.max(0, x),
            to = Math.min(end, x + dash);
          if (to <= from) continue;
          c.beginPath();
          c.roundRect(from, -0.065 * w, to - from, 0.13 * w, 0.06 * w);
          c.fill();
        }
      });
    streams.clear();
  }
  /** Requests go out to the machines, trials and checkpoints come back. */
  function traffic(run: Run, t: number) {
    const total = distance(run);
    return [0, 0.5].map((phase) => {
      const x = ((t * 0.6 * SPEED) / total + phase) % 1;
      return (run.back ? 1 - x : x) * total;
    });
  }

  /** The model lights up, then its plug, the kind of work, and the machines as the light reaches them. */
  const on = new Set<string>();
  let chapter = 0;
  const shots: Shot[] = starts.map(({ title, seconds, model, work }, shot) => {
    const mine = runs.filter((run) => run.shot === shot);
    chapter = shot === starts.length - 1 ? 3 : Math.max(chapter, ['infer', 'tune', 'train'].indexOf(work));
    if (!mine.length) return { chapter, title, seconds };
    const entry = arrival(mine[0], mine[0].plug);
    const light: Change[] = [
      { cells: [model], to: 'lime', at: 0.2 },
      ...(gated ? [{ cells: ['gate'], to: 'lime', at: arrival(mine[0], 'gate') }] : []),
      { cells: [mine[0].plug], to: 'lime', at: entry },
      { cells: [work], to: 'lime', at: entry + 0.15 },
      ...mine.flatMap((run): Change[] => [
        { cells: [run.exit], to: 'lime', at: arrival(run, run.exit) },
        { cells: run.cells, to: 'lime', at: arrival(run), each: 0.12 },
      ]),
    ];
    // What already runs stays lit.
    const fresh = light.map((change) => ({ ...change, cells: change.cells.filter((id) => !on.has(id)) }));
    light.forEach((change) => change.cells.forEach((id) => on.add(id)));
    return {
      chapter,
      title,
      seconds,
      light: fresh.filter((change) => change.cells.length),
    };
  });

  const used = [...new Set(shots.map((shot) => shot.chapter))];
  shots.forEach((shot) => (shot.chapter = used.indexOf(shot.chapter)));

  const story = systemStory({
    plate: name,
    title,
    description,
    chapters: used.map((n) => CHAPTERS[n]),
    labels,
    captions,
    shots,
    poster: [shots.length - 1, 0.5],
    over(s, { t, shot, since, still }) {
      for (const run of runs) {
        if (shot < run.shot) continue;
        const total = distance(run),
          gone = (since - run.at) * SPEED;
        if (still) light(s, run, total);
        else if (shot > run.shot || gone > total)
          light(
            s,
            run,
            total,
            traffic(run, t).slice(0, run.shot === shot ? 2 : shot === shots.length - 1 ? 1 : 0),
          );
        else light(s, run, gone);
      }
      tokens(s, t);
    },
  });
  return { story, arrival, runs };
}
