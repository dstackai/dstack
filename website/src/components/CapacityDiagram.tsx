import { CSSProperties, useEffect, useState } from 'react';
import { asset } from '../asset';

// Capacity management diagram, in the architecture diagram's language: the same frame, top bar and
// body (.arch-diagram, .arch-diagram__title, .arch-body), with data-center cells and a bottom bar of
// its own (.cap-* in styles.css). Bare-metal, VM and Kubernetes data centers each hold a stack of
// scale-up domains (an NVIDIA NVLink or AMD UALink domain of 18 four-GPU nodes, or a Tenstorrent
// Galaxy of 32 chips in an Ethernet mesh), all under one control plane. Sizes are in cqw of
// .cap-diagram-wrap, so it scales with its column; narrow containers switch to fixed type.
// Every few seconds each data center's domains move on to the next vendor: any silicon runs under any
// kind of cluster. Hovering a data center lights its domain up in the vendor's colour, node by node,
// except the node with the failed GPU, which gets no work.

// Marks drawn as masks in the text colour; on hover they take their brand colour (--logo-brand).
export const LOGOS = {
  nvidia: { file: 'nvidia.svg', brand: '#76b900' },
  amd: { file: 'amd-symbol.svg', brand: 'currentColor' },
  tenstorrent: { file: 'tenstorrent.svg', brand: '#3eb7de' },
  glm: { file: 'glm.svg', brand: 'currentColor' },
  deepseek: { file: 'deepseek.svg', brand: '#536dfe' },
  qwen: { file: 'qwen.svg', brand: 'currentColor' },
  kimi: { file: 'kimi.svg', brand: 'currentColor' },
  aws: { file: 'aws.svg', brand: 'currentColor' },
  gcp: { file: 'gcp.svg', brand: 'currentColor' },
  nebius: { file: 'nebius.svg', brand: 'currentColor' },
  lambda: { file: 'lambda.svg', brand: 'currentColor' },
  runpod: { file: 'runpod.svg', brand: 'currentColor' },
  verda: { file: 'verda.svg', brand: 'currentColor' },
  azure: { file: 'azure.svg', brand: 'currentColor' },
  oci: { file: 'oci.svg', brand: 'currentColor' },
  crusoe: { file: 'crusoe.svg', brand: 'currentColor' },
  digitalocean: { file: 'digitalocean.svg', brand: 'currentColor' },
  hotaisle: { file: 'hotaisle.svg', brand: 'currentColor' },
  jarvislabs: { file: 'jarvislabs.png', brand: 'currentColor' },
  cloudrift: { file: 'cloudrift.png', brand: 'currentColor' },
  massedcompute: { file: 'massedcompute.png', brand: 'currentColor' },
  vultr: { file: 'vultr.svg', brand: 'currentColor' },
  seeweb: { file: 'seeweb.png', brand: 'currentColor' },
  daytona: { file: 'daytona.png', brand: 'currentColor' },
  lium: { file: 'lium.svg', brand: 'currentColor' },
  vastai: { file: 'vastai.svg', brand: 'currentColor' },
  ssh: { file: 'ssh.svg', brand: 'currentColor' },
  kubernetes: { file: 'kubernetes.svg', brand: '#326ce5' },
};

// label names the mark for screen readers and on hover, where no text next to it does.
export function Logo({ name, label }: { name: keyof typeof LOGOS; label?: string }) {
  const { file, brand } = LOGOS[name];
  const src = `url(${asset(`/static/logos/${file}`)})`;
  return (
    <span
      className={`cap-logo cap-logo--${name}`}
      style={{ WebkitMaskImage: src, maskImage: src, '--logo-brand': brand } as CSSProperties}
      {...(label ? { role: 'img', 'aria-label': label, title: label } : {})}
    />
  );
}

// The vendors a domain rotates through, in order.
export const VENDORS = ['nvidia', 'amd', 'tenstorrent'] as const;
export type Vendor = (typeof VENDORS)[number];

export const VENDOR_LABELS: Record<Vendor, string> = { nvidia: 'NVIDIA', amd: 'AMD', tenstorrent: 'Tenstorrent' };
const VENDOR_LINKS: Record<Vendor, string> = { nvidia: 'NVLink', amd: 'UALink', tenstorrent: 'Galaxy' };

const ROTATE_MS = 4000;

// Maps a domain's first vendor to its vendor now, moving one vendor on every few seconds; never moves
// for readers who ask for reduced motion.
export function useVendorRotation(): (vendor: Vendor) => Vendor {
  const [step, setStep] = useState(0);
  useEffect(() => {
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
    const timer = window.setInterval(() => setStep(s => (s + 1) % VENDORS.length), ROTATE_MS);
    return () => window.clearInterval(timer);
  }, []);
  return vendor => VENDORS[(VENDORS.indexOf(vendor) + step) % VENDORS.length];
}

const DATA_CENTERS: { kind: string; name: string; vendor: Vendor; failedNode?: number }[] = [
  { kind: 'Bare metal', name: 'Data center A', vendor: 'nvidia', failedNode: 7 },
  { kind: 'VMs', name: 'Data center B', vendor: 'tenstorrent' },
  { kind: 'Kubernetes', name: 'Data center C', vendor: 'amd' },
];

// A GB200 NVL72 or AMD Helios rack: 18 nodes of four GPUs. A Tenstorrent Galaxy: 32 chips, 4×8.
const NODES_PER_DOMAIN = 18;
const GALAXY_CHIPS = 32;

const BASE = [
  { title: 'Control plane', note: 'Single, for all data centers; scales out as replicas', replicas: true },
  { title: 'Observability', note: 'GPU health, cluster interconnectivity, events, metrics' },
  { title: 'Scheduling', note: 'dstack on bare metal or VMs; Kubernetes on its clusters' },
];

// count nodes of four GPUs each; --i staggers the hover light-up node by node.
export function Nodes({ count, failedNode }: { count: number; failedNode?: number }) {
  return (
    <>
      {Array.from({ length: count }, (_, node) => (
        <span
          className={`cap-node${node === failedNode ? ' cap-node--failed' : ''}`}
          style={{ '--i': node } as CSSProperties}
          key={node}
        >
          {[0, 1, 2, 3].map(gpu => (
            <span className={`cap-gpu${node === failedNode && gpu === 1 ? ' cap-gpu--failed' : ''}`} key={gpu} />
          ))}
        </span>
      ))}
    </>
  );
}

export function Domain({ vendor, failedNode }: { vendor: Vendor; failedNode?: number }) {
  return (
    <div className="cap-deck">
      {/* Two more domains behind this one: a data center holds several. */}
      <span className="cap-deck__card" />
      <span className="cap-deck__card" />
      <div className="cap-domain">
        <div className="cap-domain__label">
          <Logo name={vendor} />
          {VENDOR_LABELS[vendor]}
          <span className="cap-muted">{VENDOR_LINKS[vendor]}</span>
        </div>
        <div className="cap-domain__body">
          {/* A Galaxy is drawn over the node grid, which stays (hidden) to keep the domain's size. */}
          <div className={`cap-nodes${vendor === 'tenstorrent' ? ' cap-nodes--sizer' : ''}`}>
            <Nodes count={NODES_PER_DOMAIN} failedNode={failedNode} />
          </div>
          {vendor === 'tenstorrent' && (
            <div className="cap-mesh">
              {Array.from({ length: GALAXY_CHIPS }, (_, chip) => (
                <span
                  className={`cap-chip${chip === failedNode ? ' cap-chip--failed' : ''}`}
                  style={{ '--i': chip } as CSSProperties}
                  key={chip}
                />
              ))}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

export function CapacityDiagram() {
  const rotate = useVendorRotation();
  return (
    <div className="cap-diagram-wrap">
      <div
        className="arch-diagram cap-diagram"
        role="img"
        aria-label={
          'Capacity management: bare-metal, VM and Kubernetes data centers, each with NVIDIA NVLink or AMD UALink ' +
          'domains of 18 four-GPU nodes, under one control plane with observability and scheduling. A GPU that ' +
          'fails its health check gets no new work.'
        }
      >
        <div className="arch-diagram__title">Capacity management</div>

        <div className="arch-body">
          <div className="cap-dcs">
            {DATA_CENTERS.map(({ kind, name, vendor: initial, failedNode }) => {
              const vendor = rotate(initial);
              return (
                <div className={`cap-dc cap-brand cap-brand--${vendor}`} key={name}>
                  <div className="cap-dc__head">
                    <span className="arch-cell__label">{kind}</span>
                    <span className="cap-note">{name}</span>
                  </div>
                  <Domain vendor={vendor} failedNode={failedNode} key={vendor} />
                </div>
              );
            })}
            <div className="cap-more">
              <span className="arch-cell__label">+ more</span>
              <span className="cap-note">data centers and clouds</span>
            </div>
          </div>
        </div>

        <div className="cap-base">
          {BASE.map(({ title, note, replicas }) => (
            <div key={title}>
              <span className="cap-base__title">
                {title}
                {replicas && (
                  <span className="cap-replicas">
                    <i />
                    <i />
                    <i />
                  </span>
                )}
              </span>
              <span className="cap-base__note">{note}</span>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}
