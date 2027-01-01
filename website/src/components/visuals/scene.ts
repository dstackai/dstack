import { parts } from './parts';

// Orthographic view at 35.264° elevation. x and depth use the same scale.
// Every link follows a physical X or Y axis: |dx| === |dDepth|.
export const WIDTH = 1000;
export const HEIGHT = 780;
export const models = ['blade', ...(Object.keys(parts) as (keyof typeof parts)[])] as const;
export type Model = 'blade' | keyof typeof parts;
export type Tone = 'lime' | 'teal' | 'amber';
export interface Part {
  id: string;
  model: Model;
  x: number;
  depth: number;
  size: number;
  name: string;
  detail: string;
  tone: Tone;
}
export interface Beat {
  title: string;
  // Each route is a sequence of part IDs. Multiple routes run concurrently.
  paths: string[][];
  values?: Record<string, string>;
  seconds: number;
}
export interface Scene {
  title: string;
  description: string;
  parts: Part[];
  beats: Beat[];
  // The representative frame for screenshots and reduced motion.
  poster: number;
}
export function part(
  id: string,
  model: Model,
  x: number,
  depth: number,
  size: number,
  name: string,
  detail = '',
  tone: Tone = 'lime',
): Part {
  return { id, model, x, depth, size, name, detail, tone };
}
export function beat(
  title: string,
  paths: string[],
  values: Record<string, string> = {},
  seconds = 3.6,
): Beat {
  return { title, paths: paths.map((p) => p.trim().split(/\s+/)), values, seconds };
}
export const project = (part: Part) => ({ x: part.x, y: 433 + part.depth / Math.sqrt(3) });
export const duration = (scene: Scene) => scene.beats.reduce((s, b) => s + b.seconds, 0);
export function moment(scene: Scene, seconds: number) {
  const total = duration(scene);
  let t = ((seconds % total) + total) % total;
  for (const [index, beat] of scene.beats.entries()) {
    if (t < beat.seconds) return { beat, index, progress: t / beat.seconds };
    t -= beat.seconds;
  }
  return { beat: scene.beats[0], index: 0, progress: 0 };
}
export function compile(scene: Scene) {
  const parts = new Map(scene.parts.map((p) => [p.id, p]));
  const links = new Map<string, [Part, Part]>();
  if (!scene.beats[scene.poster] || parts.size !== scene.parts.length)
    throw Error('Missing poster or duplicate part in ' + scene.title);
  for (const beat of scene.beats) {
    if (!(beat.seconds > 0 && Number.isFinite(beat.seconds))) throw Error('Invalid duration');
    for (const id of Object.keys(beat.values ?? {})) if (!parts.has(id)) throw Error('Unknown label ' + id);
    for (const path of beat.paths) {
      for (const [i, id] of path.entries()) {
        const end = parts.get(id);
        if (!end) throw Error('Unknown part ' + id);
        if (!i) continue;
        const start = parts.get(path[i - 1])!;
        if (
          start.x === end.x ||
          Math.abs(Math.abs(start.x - end.x) - Math.abs(start.depth - end.depth)) > 0.01
        )
          throw Error('Non-isometric rail ' + start.id + ' to ' + id);
        const pair: [Part, Part] = start.x < end.x ? [start, end] : [end, start];
        links.set(JSON.stringify(pair.map((p) => p.id)), pair);
      }
    }
  }
  return { scene, parts, links: [...links.values()] };
}
export type Graph = ReturnType<typeof compile>;
