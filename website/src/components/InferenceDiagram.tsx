import { CSSProperties, useLayoutEffect, useRef, useState } from 'react';

// Production-grade inference, in the capacity diagram's language: the gateway bar on top, one service
// with its router, prefill and decode replica groups (GLM-5.3 with prefill-decode disaggregation, each
// engine across two nodes), and a bottom bar. The request and KV cache paths are dashed lines drawn
// over it from measured positions; phones drop them. Hovering the diagram sets the dashed paths flowing
// the way requests and the KV cache go; hovering the prefill or decode group lights its GPUs up, engine
// by engine.

const ENGINES = [1, 2, 3, 4];

const BASE = [
  { title: 'Topology-aware placement', note: 'NVLink or UALink domains on InfiniBand or RoCE' },
  { title: 'KV cache', note: 'From prefill to decode over NIXL or Mooncake' },
  { title: 'Inference optimization', note: 'Agent-based presets, custom kernels' },
  { title: 'Frameworks', note: 'SMG or NVIDIA Dynamo; SGLang, vLLM or TensorRT-LLM' },
];

type Box = { l: number; t: number; r: number; b: number; w: number; h: number };
type Paths = { w: number; h: number; d: string; heads: string; request: [number, number]; kv: [number, number] };

// A node of four GPUs, as in the capacity diagram.
function Tray() {
  return (
    <span className="inf-tray">
      <i />
      <i />
      <i />
      <i />
    </span>
  );
}

function Group({ name, kind }: { name: string; kind: 'prefill' | 'decode' }) {
  return (
    <div className="inf-group" data-c={kind}>
      <div className="inf-group__head">{name} replica group</div>
      <div className="inf-engines">
        {ENGINES.map(k => (
          <div className="inf-card" data-c={`${kind}${k}`} style={{ '--i': k - 1 } as CSSProperties} key={k}>
            <span className="inf-chip">
              {name} {k}
            </span>
            <span className="inf-trays">
              <Tray />
              <Tray />
            </span>
          </div>
        ))}
      </div>
      <div className="inf-note">DEP8 across two nodes per engine</div>
    </div>
  );
}

// The dashed paths: the request from the gateway into the router, from the router into the first
// engines of each group, and the KV cache from prefill to decode.
function measure(root: HTMLElement): Paths {
  const R = root.getBoundingClientRect();
  const box = (c: string): Box => {
    const r = root.querySelector(`[data-c="${c}"]`)!.getBoundingClientRect();
    return { l: r.left - R.left, t: r.top - R.top, r: r.right - R.left, b: r.bottom - R.top, w: r.width, h: r.height };
  };
  const gw = box('gateway');
  const svc = box('service');
  const label = box('service-label');
  const note = box('service-note');
  const rg = box('router-group');
  const router = box('router');
  const pg = box('prefill');
  const dg = box('decode');
  const a = Math.max(3, R.width * 0.0055);
  let d = '';
  let heads = '';
  const down = (x: number, y: number) => (heads += `M${x - a / 1.8} ${y - a} L${x + a / 1.8} ${y - a} L${x} ${y} Z`);
  const up = (x: number, y: number) => (heads += `M${x - a / 1.8} ${y + a} L${x + a / 1.8} ${y + a} L${x} ${y} Z`);

  // The request passes between the service's name and its note, into the router group.
  const gx = Math.min(Math.max((label.r + note.l) / 2, router.l + 6), router.r - 6);
  d += `M${gx} ${gw.b} V${rg.t - 1}`;
  down(gx, rg.t - 1);

  // From the router, up over the groups, down into the first row of engines.
  const busY = (label.b + pg.t) / 2;
  const xg = (rg.r + pg.l) / 2;
  const ends = ['prefill1', 'prefill2', 'decode1', 'decode2'].map(box);
  const xs = ends.map(c => c.r - c.w * 0.12);
  d += `M${router.r} ${router.t + router.h / 2} H${xg} V${busY} H${Math.max(...xs)}`;
  ends.forEach((c, i) => {
    d += `M${xs[i]} ${busY} V${c.t - 1}`;
    down(xs[i], c.t - 1);
  });

  // The KV cache, under the groups, from prefill to decode.
  const kvY = (Math.max(pg.b, dg.b) + svc.b) / 2;
  const k0 = pg.l + pg.w / 2;
  const k1 = dg.l + dg.w / 2;
  d += `M${k0} ${pg.b} V${kvY} H${k1} V${dg.b + 1}`;
  up(k1, dg.b + 1);

  return { w: R.width, h: R.height, d, heads, request: [gx, (label.b + rg.t) / 2], kv: [(k0 + k1) / 2, kvY] };
}

export function InferenceDiagram() {
  const root = useRef<HTMLDivElement>(null);
  const [paths, setPaths] = useState<Paths | null>(null);

  useLayoutEffect(() => {
    const el = root.current;
    if (!el) return;
    const update = () => setPaths(measure(el));
    update();
    const observer = new ResizeObserver(update);
    observer.observe(el);
    document.fonts?.ready.then(update);
    return () => observer.disconnect();
  }, []);

  return (
    <div className="cap-diagram-wrap cap-diagram-wrap--color">
      <div
        className="arch-diagram inf-diagram"
        ref={root}
        role="img"
        aria-label={
          'Production-grade inference: a gateway with an OpenAI-compatible endpoint in front of a service for ' +
          'GLM-5.3, with a router replica group, and prefill and decode replica groups of four engines each, ' +
          'every engine across two GPU nodes. Requests go from the gateway to the router, then to the prefill ' +
          'and decode engines; the KV cache moves from prefill to decode.'
        }
      >
        <div className="arch-diagram__title inf-gw" data-c="gateway">
          Gateway
          <span className="inf-gw__note">OpenAI-compatible endpoint, HTTPS on the operator's domain, scaling</span>
        </div>

        <div className="arch-body">
          <div className="inf-service" data-c="service">
            <div className="inf-service__head">
              <span className="arch-cell__label" data-c="service-label">
                Service
              </span>
              <span className="inf-note" data-c="service-note">
                GLM-5.3, 128 coding agents
              </span>
            </div>
            <div className="inf-groups">
              <div className="inf-group" data-c="router-group">
                <div className="inf-group__head">Router replica group</div>
                <div className="inf-card inf-router" data-c="router">
                  <span className="inf-chip">Router</span>
                  <span className="inf-cpu">CPU node</span>
                  <span className="inf-note">SMG or NVIDIA Dynamo</span>
                </div>
                <div className="inf-note inf-group__foot">KV-aware routing</div>
              </div>
              <Group name="Prefill" kind="prefill" />
              <Group name="Decode" kind="decode" />
            </div>
          </div>
        </div>

        <div className="cap-base cap-base--four">
          {BASE.map(({ title, note }) => (
            <div key={title}>
              <span className="cap-base__title">{title}</span>
              <span className="cap-base__note">{note}</span>
            </div>
          ))}
        </div>

        {paths && (
          <>
            <svg className="inf-overlay" width={paths.w} height={paths.h} aria-hidden="true">
              <path d={paths.d} />
              <path className="inf-head" d={paths.heads} />
            </svg>
            <span className="inf-label" style={{ left: paths.request[0], top: paths.request[1] }}>
              request
            </span>
            <span className="inf-label inf-label--kv" style={{ left: paths.kv[0], top: paths.kv[1] }}>
              KV cache
            </span>
          </>
        )}
      </div>
    </div>
  );
}
